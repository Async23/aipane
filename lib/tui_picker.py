"""Reusable modeless terminal picker built on fzf with plain-text fallback.

This module owns terminal layout, Unicode cell width alignment, fzf action
wiring, responsive resizing, and readable non-fzf fallback. It intentionally
knows nothing about Claude, Antigravity, quotas, or model routing.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from typing import Any, Callable
import unicodedata


WIDE_THRESHOLD = 78
MIN_FZF_COLUMNS = 44
MIN_FZF_LINES = 12


@dataclass(frozen=True)
class PickerRow:
    key: str
    wide_summary: str
    narrow_summary: str
    details: str
    search_text: str = ""
    plain_label: str = ""


@dataclass(frozen=True)
class PickerPage:
    header_wide: str
    header_narrow: str
    rows: tuple[PickerRow, ...]
    default_index: int = 1
    border_label: str = " 选择模型 "
    subtitle: str = "本次启动使用所选模型"
    ghost: str = "输入名称筛选"
    item_name: str = "模型"


@dataclass(frozen=True)
class DynamicBindings:
    """Optional stateful callbacks invoked by fzf on navigation or view shifts."""

    helper_command: tuple[str, ...]
    state_file: Path
    auto_flat_flag: Path
    manual_flat_flag: Path
    family_label_file: Path
    flat_label_file: Path
    next_pos_file: Path
    socket_path: Path | None = None
    nc_executable: str | None = None
    allow_step: bool = True
    allow_view_toggle: bool = True
    allow_route_toggle: bool = False
    allow_refresh: bool = True
    empty_query_hint_wide: str = (
        "打词直达 (如 neon xh) · Ctrl+J/K 选 · Ctrl+H/L 调档 · Enter 启动 · Esc 取消"
    )
    empty_query_hint_narrow: tuple[str, str] = (
        "打词直达 · Ctrl+J/K 选 · Ctrl+H/L 调档",
        "Enter 启动 · Esc 取消",
    )
    active_query_hint_wide: str = (
        "Ctrl+J/K 选 · Ctrl+H/L 调档 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
    )
    active_query_hint_narrow: tuple[str, str] = (
        "Ctrl+J/K 选 · Ctrl+H/L 调档 · Enter 启动",
        "Esc 清空 · Ctrl+C 取消",
    )


def display_text(value: object) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())


def cell_width(text: str) -> int:
    width = 0
    in_escape = False
    for ch in text:
        if in_escape:
            if ch == "m":
                in_escape = False
            continue
        if ch == "\x1b":
            in_escape = True
            continue
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    return width


def cell(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_width(text) > width:
        result = ""
        used = 0
        for character in text:
            step = 0 if unicodedata.combining(character) else (
                2 if unicodedata.east_asian_width(character) in "WF" else 1
            )
            if used + step > max(0, width - 1):
                break
            result += character
            used += step
        text = result + "…"
    return text + " " * max(0, width - cell_width(text))


def format_records(page: PickerPage) -> str:
    """Encode a PickerPage into NUL-delimited, tab-separated fzf records."""
    records = [f"\t{page.header_wide}\t{page.header_narrow}\t\t"]
    for row in page.rows:
        search = display_text(row.search_text)
        records.append(
            f"{row.key}\t{row.wide_summary}\t{row.narrow_summary}\t{row.details}\t{search}"
        )
    return "\0".join(records) + "\0"


def _sh_quote(value: object) -> str:
    return shlex.quote(str(value))


def _preview_script(bindings: DynamicBindings | None, item_name: str) -> str:
    if bindings is not None:
        active_w = bindings.active_query_hint_wide
        active_n1, active_n2 = bindings.active_query_hint_narrow
        empty_w = bindings.empty_query_hint_wide
        empty_n1, empty_n2 = bindings.empty_query_hint_narrow
    else:
        active_w = "↑/↓ 或 Ctrl+J/K 选择 · 回车启动 · Esc 清空筛选 · Ctrl+C 取消"
        active_n1, active_n2 = ("↑/↓ 或 Ctrl+J/K 选择 · 回车启动", "Esc 清空筛选 · Ctrl+C 取消")
        empty_w = "输入名称筛选 · ↑/↓ 或 Ctrl+J/K 选择 · 回车启动 · Esc 取消"
        empty_n1, empty_n2 = ("输入名称筛选 · ↑/↓ 或 Ctrl+J/K 选择", "回车启动 · Esc 取消")

    return (
        "if [ -n {1} ]; then printf '%s\\n' {4}; "
        f"else printf '%s\\n' {_sh_quote('没有匹配的' + item_name)} '按 Esc 或 Ctrl+U 清空筛选。' ''; fi; "
        'if [ -n "$FZF_QUERY" ]; then '
        'if [ "$FZF_PREVIEW_COLUMNS" -ge 72 ]; then '
        f"printf '\\n%s' {_sh_quote(active_w)}; "
        f"else printf '\\n%s\\n' {_sh_quote(active_n1)} {_sh_quote(active_n2)}; fi; "
        "else "
        'if [ "$FZF_PREVIEW_COLUMNS" -ge 72 ]; then '
        f"printf '\\n%s' {_sh_quote(empty_w)}; "
        f"else printf '\\n%s\\n' {_sh_quote(empty_n1)} {_sh_quote(empty_n2)}; fi; fi; "
        ": {q}"
    )


def _fzf_height(row_count: int, lines: int, *, dynamic: bool = False) -> tuple[int, int]:
    """Compute responsive (total_height, preview_lines) that fit split panes."""
    if lines >= 24:
        preview = 5
    elif lines >= 18:
        preview = 4
    else:
        preview = 3
    chrome = preview + 7
    desired_rows = max(row_count, 13 if dynamic else 5)
    visible_rows = min(desired_rows, max(3, min(14, lines - chrome)))
    total = min(lines, visible_rows + chrome)
    return max(MIN_FZF_LINES, total), preview


def _build_dynamic_binds(bindings: DynamicBindings, subtitle: str) -> list[str]:
    helper = " ".join(_sh_quote(part) for part in bindings.helper_command)
    state = _sh_quote(bindings.state_file)
    auto_flag = _sh_quote(bindings.auto_flat_flag)
    manual_flag = _sh_quote(bindings.manual_flat_flag)
    fam_label = _sh_quote(bindings.family_label_file)
    flat_label = _sh_quote(bindings.flat_label_file)
    use_socket = bool(bindings.socket_path and bindings.nc_executable)
    sock = _sh_quote(bindings.socket_path) if use_socket else ""
    nc = _sh_quote(bindings.nc_executable) if use_socket else ""
    binds: list[str] = []

    def step_cmd(delta: int) -> str:
        if use_socket:
            return f"printf 'step\\037%s\\037{delta}\\037%s\\n' {{1}} \"$FZF_POS\" | {nc} -U {sock}"
        return f'{helper} step --state {state} --key {{1}} --delta {delta} --pos "$FZF_POS"'

    def render_cmd(view: str) -> str:
        if use_socket:
            return f"printf 'render\\037{view}\\n' | {nc} -U {sock}"
        return f"{helper} render --state {state} --view {view}"

    def toggle_view_cmd() -> str:
        if use_socket:
            return f"printf 'toggle-view\\037%s\\037%s\\037%s\\n' {{1}} \"$FZF_POS\" \"$FZF_QUERY\" | {nc} -U {sock}"
        return f'{helper} toggle-view --state {state} --key {{1}} --pos "$FZF_POS" --query "$FZF_QUERY"'

    def toggle_route_cmd() -> str:
        if use_socket:
            return f"printf 'toggle-route\\037%s\\n' \"$FZF_QUERY\" | {nc} -U {sock}"
        return f'{helper} toggle-route --state {state} --query "$FZF_QUERY"'

    def refresh_cmd() -> str:
        if use_socket:
            return f"printf 'refresh\\n' | {nc} -U {sock}"
        return f"{helper} refresh --state {state}"

    if bindings.allow_step:
        # Unified home-row Ctrl+HJKL compass across both empty and active queries:
        # Ctrl+H/L always step reasoning effort left/right while physical Delete
        # (0x7f -> fzf bspace) edits the search box independently.
        binds.append(f"--bind=ctrl-h:transform:{step_cmd(-1)}")
        binds.append(f"--bind=ctrl-l:transform:{step_cmd(1)}")
        # Arrow keys step effort on empty query and move cursor when typing.
        binds.append(
            '--bind=left:transform:'
            'if [ -n "$FZF_QUERY" ]; then printf "%s" "backward-char"; '
            f"else {step_cmd(-1)}; fi"
        )
        binds.append(
            '--bind=right:transform:'
            'if [ -n "$FZF_QUERY" ]; then printf "%s" "forward-char"; '
            f"else {step_cmd(1)}; fi"
        )
        # Silent compatibility aliases (unadvertised to keep the UI mental model singular).
        binds.append(f"--bind=alt-h:transform:{step_cmd(-1)}")
        binds.append(f"--bind=alt-l:transform:{step_cmd(1)}")
        binds.append(f"--bind=alt-,:transform:{step_cmd(-1)}")
        binds.append(f"--bind=alt-.:transform:{step_cmd(1)}")

    if bindings.allow_view_toggle:
        binds.append(f"--bind=ctrl-t:transform:{toggle_view_cmd()}")
        # Fast-path pure-/bin/sh check on query change: zero Python forks when
        # typing single-word family queries like "neon" or "opus"; expands once
        # to all variants on multi-word queries ("neon xh", "opus low") or
        # standalone effort keywords ("xhigh", "max"), and collapses back on clear.
        render_flat_q = _sh_quote(render_cmd("flat"))
        render_fam_q = _sh_quote(render_cmd("family"))
        change_script = (
            f'if [ -f {manual_flag} ]; then exit 0; fi; '
            'q=$(printf "%s" "$FZF_QUERY" | tr "[:upper:]" "[:lower:]"); '
            'q="${q#"${q%%[![:space:]]*}"}"; '
            'q="${q%"${q##*[![:space:]]}"}"; '
            'want_flat=0; '
            'case "$q" in '
            '*" "*) want_flat=1 ;; '
            'off|min|minimal|low|med|medium|high|xh|xhigh|extra|max) want_flat=1 ;; '
            'esac; '
            'if [ "$want_flat" = "1" ]; then '
            f'if [ ! -f {auto_flag} ]; then '
            f': > {auto_flag}; '
            f'lbl=$(cat {flat_label} 2>/dev/null || printf " 选择模型 "); '
            f'printf "reload-sync(%s)+change-border-label(%s)" {render_flat_q} "$lbl"; '
            'fi; '
            'else '
            f'if [ -f {auto_flag} ]; then '
            f'rm -f {auto_flag}; '
            f'lbl=$(cat {fam_label} 2>/dev/null || printf " 选择模型 "); '
            f'printf "reload-sync(%s)+change-border-label(%s)" {render_fam_q} "$lbl"; '
            'fi; '
            'fi'
        )
        binds.append(f"--bind=change:transform:{change_script}")

    if bindings.allow_route_toggle:
        binds.append(f"--bind=ctrl-g:transform:{toggle_route_cmd()}")

    if bindings.allow_refresh:
        binds.append(
            f"--bind=ctrl-r:change-header(正在同步最新模型列表…)"
            f"+reload-sync({refresh_cmd()})"
            f"+change-header({subtitle})"
        )

    return binds


def socket_client_binary(env: dict[str, str] | None = None) -> str | None:
    """Return a local AF_UNIX socket client (macOS /usr/bin/nc) unless disabled."""
    environ = os.environ if env is None else env
    if environ.get("AIPANE_PICKER_NO_SOCKET") == "1":
        return None
    if sys.platform == "darwin" and os.access("/usr/bin/nc", os.X_OK):
        return "/usr/bin/nc"
    return None


class PickerServer:
    """In-process AF_UNIX callback server eliminating per-keystroke Python cold starts."""

    def __init__(self, handler: Any, sock_path: Path, *, env: dict[str, str] | None = None) -> None:
        self._handler = handler
        self._requested_path = sock_path
        self._env = os.environ if env is None else env
        self.socket_path: Path | None = None
        self.nc_executable: str | None = None
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> PickerServer:
        nc = socket_client_binary(self._env)
        if not nc or len(str(self._requested_path).encode("utf-8")) >= 100:
            return self
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self._requested_path))
            os.chmod(self._requested_path, 0o600)
            srv.listen(16)
            srv.settimeout(0.2)
        except OSError:
            srv.close()
            self._requested_path.unlink(missing_ok=True)
            return self
        self._sock = srv
        self.socket_path = self._requested_path
        self.nc_executable = nc
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _dispatch(self, request: str) -> str:
        dispatch = getattr(self._handler, "dispatch", None)
        if callable(dispatch):
            return str(dispatch(request) or "")
        return str(self._handler(request) or "")

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                chunks: list[bytes] = []
                total = 0
                try:
                    while total < 16384:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if b"\n" in chunk:
                            break
                except OSError:
                    continue
                if not chunks:
                    continue
                request = b"".join(chunks).decode("utf-8", errors="replace")
                try:
                    response = self._dispatch(request)
                except Exception:
                    response = ""
                if response:
                    try:
                        conn.sendall(response.encode("utf-8"))
                    except OSError:
                        pass

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._sock is not None:
            if self.socket_path is not None:
                try:
                    wakeup = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    wakeup.settimeout(0.1)
                    wakeup.connect(str(self.socket_path))
                    wakeup.close()
                except OSError:
                    pass
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self.socket_path is not None:
            self.socket_path.unlink(missing_ok=True)


def select_with_fzf(
    page: PickerPage,
    *,
    executable: str,
    bindings: DynamicBindings | None = None,
) -> str:
    columns, lines = shutil.get_terminal_size()
    default_index = max(1, min(page.default_index, len(page.rows)))
    height, preview_lines = _fzf_height(len(page.rows), lines, dynamic=bindings is not None)
    height_flag = f"--height={height}" if bindings is not None else f"--height=~{height}"
    if bindings is not None:
        next_pos_q = _sh_quote(bindings.next_pos_file)
        load_bind = (
            f"--bind=load:transform:if [ -f {next_pos_q} ]; then "
            f'read -r p < {next_pos_q} 2>/dev/null || true; rm -f {next_pos_q}; '
            f'if [ -n "$p" ]; then printf "pos(%s)" "$p"; fi; fi'
        )
    else:
        load_bind = f"--bind=load:pos({default_index})+unbind(load)"
    command = [
        executable,
        "--read0",
        "--print0",
        "--delimiter=\t",
        "--with-nth=" + ("2" if columns >= WIDE_THRESHOLD else "3"),
        "--accept-nth=1",
        "--header-lines=1",
        "--no-multi-line",
        "--no-multi",
        "--layout=reverse",
        height_flag,
        "--border=sharp",
        f"--border-label={page.border_label}",
        "--border-label-pos=3",
        "--padding=0,1",
        "--header-first",
        f"--header={page.subtitle}",
        "--prompt=搜索 › ",
        f"--ghost={page.ghost}",
        "--info=inline-right",
        "--no-sort",
        "--cycle",
        "--no-hscroll",
        "--highlight-line",
        "--pointer=›",
        "--gutter= ",
        "--preview=" + _preview_script(bindings, page.item_name),
        f"--preview-window=down,{preview_lines},wrap,border-top",
        "--sync",
        "--no-tty-default",
        "--with-shell=/bin/sh -c",
        load_bind,
        "--bind=enter:accept-non-empty,double-click:accept-non-empty,ctrl-c:abort,"
        "ctrl-j:down,ctrl-k:up,ctrl-n:down,ctrl-p:up,tab:down,shift-tab:up,ctrl-u:clear-query",
        '--bind=esc:transform:if [ -n "$FZF_QUERY" ]; then '
        "printf '%s' 'clear-query'; else printf '%s' 'abort'; fi",
        f'--bind=resize:transform:if [ "$FZF_COLUMNS" -ge {WIDE_THRESHOLD} ]; then '
        "printf '%s' 'change-with-nth(2)'; else printf '%s' 'change-with-nth(3)'; fi",
    ]
    if bindings is not None:
        command.extend(_build_dynamic_binds(bindings, page.subtitle))
    if "NO_COLOR" in os.environ:
        command.append("--color=bw")
    else:
        command.append(
            "--color=16,fg:-1,bg:-1,fg+:-1:reverse,bg+:-1,"
            "hl:4:bold,hl+:4:reverse:bold,pointer:4:bold,prompt:4:bold,"
            "header:-1:dim,footer:-1,info:-1:dim,border:4,label:4:bold,gutter:-1,"
            "preview-fg:-1,preview-bg:-1"
        )
    env = {key: value for key, value in os.environ.items() if not key.startswith("FZF_")}
    result = subprocess.run(
        command,
        input=format_records(page),
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    if result.returncode in (1, 130, -2):
        raise KeyboardInterrupt
    if result.returncode != 0:
        hint = "；可通过 --model 指定模型" if page.item_name == "模型" else ""
        raise ValueError(f"{page.item_name}选择器退出（状态 {result.returncode}）{hint}")
    selected = result.stdout.rstrip("\0\n")
    if not selected:
        raise ValueError(f"{page.item_name}选择器没有返回有效选项")
    return selected


def select_with_text(
    page: PickerPage,
    *,
    text_resolver: Callable[[str], str | PickerPage | None] | None = None,
    extra_prompt: str = "",
) -> str:
    """Readable fallback for a small/dumb terminal or a missing fzf."""
    current = page
    while True:
        default_index = max(1, min(current.default_index, len(current.rows)))
        default_row = current.rows[default_index - 1]
        default_label = display_text(default_row.plain_label or default_row.narrow_summary)
        print(f"\n{display_text(current.border_label)}", file=sys.stderr)
        for index, row in enumerate(current.rows, 1):
            label = display_text(row.plain_label or row.narrow_summary)
            badge = " · 默认" if index == default_index else ""
            print(f"  {index:>2}. {label}{badge}", file=sys.stderr)
        while True:
            suffix = f" · {extra_prompt}" if extra_prompt else ""
            print(
                f"序号或名称 · 回车选 {default_label}{suffix} · q 取消: ",
                end="",
                file=sys.stderr,
                flush=True,
            )
            raw = sys.stdin.readline()
            if not raw:
                raise KeyboardInterrupt
            value = raw.strip()
            if value.casefold() in ("q", "quit", "exit") or value == "\x1b":
                raise KeyboardInterrupt
            if not value:
                return default_row.key
            if value.isdecimal() and 1 <= int(value) <= len(current.rows):
                return current.rows[int(value) - 1].key
            if text_resolver is not None:
                resolved = text_resolver(value)
                if isinstance(resolved, PickerPage):
                    current = resolved
                    break
                if isinstance(resolved, str) and resolved:
                    return resolved
            lowered = value.casefold()
            tokens = lowered.split()
            matches = [
                row for row in current.rows
                if all(token in f"{row.key} {row.wide_summary} {row.search_text}".casefold()
                       for token in tokens)
            ]
            if len(matches) == 1:
                return matches[0].key
            print(
                f"匹配到多个{current.item_name}，请输入更完整的名称或序号。" if matches
                else f"没有匹配的{current.item_name}，请重新输入。",
                file=sys.stderr,
            )


def select(
    page: PickerPage,
    *,
    bindings: DynamicBindings | None = None,
    text_resolver: Callable[[str], str | PickerPage | None] | None = None,
    extra_text_prompt: str = "",
) -> str:
    if not page.rows:
        raise ValueError(f"没有找到可选择的{page.item_name}")
    executable = shutil.which("fzf")
    columns, lines = shutil.get_terminal_size()
    if (
        executable
        and sys.stdin.isatty()
        and sys.stderr.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
        and columns >= MIN_FZF_COLUMNS
        and lines >= MIN_FZF_LINES
    ):
        return select_with_fzf(page, executable=executable, bindings=bindings)
    return select_with_text(
        page,
        text_resolver=text_resolver,
        extra_prompt=extra_text_prompt,
    )
