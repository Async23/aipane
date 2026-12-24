"""Unified per-model auto-compaction window store, sync engine, and interactive editor.

Maintains a single source of truth (`~/.config/aipane/compaction-windows.json` by
default) and synchronizes per-model compaction thresholds to both:
- Claude Code (`~/.claude/settings.json` + `~/.claude/model-routing.json`)
- Pi (`~/.pi/agent/settings.json`, computing `reserveTokens = contextWindow - window`)

Concurrency & safety guarantees:
- Strict JSON reading: only `FileNotFoundError` initializes an empty store; corrupt or
  unreadable files raise `CompactionSyncError` instead of silently wiping user config.
- Per-target proper-lockfile directory locks (`<target>.lock`, compatible with Pi 1.10+
  and Claude's lock protocol) acquired in deterministic canonical order, with fresh
  in-lock reads and stat-based race detection.
- Two-phase prepare + rollback: every target file is validated and staged to a temp file
  (preserving symlink targets and permissions via `os.fchmod`) before any `os.replace`;
  if a commit fails mid-way, already-replaced files are rolled back.
- Provider-safe Pi identity: single-provider models share bare `model_id` with Claude,
  while multi-provider collisions persist under `pi_models["provider/modelId"]` without
  clobbering sibling providers.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any


CLAUDE_MIN_COMPACT_WINDOW = 100_000
CLAUDE_HEADROOM_TOKENS = 33_000
PI_DEFAULT_RESERVE_TOKENS = 16_384
PI_DEFAULT_CONTEXT_WINDOW = 128_000
STORE_VERSION = 1

_MAX_INPUT_LENGTH = 32
_LOCK_TIMEOUT_SECS = 3.0
_LOCK_POLL_SECS = 0.02

_DESC_COMPACT_RE = re.compile(
    r"(压缩窗口[\s:：]+)"
    r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.[0-9]+)?)(?:\s*[KkMm]i?)?)"
    r"(?!\s*%)"
    r"(?=$|[\s·|）)\u4e00-\u9fff,;；])"
)
_STRICT_THOUSANDS_RE = re.compile(r"^[0-9]{1,3}(?:,[0-9]{3})+$")
_INPUT_PERCENT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*%$")
_INPUT_NUMBER_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KkMm]i?|[KkMm])?$")


class CompactionSyncError(RuntimeError):
    """Raised when reading, validating, locking, or committing compaction configs fails."""


@dataclass(frozen=True)
class CompactionPaths:
    store_path: Path
    claude_dir: Path
    pi_agent_dir: Path

    @property
    def claude_settings_path(self) -> Path:
        return self.claude_dir / "settings.json"

    @property
    def claude_routing_path(self) -> Path:
        return self.claude_dir / "model-routing.json"

    @property
    def pi_settings_path(self) -> Path:
        return self.pi_agent_dir / "settings.json"

    @property
    def pi_models_path(self) -> Path:
        return self.pi_agent_dir / "models.json"


@dataclass(frozen=True)
class SyncReport:
    model_id: str
    window: int
    store_changed: bool = False
    claude_settings_matched: bool = False
    claude_settings_changed: bool = False
    claude_routing_matched: bool = False
    claude_routing_changed: bool = False
    pi_settings_matched: bool = False
    pi_settings_changed: bool = False
    pi_keys: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def claude_settings_updated(self) -> bool:
        return self.claude_settings_matched

    @property
    def claude_routing_updated(self) -> bool:
        return self.claude_routing_matched

    @property
    def pi_settings_updated(self) -> bool:
        return self.pi_settings_matched


def _nonempty_env(environ: Mapping[str, str], key: str) -> str | None:
    raw = environ.get(key)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def resolve_paths(
    *,
    env: Mapping[str, str] | None = None,
    store_path: Path | str | None = None,
    claude_dir: Path | str | None = None,
    pi_agent_dir: Path | str | None = None,
) -> CompactionPaths:
    environ = os.environ if env is None else env
    home = Path(_nonempty_env(environ, "HOME") or str(Path.home())).expanduser()

    if store_path is not None:
        resolved_store = Path(store_path).expanduser()
    elif _nonempty_env(environ, "AIPANE_COMPACTION_CONFIG"):
        resolved_store = Path(environ["AIPANE_COMPACTION_CONFIG"].strip()).expanduser()
    else:
        resolved_store = home / ".config" / "aipane" / "compaction-windows.json"

    if claude_dir is not None:
        resolved_claude = Path(claude_dir).expanduser()
    elif _nonempty_env(environ, "CLAUDE_CONFIG_DIR"):
        resolved_claude = Path(environ["CLAUDE_CONFIG_DIR"].strip()).expanduser()
    else:
        resolved_claude = home / ".claude"

    if pi_agent_dir is not None:
        resolved_pi = Path(pi_agent_dir).expanduser()
    elif _nonempty_env(environ, "PI_CODING_AGENT_DIR"):
        resolved_pi = Path(environ["PI_CODING_AGENT_DIR"].strip()).expanduser()
    else:
        resolved_pi = home / ".pi" / "agent"

    return CompactionPaths(
        store_path=resolved_store,
        claude_dir=resolved_claude,
        pi_agent_dir=resolved_pi,
    )


def _canonical_path(path: Path) -> Path:
    try:
        return path.expanduser().resolve(strict=False)
    except OSError:
        return Path(os.path.abspath(str(path.expanduser())))


def _validate_paths_disjoint(paths: CompactionPaths) -> None:
    store_c = _canonical_path(paths.store_path)
    c_set_c = _canonical_path(paths.claude_settings_path)
    c_route_c = _canonical_path(paths.claude_routing_path)
    p_set_c = _canonical_path(paths.pi_settings_path)
    p_mod_c = _canonical_path(paths.pi_models_path)

    for label, other in (
        ("Claude settings.json", c_set_c),
        ("Claude model-routing.json", c_route_c),
        ("Pi settings.json", p_set_c),
        ("Pi models.json", p_mod_c),
    ):
        if store_c == other:
            raise CompactionSyncError(f"共享配置文件路径不能与 {label} 重合：{store_c}")

    if c_set_c == p_set_c:
        raise CompactionSyncError(f"Claude 与 Pi 的 settings.json 路径重合：{c_set_c}")
    if c_set_c == c_route_c or p_set_c == p_mod_c:
        raise CompactionSyncError("配置文件路径存在内部重合，已中止写入")


def format_window_label(tokens: int) -> str:
    """Format token count cleanly: K/M for decimal, Ki/Mi for exact binary tiers."""
    value = max(0, int(tokens))
    if value >= 1_048_576 and value % 1_048_576 == 0:
        return f"{value // 1_048_576}Mi"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if value >= 1_024 and value % 1_024 == 0 and value % 1_000 != 0:
        return f"{value // 1_024}Ki"
    if value >= 1_000:
        return f"{value / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(value)


def _min_allowed_window(context_tokens: int, min_tokens: int | None = None) -> int:
    if min_tokens is not None:
        return max(1, int(min_tokens))
    if context_tokens <= 0 or context_tokens >= CLAUDE_MIN_COMPACT_WINDOW:
        return CLAUDE_MIN_COMPACT_WINDOW
    return max(1_000, context_tokens // 4)


def _clean_thousands(raw_body: str) -> str:
    """Accept plain numbers or valid thousands-grouped integers; reject malformed commas."""
    if "," not in raw_body:
        return raw_body.replace("_", "")
    if "_" in raw_body:
        raise ValueError(f"无法识别的数值 {raw_body!r}")
    if not _STRICT_THOUSANDS_RE.match(raw_body):
        raise ValueError(f"千分位格式不正确：{raw_body!r}")
    return raw_body.replace(",", "")


def parse_compaction_input(
    raw: str,
    *,
    context_tokens: int,
    min_tokens: int | None = None,
) -> int:
    """Parse user compaction input ('400k', '512Ki', '0.5M', '80%', '524,288') safely via Decimal."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("请输入压缩窗口数值（如 400k、512Ki、80% 或 524288）")
    if len(stripped) > _MAX_INPUT_LENGTH:
        raise ValueError("输入过长，请输入合理的 token 数值（如 400k、0.5M 或 80%）")

    if stripped.endswith("%"):
        body = stripped[:-1].strip()
        if "," in body:
            raise ValueError(f"百分比不支持逗号格式：{raw!r}")
        cleaned_pct = body.replace("_", "") + "%"
        pct_match = _INPUT_PERCENT_RE.match(cleaned_pct)
        if not pct_match:
            raise ValueError(f"无法识别的百分比 {raw!r}")
        if context_tokens <= 0:
            raise ValueError("当前模型未知上下文上限，请直接输入 token 数（如 400k）")
        try:
            pct = Decimal(pct_match.group(1))
        except InvalidOperation as err:
            raise ValueError(f"无法识别的百分比 {raw!r}") from err
        if pct <= 0 or pct > 100:
            raise ValueError("百分比必须在 0% 到 100% 之间")
        dec_value = (Decimal(context_tokens) * pct / Decimal(100)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
        value = int(dec_value)
    else:
        # Split optional unit suffix (k/K/ki/Ki/m/M/mi/Mi) first so commas are checked strictly.
        suffix_match = re.search(r"([KkMm]i?)$", stripped)
        if suffix_match:
            suffix = suffix_match.group(1).lower()
            num_part = stripped[: suffix_match.start()].strip()
            if "," in num_part:
                raise ValueError(f"带单位的数值不支持逗号：{raw!r}")
            cleaned = num_part.replace("_", "") + suffix
        else:
            cleaned = _clean_thousands(stripped)
        num_match = _INPUT_NUMBER_RE.match(cleaned)
        if not num_match:
            raise ValueError(f"无法识别的数值 {raw!r}（支持 400k、512Ki、0.5M、80% 或整数）")
        num_str = num_match.group(1)
        unit = (num_match.group(2) or "").lower()
        if not unit:
            if "." in num_str:
                raise ValueError(f"不带单位时请输入整数 token 数，或加上 k / M（如 {stripped}k）")
            value = int(num_str)
        else:
            mult = {
                "k": Decimal(1_000),
                "ki": Decimal(1_024),
                "m": Decimal(1_000_000),
                "mi": Decimal(1_048_576),
            }[unit]
            try:
                dec_amount = Decimal(num_str)
            except InvalidOperation as err:
                raise ValueError(f"无法识别的数值 {raw!r}") from err
            value = int((dec_amount * mult).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    floor_min = _min_allowed_window(context_tokens, min_tokens)
    if value < floor_min:
        raise ValueError(
            f"压缩窗口不能小于 {format_window_label(floor_min)}（当前输入 {format_window_label(value)}）"
        )
    if context_tokens > 0 and value > context_tokens:
        raise ValueError(
            f"压缩窗口不能超过模型上下文上限 {format_window_label(context_tokens)}（{context_tokens:,}）"
        )
    return value


def is_explicit_compaction_spec(raw: str) -> bool:
    """Return True if raw looks like a complete user-typed value rather than a short filter."""
    stripped = raw.strip()
    if not stripped or len(stripped) > _MAX_INPUT_LENGTH:
        return False
    if stripped.endswith("%"):
        return True
    if re.search(r"[KkMm]i?$", stripped) and re.match(r"^[0-9][0-9.,_\s]*[KkMm]i?$", stripped):
        return True
    if _STRICT_THOUSANDS_RE.match(stripped):
        return int(stripped.replace(",", "")) >= 10_000
    plain = stripped.replace("_", "")
    return plain.isdecimal() and int(plain) >= 10_000


def suggest_presets(
    context_tokens: int,
    current_window: int | None = None,
    *,
    min_tokens: int | None = None,
) -> list[tuple[int, str]]:
    """Return ascending valid `(tokens, hint)` presets tailored to the model's context window."""
    floor_min = _min_allowed_window(context_tokens, min_tokens)
    if context_tokens >= 900_000:
        base = [
            (400_000, "Claude 1M 新默认 · 省流推荐"),
            (512_000, "中等长上下文"),
            (700_000, "偏长上下文"),
            (850_000, "长上下文"),
            (950_000, "接近满窗"),
        ]
    elif context_tokens >= 450_000:
        base = [
            (250_000, "较早压缩"),
            (350_000, "均衡"),
            (400_000, "偏长"),
            (450_000, "接近满窗"),
            (475_000, "极限留白"),
        ]
    elif context_tokens >= 220_000:
        base = [
            (150_000, "较早压缩"),
            (200_000, "均衡"),
            (230_000, "偏长"),
            (250_000, "接近满窗"),
        ]
    elif context_tokens > 100_000:
        base = [
            (100_000, "保守最低值"),
            (110_000, "均衡"),
            (115_000, "推荐"),
            (120_000, "接近满窗"),
        ]
    elif context_tokens > 0:
        step = 5_000 if context_tokens >= 40_000 else 1_000
        labels = ((0.50, "较早压缩"), (0.70, "均衡"), (0.85, "偏长"), (0.92, "接近满窗"))
        base = []
        for ratio, label in labels:
            val = max(floor_min, int(round(context_tokens * ratio / step)) * step)
            if floor_min <= val <= context_tokens:
                base.append((val, label))
        if not base and floor_min <= context_tokens:
            base.append((context_tokens, "模型上限"))
    else:
        base = [
            (250_000, "保守"),
            (400_000, "Claude 1M 新默认"),
            (700_000, "偏长"),
            (950_000, "宽松"),
        ]

    dedup: dict[int, str] = {}
    for val, hint in base:
        if val < floor_min:
            continue
        if context_tokens > 0 and val > context_tokens:
            continue
        dedup.setdefault(val, hint)

    if not dedup and context_tokens > 0 and floor_min <= context_tokens:
        dedup[context_tokens] = "模型上限"

    if (
        isinstance(current_window, int)
        and not isinstance(current_window, bool)
        and current_window >= floor_min
        and (context_tokens <= 0 or current_window <= context_tokens)
    ):
        if current_window in dedup:
            dedup[current_window] = f"{dedup[current_window]} · 当前"
        else:
            dedup[current_window] = "当前配置"

    return sorted(dedup.items(), key=lambda item: item[0])


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    """Best-effort read for read-only UI previews."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_json_dict_strict(path: Path, *, allow_missing: bool = True) -> dict[str, Any] | None:
    """Strict read for write paths: only FileNotFoundError returns None."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if allow_missing:
            return None
        raise CompactionSyncError(f"配置文件不存在：{path}") from None
    except OSError as err:
        raise CompactionSyncError(f"无法读取配置文件 {path}：{err}") from err
    try:
        data = json.loads(text)
    except ValueError as err:
        raise CompactionSyncError(f"配置文件 JSON 损坏，已中止写入（{path}）：{err}") from err
    if not isinstance(data, dict):
        raise CompactionSyncError(f"配置文件根节点必须是 JSON 对象（{path}）")
    return data


def _resolve_write_target(path: Path) -> Path:
    """Preserve symlinks by writing to the symlink's resolved target file."""
    if path.is_symlink():
        return path.resolve(strict=False)
    return path


def _stat_signature(path: Path) -> tuple[bool, int, int, int]:
    try:
        st = path.stat()
        return True, st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return False, 0, 0, 0


@contextmanager
def _proper_lock_dirs(target_paths: list[Path], *, remove_legacy_files: bool = True) -> Iterator[None]:
    """Acquire proper-lockfile compatible `<path>.lock` directory locks in sorted order."""
    lock_dirs: list[Path] = []
    seen: set[str] = set()
    for p in target_paths:
        # Lock both the logical path (matching Pi's proper-lockfile `{ realpath: false }`)
        # and the resolved symlink target when distinct.
        candidates = [p]
        if p.is_symlink():
            real = p.resolve(strict=False)
            if real != p:
                candidates.append(real)
        for cand in candidates:
            key = os.path.abspath(str(cand))
            if key not in seen:
                seen.add(key)
                lock_dirs.append(Path(key + ".lock"))
    lock_dirs.sort(key=lambda d: str(d))

    acquired: list[Path] = []
    try:
        for lock_dir in lock_dirs:
            lock_dir.parent.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECS
            while True:
                try:
                    lock_dir.mkdir(mode=0o700)
                    acquired.append(lock_dir)
                    break
                except FileExistsError:
                    # Clean up legacy regular-file `.lock` artifacts (proper-lockfile only uses directories).
                    if lock_dir.is_file() or lock_dir.is_symlink():
                        if not remove_legacy_files:
                            raise CompactionSyncError(f"已有外部配置锁，未改动 {lock_dir}") from None
                        try:
                            lock_dir.unlink()
                            continue
                        except OSError:
                            pass
                    if time.monotonic() >= deadline:
                        raise CompactionSyncError(f"等待配置锁超时：{lock_dir}")
                    time.sleep(_LOCK_POLL_SECS)
                except OSError as err:
                    raise CompactionSyncError(f"无法创建配置锁 {lock_dir}：{err}") from err
        yield
    finally:
        for lock_dir in reversed(acquired):
            try:
                lock_dir.rmdir()
            except OSError:
                pass


def _stage_json_file(target: Path, payload: Mapping[str, Any] | str, *, default_mode: int = 0o600) -> Path:
    """Create and fsync a staged temp file alongside target without modifying target yet."""
    real_target = _resolve_write_target(target)
    real_target.parent.mkdir(parents=True, exist_ok=True)
    mode = default_mode
    try:
        mode = real_target.stat().st_mode & 0o777
    except FileNotFoundError:
        pass
    except OSError as err:
        raise CompactionSyncError(f"无法读取目标文件权限 {real_target}：{err}") from err

    # Also accept pre-rendered YAML for the all-or-nothing model sync.
    serialized = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = -1
    temp_path: Path | None = None
    try:
        fd, name = tempfile.mkstemp(
            prefix=f".{real_target.name}.",
            suffix=".tmp",
            dir=real_target.parent,
        )
        temp_path = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            os.fchmod(stream.fileno(), mode)
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        result = temp_path
        temp_path = None
        return result
    except OSError as err:
        raise CompactionSyncError(f"暂存配置文件失败 {real_target}：{err}") from err
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _commit_staged_writes(
    staged_items: list[tuple[Path, Mapping[str, Any] | str, int, tuple[bool, int, int, int]]],
) -> None:
    """Two-phase commit: verify stat unchanged, stage all files, replace all, rollback on failure."""
    if not staged_items:
        return
    # Snapshot originals before any replacement for best-effort rollback.
    plan: list[tuple[Path, Path, bytes | None, int]] = []
    temp_files: list[Path] = []
    try:
        for target, payload, default_mode, expected_sig in staged_items:
            real_target = _resolve_write_target(target)
            if _stat_signature(real_target) != expected_sig:
                raise CompactionSyncError(f"并发写入冲突，配置文件在保存期间被其他进程修改：{real_target}")
            orig_bytes: bytes | None = None
            orig_mode = default_mode
            if real_target.exists():
                orig_bytes = real_target.read_bytes()
                orig_mode = real_target.stat().st_mode & 0o777
            tmp = _stage_json_file(real_target, payload, default_mode=default_mode)
            temp_files.append(tmp)
            plan.append((real_target, tmp, orig_bytes, orig_mode))

        for (target, _, _, expected_sig), (real, _, _, _) in zip(staged_items, plan):
            if _resolve_write_target(target) != real or _stat_signature(real) != expected_sig:
                raise CompactionSyncError(f"并发写入冲突，配置文件在暂存期间被其他进程修改：{target}")

        committed: list[tuple[Path, bytes | None, int]] = []
        try:
            for real_target, tmp, orig_bytes, orig_mode in plan:
                tmp.replace(real_target)
                temp_files.remove(tmp)
                committed.append((real_target, orig_bytes, orig_mode))
        except OSError as err:
            rollback_errors: list[str] = []
            for real_target, orig_bytes, orig_mode in reversed(committed):
                try:
                    if orig_bytes is None:
                        real_target.unlink(missing_ok=True)
                    else:
                        fd, rname = tempfile.mkstemp(
                            prefix=f".{real_target.name}.rb.",
                            suffix=".tmp",
                            dir=real_target.parent,
                        )
                        rpath = Path(rname)
                        try:
                            with os.fdopen(fd, "wb") as stream:
                                os.fchmod(stream.fileno(), orig_mode)
                                stream.write(orig_bytes)
                                stream.flush()
                                os.fsync(stream.fileno())
                            rpath.replace(real_target)
                        finally:
                            rpath.unlink(missing_ok=True)
                except OSError as rb_err:
                    rollback_errors.append(f"{real_target}: {rb_err}")
            suffix = f"（回滚异常：{'; '.join(rollback_errors)}）" if rollback_errors else "（已回滚之前写入）"
            raise CompactionSyncError(f"提交配置文件失败：{err}{suffix}") from err
    finally:
        for leftover in temp_files:
            leftover.unlink(missing_ok=True)


def _validate_store_payload(raw: dict[str, Any] | None, path: Path) -> tuple[dict[str, Any], dict[str, int], dict[str, int]]:
    """Strictly parse shared store payload, preserving any extra top-level metadata keys."""
    if raw is None:
        return {"version": STORE_VERSION, "models": {}}, {}, {}
    version = raw.get("version")
    if version != STORE_VERSION:
        raise CompactionSyncError(f"不支持的共享配置版本 {version!r}（{path}，仅支持 version={STORE_VERSION}）")
    raw_models = raw.get("models")
    if not isinstance(raw_models, dict):
        raise CompactionSyncError(f"共享配置 models 字段必须是对象（{path}）")
    models: dict[str, int] = {}
    for k, v in raw_models.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, int) or isinstance(v, bool) or v <= 0:
            raise CompactionSyncError(f"共享配置存在非法模型条目 {k!r}: {v!r}（{path}）")
        models[k.strip()] = v

    pi_models: dict[str, int] = {}
    if "pi_models" in raw:
        raw_pi = raw["pi_models"]
        if not isinstance(raw_pi, dict):
            raise CompactionSyncError(f"共享配置 pi_models 字段必须是对象（{path}）")
        for k, v in raw_pi.items():
            if not isinstance(k, str) or "/" not in k or not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise CompactionSyncError(f"共享配置存在非法 pi_models 条目 {k!r}: {v!r}（{path}）")
            pi_models[k.strip()] = v
    return dict(raw), models, pi_models


def load_store(store_path: Path) -> dict[str, int]:
    """Read-only helper returning `{model_id: compaction_window}` (empty if missing/unreadable)."""
    data = _read_json_dict(store_path)
    if not data or data.get("version") != STORE_VERSION:
        return {}
    raw_models = data.get("models")
    if not isinstance(raw_models, dict):
        return {}
    result: dict[str, int] = {}
    for key, value in raw_models.items():
        if isinstance(key, str) and key.strip() and isinstance(value, int) and not isinstance(value, bool) and value > 0:
            result[key.strip()] = value
    return result


def load_pi_store_overrides(store_path: Path) -> dict[str, int]:
    """Read-only helper returning `{provider/modelId: compaction_window}` from shared store."""
    data = _read_json_dict(store_path)
    if not data or data.get("version") != STORE_VERSION:
        return {}
    raw_pi = data.get("pi_models")
    if not isinstance(raw_pi, dict):
        return {}
    result: dict[str, int] = {}
    for key, value in raw_pi.items():
        if isinstance(key, str) and "/" in key and isinstance(value, int) and not isinstance(value, bool) and value > 0:
            result[key.strip()] = value
    return result


def _deep_merge_dicts(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        prev = merged.get(key)
        if isinstance(prev, Mapping) and isinstance(val, Mapping):
            merged[key] = _deep_merge_dicts(prev, val)
        else:
            merged[key] = val
    return merged


def merge_pi_effective_settings(
    global_settings: Mapping[str, Any] | None,
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Merge trusted `<cwd>/.pi/settings.json` over global settings matching Pi's deepMergeObjects."""
    merged = dict(global_settings) if isinstance(global_settings, Mapping) else {}
    if cwd is None:
        return merged
    if merged.get("defaultProjectTrust") != "always":
        return merged
    proj_path = cwd / ".pi" / "settings.json"
    proj_settings = _read_json_dict(proj_path)
    if proj_settings:
        return _deep_merge_dicts(merged, proj_settings)
    return merged


def pi_compaction_enabled(pi_settings: Mapping[str, Any] | None) -> bool:
    compaction = pi_settings.get("compaction") if isinstance(pi_settings, Mapping) else None
    if isinstance(compaction, Mapping) and compaction.get("enabled") is False:
        return False
    return True


def effective_pi_compaction_window(
    provider: str,
    model_id: str,
    context_window: int,
    pi_settings: Mapping[str, Any] | None,
    *,
    cwd: Path | None = None,
) -> int | None:
    """Compute Pi's effective compaction trigger window (`contextWindow - reserveTokens`)."""
    ctx = context_window if context_window > 0 else PI_DEFAULT_CONTEXT_WINDOW
    effective = merge_pi_effective_settings(pi_settings, cwd=cwd)
    if not pi_compaction_enabled(effective):
        return None
    compaction = effective.get("compaction")
    if not isinstance(compaction, Mapping):
        compaction = {}
    model_key = f"{provider}/{model_id}"
    overrides = compaction.get("modelOverrides")
    reserve: Any = None
    if isinstance(overrides, Mapping):
        entry = overrides.get(model_key)
        if isinstance(entry, Mapping):
            reserve = entry.get("reserveTokens")
    if not isinstance(reserve, int) or isinstance(reserve, bool) or reserve < 0:
        raw_global = compaction.get("reserveTokens")
        if isinstance(raw_global, int) and not isinstance(raw_global, bool) and raw_global >= 0:
            reserve = raw_global
        else:
            reserve = PI_DEFAULT_RESERVE_TOKENS
    return max(0, ctx - reserve)


def resolve_claude_compaction_state(
    model_id: str,
    claude_settings: Mapping[str, Any] | None,
    claude_routing: Mapping[str, Any] | None = None,
) -> tuple[str, int | None]:
    """Return Claude's tri-state compaction setting: ('auto', None), ('fixed', tokens), or ('unset', None)."""
    if isinstance(claude_settings, Mapping):
        ms = claude_settings.get("modelSettings")
        if isinstance(ms, Mapping):
            entry = ms.get(model_id)
            if isinstance(entry, Mapping) and "autoCompactWindow" in entry:
                val = entry["autoCompactWindow"]
                if val == "auto":
                    return "auto", None
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return "fixed", val
        if "autoCompactWindow" in claude_settings:
            top = claude_settings["autoCompactWindow"]
            if top == "auto":
                return "auto", None
            if isinstance(top, int) and not isinstance(top, bool) and top > 0:
                return "fixed", top
    if isinstance(claude_routing, Mapping):
        models = claude_routing.get("models")
        if isinstance(models, Mapping):
            row = models.get(model_id)
            if isinstance(row, Mapping):
                val = row.get("auto_compact_window")
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return "fixed", val
    return "unset", None


def effective_claude_compaction_window(
    model_id: str,
    claude_settings: Mapping[str, Any] | None,
    claude_routing: Mapping[str, Any] | None = None,
) -> int | None:
    """Resolve Claude Code's effective numeric per-model autoCompactWindow, or None if auto/unset."""
    kind, val = resolve_claude_compaction_state(model_id, claude_settings, claude_routing)
    return val if kind == "fixed" else None


def _update_description_compact_label(description: str, new_window: int) -> str:
    if not description or "压缩窗口" not in description:
        return description
    return _DESC_COMPACT_RE.sub(
        lambda m: f"{m.group(1)}{format_window_label(new_window)}",
        description,
    )


def _list_pi_models(pi_models_data: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    """List `(provider, model_id, contextWindow)` entries from Pi's models.json (defaulting omitted ctx to 128000)."""
    providers = pi_models_data.get("providers")
    if not isinstance(providers, Mapping):
        return []
    result: list[tuple[str, str, int]] = []
    for prov_name, prov_cfg in providers.items():
        if not isinstance(prov_name, str) or not isinstance(prov_cfg, Mapping):
            continue
        entries = prov_cfg.get("models")
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            raw_ctx = item.get("contextWindow")
            if raw_ctx is None:
                ctx = PI_DEFAULT_CONTEXT_WINDOW
            else:
                try:
                    ctx = int(raw_ctx)
                except (TypeError, ValueError):
                    ctx = PI_DEFAULT_CONTEXT_WINDOW
                if ctx <= 0:
                    ctx = PI_DEFAULT_CONTEXT_WINDOW
            result.append((prov_name, mid, ctx))
    return result


def _match_pi_models_strict(
    all_pi: list[tuple[str, str, int]],
    model_id: str,
    *,
    pi_provider: str | None = None,
    exact_full_key: bool = False,
) -> tuple[list[tuple[str, str, int]], str | None]:
    """Strictly match Pi models without silent cross-provider diffusion.

    Returns `(matches, warning_or_none)`.
    """
    if exact_full_key:
        exact = [row for row in all_pi if f"{row[0]}/{row[1]}" == model_id]
        if not exact:
            return [], f"Pi models.json 中未找到 {model_id}"
        return exact, None
    if pi_provider is not None:
        exact = [row for row in all_pi if row[0] == pi_provider and row[1] == model_id]
        if not exact:
            return [], f"Pi provider {pi_provider!r} 下未找到模型 {model_id!r}"
        return exact, None
    bare = [row for row in all_pi if row[1] == model_id]
    if len(bare) > 1:
        keys = ", ".join(f"{p}/{m}" for p, m, _ in bare)
        return [], f"Pi 存在多个同名模型（{keys}），已跳过自动同步以避免互相覆盖"
    return bare, None


def _build_store_payload(
    base_store: dict[str, Any],
    models: Mapping[str, int],
    pi_models: Mapping[str, int],
) -> dict[str, Any]:
    out = dict(base_store)
    out["version"] = STORE_VERSION
    out["models"] = dict(sorted(models.items()))
    if pi_models:
        out["pi_models"] = dict(sorted(pi_models.items()))
    else:
        out.pop("pi_models", None)
    return out


def _sync_batch_locked(
    *,
    paths: CompactionPaths,
    store_payload: dict[str, Any],
    store_changed: bool,
    store_sig: tuple[bool, int, int, int],
    bare_updates: Mapping[str, int],
    pi_exact_updates: Mapping[str, int],
    pi_provider_hint: Mapping[str, str] | None = None,
    create_missing_pi_settings: bool = False,
) -> dict[str, SyncReport]:
    """Validate, stage, and atomically commit all target files (caller must hold all target locks)."""
    c_route_real = _resolve_write_target(paths.claude_routing_path)
    c_set_real = _resolve_write_target(paths.claude_settings_path)
    p_set_real = _resolve_write_target(paths.pi_settings_path)

    c_route_sig = _stat_signature(c_route_real)
    c_set_sig = _stat_signature(c_set_real)
    p_set_sig = _stat_signature(p_set_real)

    claude_routing = _read_json_dict_strict(paths.claude_routing_path, allow_missing=True)
    claude_settings = _read_json_dict_strict(paths.claude_settings_path, allow_missing=True)
    pi_models_raw = _read_json_dict_strict(paths.pi_models_path, allow_missing=True)
    pi_settings = _read_json_dict_strict(paths.pi_settings_path, allow_missing=True)

    all_pi = _list_pi_models(pi_models_raw) if pi_models_raw is not None else []
    routing_models = claude_routing.get("models") if isinstance(claude_routing, dict) else None
    if routing_models is not None and not isinstance(routing_models, dict):
        raise CompactionSyncError(f"Claude model-routing.json 的 models 必须是对象：{paths.claude_routing_path}")

    routing_dirty = False
    claude_settings_dirty = False
    pi_settings_dirty = False
    reports: dict[str, SyncReport] = {}

    def _apply_pi_target(prov: str, mid: str, ctx: int, window: int, warnings: list[str]) -> tuple[bool, bool]:
        nonlocal pi_settings, pi_settings_dirty
        if window > ctx:
            warnings.append(
                f"Pi 模型 {prov}/{mid} 上下文上限仅 {format_window_label(ctx)}，低于目标 {format_window_label(window)}，已跳过 Pi 写入"
            )
            return False, False
        if pi_settings is None:
            if not create_missing_pi_settings:
                warnings.append(f"Pi settings.json 不存在，已跳过写入：{paths.pi_settings_path}")
                return False, False
            pi_settings = {"compaction": {"enabled": True, "modelOverrides": {}}}
            pi_settings_dirty = True
        compaction = pi_settings.get("compaction")
        if compaction is None:
            compaction = {"enabled": True}
            pi_settings["compaction"] = compaction
            pi_settings_dirty = True
        elif not isinstance(compaction, dict):
            raise CompactionSyncError(f"Pi settings.json 的 compaction 必须是对象：{paths.pi_settings_path}")
        overrides = compaction.get("modelOverrides")
        if overrides is None:
            overrides = {}
            compaction["modelOverrides"] = overrides
            pi_settings_dirty = True
        elif not isinstance(overrides, dict):
            raise CompactionSyncError(f"Pi settings.json 的 compaction.modelOverrides 必须是对象：{paths.pi_settings_path}")
        pi_key = f"{prov}/{mid}"
        entry = overrides.get(pi_key)
        if entry is None:
            entry = {}
            overrides[pi_key] = entry
            pi_settings_dirty = True
        elif not isinstance(entry, dict):
            raise CompactionSyncError(f"Pi compaction.modelOverrides[{pi_key!r}] 必须是对象")
        reserve = ctx - window
        changed = entry.get("reserveTokens") != reserve
        if changed:
            entry["reserveTokens"] = reserve
            pi_settings_dirty = True
        return True, changed

    # 1. Process bare/shared model updates (Claude + unambiguous Pi).
    for model_id, window in bare_updates.items():
        warnings: list[str] = []
        r_matched = r_changed = False
        c_matched = c_changed = False
        p_matched = p_changed = False
        pi_keys: list[str] = []

        # Determine Claude eligibility and context bounds.
        in_routing = routing_models is not None and isinstance(routing_models.get(model_id), dict)
        ms = claude_settings.get("modelSettings") if isinstance(claude_settings, dict) else None
        picker = claude_settings.get("modelPicker") if isinstance(claude_settings, dict) else None
        picker_opts = picker.get("options") if isinstance(picker, dict) else None
        in_ms = isinstance(ms, dict) and model_id in ms
        in_picker = isinstance(picker_opts, list) and any(
            isinstance(opt, dict) and opt.get("model") == model_id for opt in picker_opts
        )
        claude_known = in_routing or in_ms or in_picker
        claude_ctx = 0
        if in_routing:
            try:
                claude_ctx = int(routing_models[model_id].get("context_tokens") or 0)
            except (TypeError, ValueError):
                claude_ctx = 0

        if claude_known:
            if window < CLAUDE_MIN_COMPACT_WINDOW:
                warnings.append(
                    f"Claude 要求压缩窗口 ≥ {format_window_label(CLAUDE_MIN_COMPACT_WINDOW)}，已跳过 Claude 写入（目标 {format_window_label(window)}）"
                )
            elif claude_ctx > 0 and window > claude_ctx:
                warnings.append(
                    f"Claude 模型 {model_id} 上下文上限仅 {format_window_label(claude_ctx)}，低于目标 {format_window_label(window)}，已跳过 Claude 写入"
                )
            else:
                if in_routing and routing_models is not None:
                    row = routing_models[model_id]
                    r_matched = True
                    if row.get("auto_compact_window") != window:
                        row["auto_compact_window"] = window
                        routing_dirty = True
                        r_changed = True
                if claude_settings is not None:
                    if ms is None:
                        ms = {}
                        claude_settings["modelSettings"] = ms
                    elif not isinstance(ms, dict):
                        raise CompactionSyncError(f"Claude settings.json 的 modelSettings 必须是对象：{paths.claude_settings_path}")
                    entry = ms.get(model_id)
                    if entry is None:
                        entry = {}
                        ms[model_id] = entry
                    elif not isinstance(entry, dict):
                        raise CompactionSyncError(f"Claude modelSettings[{model_id!r}] 必须是对象")
                    c_matched = True
                    if entry.get("autoCompactWindow") != window:
                        entry["autoCompactWindow"] = window
                        claude_settings_dirty = True
                        c_changed = True
                    if isinstance(picker_opts, list):
                        for opt in picker_opts:
                            if isinstance(opt, dict) and opt.get("model") == model_id:
                                desc = opt.get("description")
                                if isinstance(desc, str):
                                    new_desc = _update_description_compact_label(desc, window)
                                    if new_desc != desc:
                                        opt["description"] = new_desc
                                        claude_settings_dirty = True
                                        c_changed = True

        # Pi target (skip bare fan-out if exact provider override already manages it).
        if all_pi:
            hint_prov = (pi_provider_hint or {}).get(model_id)
            matches, match_warn = _match_pi_models_strict(all_pi, model_id, pi_provider=hint_prov)
            if match_warn:
                warnings.append(match_warn)
            for prov, mid, ctx in matches:
                pi_key = f"{prov}/{mid}"
                if pi_key in pi_exact_updates:
                    continue
                m_ok, m_chg = _apply_pi_target(prov, mid, ctx, window, warnings)
                if m_ok:
                    p_matched = True
                    p_changed = p_changed or m_chg
                    pi_keys.append(pi_key)

        reports[model_id] = SyncReport(
            model_id=model_id,
            window=window,
            store_changed=store_changed,
            claude_settings_matched=c_matched,
            claude_settings_changed=c_changed,
            claude_routing_matched=r_matched,
            claude_routing_changed=r_changed,
            pi_settings_matched=p_matched,
            pi_settings_changed=p_changed,
            pi_keys=tuple(pi_keys),
            warnings=tuple(warnings),
        )

    # 2. Process explicit provider-qualified Pi updates (`pi_models["provider/modelId"]`).
    for full_key, window in pi_exact_updates.items():
        warnings = []
        p_matched = p_changed = False
        pi_keys = []
        matches, match_warn = _match_pi_models_strict(all_pi, full_key, exact_full_key=True)
        if match_warn:
            warnings.append(match_warn)
        for prov, mid, ctx in matches:
            m_ok, m_chg = _apply_pi_target(prov, mid, ctx, window, warnings)
            if m_ok:
                p_matched = True
                p_changed = p_changed or m_chg
                pi_keys.append(f"{prov}/{mid}")
        reports[full_key] = SyncReport(
            model_id=full_key,
            window=window,
            store_changed=store_changed,
            pi_settings_matched=p_matched,
            pi_settings_changed=p_changed,
            pi_keys=tuple(pi_keys),
            warnings=tuple(warnings),
        )

    # 3. Two-phase atomic commit across all modified files.
    to_commit: list[tuple[Path, Mapping[str, Any], int, tuple[bool, int, int, int]]] = []
    if store_changed:
        to_commit.append((paths.store_path, store_payload, 0o600, store_sig))
    if routing_dirty and claude_routing is not None:
        to_commit.append((paths.claude_routing_path, claude_routing, 0o644, c_route_sig))
    if claude_settings_dirty and claude_settings is not None:
        to_commit.append((paths.claude_settings_path, claude_settings, 0o600, c_set_sig))
    if pi_settings_dirty and pi_settings is not None:
        to_commit.append((paths.pi_settings_path, pi_settings, 0o644, p_set_sig))

    _commit_staged_writes(to_commit)
    return reports


def _lock_targets_for(paths: CompactionPaths) -> list[Path]:
    targets = [paths.store_path]
    if paths.claude_routing_path.exists() or paths.claude_routing_path.is_symlink():
        targets.append(paths.claude_routing_path)
    if paths.claude_settings_path.exists() or paths.claude_settings_path.is_symlink():
        targets.append(paths.claude_settings_path)
    if (
        paths.pi_settings_path.exists()
        or paths.pi_settings_path.is_symlink()
        or paths.pi_models_path.exists()
        or paths.pi_models_path.is_symlink()
    ):
        targets.append(paths.pi_settings_path)
    return targets


def set_model_compaction(
    model_id: str,
    window: int,
    *,
    paths: CompactionPaths | None = None,
    env: Mapping[str, str] | None = None,
    pi_provider: str | None = None,
    require_target: str | None = None,
) -> SyncReport:
    """Persist one model's compaction window to the shared store and sync Claude + Pi."""
    canonical = model_id.strip()
    if not canonical:
        raise ValueError("模型 ID 不能为空")
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        raise ValueError("压缩窗口必须是正整数")
    resolved = paths or resolve_paths(env=env)
    _validate_paths_disjoint(resolved)

    with _proper_lock_dirs(_lock_targets_for(resolved)):
        store_real = _resolve_write_target(resolved.store_path)
        store_sig = _stat_signature(store_real)
        raw_store = _read_json_dict_strict(resolved.store_path, allow_missing=True)
        base_store, models, pi_models = _validate_store_payload(raw_store, resolved.store_path)

        pi_models_raw = _read_json_dict_strict(resolved.pi_models_path, allow_missing=True)
        all_pi = _list_pi_models(pi_models_raw) if pi_models_raw is not None else []
        same_id_pi = [row for row in all_pi if row[1] == canonical]

        # Decide whether this Pi edit must be provider-qualified to avoid clobbering siblings.
        use_pi_qualified = bool(pi_provider and len(same_id_pi) > 1)
        if use_pi_qualified:
            assert pi_provider is not None
            full_key = f"{pi_provider}/{canonical}"
            store_changed = pi_models.get(full_key) != window or raw_store is None
            pi_models[full_key] = window
            store_payload = _build_store_payload(base_store, models, pi_models)
            reports = _sync_batch_locked(
                paths=resolved,
                store_payload=store_payload,
                store_changed=store_changed,
                store_sig=store_sig,
                bare_updates={},
                pi_exact_updates={full_key: window},
                create_missing_pi_settings=True,
            )
            report = reports[full_key]
        else:
            store_changed = models.get(canonical) != window or raw_store is None
            models[canonical] = window
            if pi_provider is not None:
                pi_models.pop(f"{pi_provider}/{canonical}", None)
            store_payload = _build_store_payload(base_store, models, pi_models)
            hint = {canonical: pi_provider} if pi_provider else None
            reports = _sync_batch_locked(
                paths=resolved,
                store_payload=store_payload,
                store_changed=store_changed,
                store_sig=store_sig,
                bare_updates={canonical: window},
                pi_exact_updates={},
                pi_provider_hint=hint,
                create_missing_pi_settings=True,
            )
            report = reports[canonical]

        if require_target == "claude" and not report.claude_settings_matched:
            reason = "; ".join(report.warnings) if report.warnings else "未命中 Claude 配置目标"
            raise CompactionSyncError(f"未能更新 Claude 配置：{reason}")
        if require_target == "pi" and not report.pi_settings_matched:
            reason = "; ".join(report.warnings) if report.warnings else "未命中 Pi 配置目标"
            raise CompactionSyncError(f"未能更新 Pi 配置：{reason}")
        return report


def sync_all(
    *,
    paths: CompactionPaths | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, SyncReport]:
    """Synchronize every model in the shared store to Claude and Pi configs."""
    resolved = paths or resolve_paths(env=env)
    _validate_paths_disjoint(resolved)
    with _proper_lock_dirs(_lock_targets_for(resolved)):
        store_real = _resolve_write_target(resolved.store_path)
        store_sig = _stat_signature(store_real)
        raw_store = _read_json_dict_strict(resolved.store_path, allow_missing=True)
        base_store, models, pi_models = _validate_store_payload(raw_store, resolved.store_path)
        if not models and not pi_models:
            return {}
        return _sync_batch_locked(
            paths=resolved,
            store_payload=_build_store_payload(base_store, models, pi_models),
            store_changed=False,
            store_sig=store_sig,
            bare_updates=models,
            pi_exact_updates=pi_models,
            create_missing_pi_settings=True,
        )


def bootstrap_and_sync_all(
    *,
    paths: CompactionPaths | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, int], dict[str, SyncReport]]:
    """Seed the shared store from existing Claude + Pi configs (preserving auto/top-level & store) and sync."""
    resolved = paths or resolve_paths(env=env)
    _validate_paths_disjoint(resolved)
    with _proper_lock_dirs(_lock_targets_for(resolved)):
        store_real = _resolve_write_target(resolved.store_path)
        store_sig = _stat_signature(store_real)
        raw_store = _read_json_dict_strict(resolved.store_path, allow_missing=True)
        base_store, models, pi_models = _validate_store_payload(raw_store, resolved.store_path)

        claude_routing = _read_json_dict_strict(resolved.claude_routing_path, allow_missing=True) or {}
        claude_settings = _read_json_dict_strict(resolved.claude_settings_path, allow_missing=True) or {}
        pi_models_raw = _read_json_dict_strict(resolved.pi_models_path, allow_missing=True) or {}
        pi_settings = _read_json_dict_strict(resolved.pi_settings_path, allow_missing=True) or {}

        # Collect Claude models from BOTH model-routing.json AND settings.json modelSettings.
        claude_candidates: set[str] = set()
        routing_models = claude_routing.get("models")
        if isinstance(routing_models, Mapping):
            claude_candidates.update(k for k in routing_models if isinstance(k, str) and k.strip())
        ms = claude_settings.get("modelSettings")
        if isinstance(ms, Mapping):
            claude_candidates.update(k for k in ms if isinstance(k, str) and k.strip())

        claude_auto_models: set[str] = set()
        for mid in sorted(claude_candidates):
            if mid in models:
                continue
            kind, val = resolve_claude_compaction_state(mid, claude_settings, claude_routing)
            if kind == "auto":
                claude_auto_models.add(mid)
            elif kind == "fixed" and val is not None:
                models[mid] = val

        # Seed remaining Pi models (preserving provider qualification when bare id collides).
        all_pi = _list_pi_models(pi_models_raw)
        id_counts: dict[str, int] = {}
        for _, mid, _ in all_pi:
            id_counts[mid] = id_counts.get(mid, 0) + 1

        for prov, mid, ctx in all_pi:
            full_key = f"{prov}/{mid}"
            val = effective_pi_compaction_window(prov, mid, ctx, pi_settings)
            if val is None or val <= 0:
                continue
            if id_counts.get(mid, 0) > 1:
                if full_key not in pi_models:
                    pi_models[full_key] = val
            else:
                if mid in models:
                    continue
                if mid in claude_auto_models:
                    # Keep Claude's explicit "auto" intact while tracking Pi separately.
                    if full_key not in pi_models:
                        pi_models[full_key] = val
                else:
                    models[mid] = val

        new_payload = _build_store_payload(base_store, models, pi_models)
        store_changed = raw_store is None or new_payload != raw_store
        reports = _sync_batch_locked(
            paths=resolved,
            store_payload=new_payload,
            store_changed=store_changed,
            store_sig=store_sig,
            bare_updates=models,
            pi_exact_updates=pi_models,
            create_missing_pi_settings=True,
        )
        return dict(sorted(models.items())), reports


def _resolve_fzf_editor_choice(
    query: str,
    selected_line: str,
    *,
    context_tokens: int,
    min_tokens: int | None = None,
) -> int:
    selected_val: int | None = None
    if selected_line:
        raw_key = selected_line.split("\t", 1)[0].strip()
        if raw_key.isdecimal():
            selected_val = int(raw_key)

    stripped = query.strip()
    if stripped:
        if selected_val is None or is_explicit_compaction_spec(stripped):
            return parse_compaction_input(stripped, context_tokens=context_tokens, min_tokens=min_tokens)
        return parse_compaction_input(str(selected_val), context_tokens=context_tokens, min_tokens=min_tokens)
    if selected_val is not None:
        return parse_compaction_input(str(selected_val), context_tokens=context_tokens, min_tokens=min_tokens)
    raise ValueError("请选择一个预设，或输入自定义数值（如 400k）")


def _format_preset_line(tokens: int, hint: str, *, color: bool) -> str:
    label = format_window_label(tokens)
    claude_trigger = max(0, tokens - CLAUDE_HEADROOM_TOKENS)
    trigger_note = f"Claude ≈{format_window_label(claude_trigger)} 触发"
    if color:
        visible = (
            f"\x1b[1;34m{label:<6}\x1b[0m  "
            f"{tokens:>9,} tokens  "
            f"\x1b[2m· {trigger_note} · {hint}\x1b[0m"
        )
    else:
        visible = f"{label:<6}  {tokens:>9,} tokens  · {trigger_note} · {hint}"
    return f"{tokens}\t{visible}"


def _run_editor_fzf(
    *,
    executable: str,
    model_id: str,
    display_label: str,
    context_tokens: int,
    current_window: int | None,
    current_note: str,
    presets: list[tuple[int, str]],
    error_message: str,
    initial_query: str,
    color: bool,
) -> tuple[bool, str, str]:
    """Run one iteration of the nested fzf compaction editor. Returns (cancelled, query, selected)."""
    ctx_str = f"{format_window_label(context_tokens)} ({context_tokens:,})" if context_tokens > 0 else "未知"
    if current_note:
        cur_str = current_note
    elif current_window is not None:
        cur_str = f"{format_window_label(current_window)} ({current_window:,})"
    else:
        cur_str = "默认"
    header_line1 = f"模型 {model_id} · 上下文 {ctx_str} · 当前 {cur_str}"
    if error_message:
        header_line2 = f"\x1b[33m{error_message}\x1b[0m" if color else f"! {error_message}"
    else:
        header_line2 = "同步写入 Claude 与 Pi（Claude 实际约提前 33K 触发）"

    default_pos = 1
    if current_window is not None:
        for idx, (val, _) in enumerate(presets, 1):
            if val == current_window:
                default_pos = idx
                break

    height = min(16, max(10, len(presets) + 8))
    command = [
        executable,
        "--delimiter=\t",
        "--with-nth=2",
        "--print-query",
        "--layout=reverse",
        f"--height=~{height}",
        "--border=sharp",
        f"--border-label= 调整压缩窗口 · {display_label} ",
        "--border-label-pos=3",
        "--padding=0,1",
        "--header-first",
        f"--header={header_line1}\n{header_line2}",
        "--prompt=压缩窗口 › ",
        "--ghost=选预设，或输入如 400k / 512Ki / 80%",
        "--info=inline-right",
        "--exact",
        "--no-sort",
        "--cycle",
        "--highlight-line",
        "--pointer=›",
        "--gutter= ",
        "--footer=↑/↓ 选预设 · 直接输入自定义值 · Enter 保存并同步 · Esc 取消",
        "--footer-border=line",
        f"--bind=load:pos({default_pos})+unbind(load)",
        "--bind=enter:accept,double-click:accept,ctrl-c:abort,esc:abort,"
        "ctrl-j:down,ctrl-k:up,ctrl-n:down,ctrl-p:up,tab:down,shift-tab:up,ctrl-u:clear-query",
    ]
    if initial_query:
        command.append(f"--query={initial_query}")
    if color:
        command.append("--ansi")
        command.append(
            "--color=16,fg:-1,bg:-1,fg+:-1:reverse,bg+:-1,"
            "hl:4:bold,hl+:4:reverse:bold,pointer:4:bold,prompt:4:bold,"
            "header:-1:dim,footer:-1:dim,info:-1:dim,border:4,label:4:bold,gutter:-1"
        )
    else:
        command.append("--color=bw")

    payload = "\n".join(_format_preset_line(val, hint, color=color) for val, hint in presets) + "\n"
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("FZF_")}
    proc = subprocess.run(
        command,
        input=payload,
        stdout=subprocess.PIPE,
        text=True,
        env=clean_env,
        check=False,
    )
    if proc.returncode in (130, 2):
        return True, "", ""
    lines = proc.stdout.splitlines()
    query = lines[0] if len(lines) >= 1 else ""
    selected = lines[1] if len(lines) >= 2 else ""
    return False, query, selected


def edit_compaction_interactive(
    *,
    model_id: str,
    display_label: str,
    context_tokens: int,
    current_window: int | None = None,
    current_note: str = "",
    paths: CompactionPaths | None = None,
    env: Mapping[str, str] | None = None,
    pi_provider: str | None = None,
    require_target: str | None = None,
    color: bool = True,
) -> SyncReport | None:
    """Prompt the user to edit a model's compaction window and atomically sync Claude + Pi."""
    resolved = paths or resolve_paths(env=env)
    presets = suggest_presets(context_tokens, current_window)
    fzf_bin = shutil.which("fzf")

    if fzf_bin:
        error_msg = ""
        initial_query = ""
        while True:
            cancelled, query, selected = _run_editor_fzf(
                executable=fzf_bin,
                model_id=model_id,
                display_label=display_label,
                context_tokens=context_tokens,
                current_window=current_window,
                current_note=current_note,
                presets=presets,
                error_message=error_msg,
                initial_query=initial_query,
                color=color,
            )
            if cancelled:
                return None
            try:
                chosen_window = _resolve_fzf_editor_choice(
                    query,
                    selected,
                    context_tokens=context_tokens,
                )
                return set_model_compaction(
                    model_id,
                    chosen_window,
                    paths=resolved,
                    pi_provider=pi_provider,
                    require_target=require_target,
                )
            except (ValueError, CompactionSyncError) as err:
                error_msg = str(err)
                initial_query = query
                continue

    # Plain-text fallback when fzf is unavailable.
    cur_str = current_note or (format_window_label(current_window) if current_window else "默认")
    ctx_str = format_window_label(context_tokens) if context_tokens > 0 else "未知"
    preset_text = " / ".join(format_window_label(val) for val, _ in presets)
    print(f"\n调整压缩窗口 · {display_label} ({model_id})", file=sys.stderr)
    print(f"上下文 {ctx_str} · 当前 {cur_str} · 常用: {preset_text}", file=sys.stderr)
    while True:
        try:
            sys.stderr.write("输入新压缩窗口（如 400k / 512Ki / 80%，空行取消）> ")
            sys.stderr.flush()
            raw = sys.stdin.readline()
        except KeyboardInterrupt:
            return None
        if not raw or not raw.strip():
            return None
        try:
            chosen_window = parse_compaction_input(raw, context_tokens=context_tokens)
            return set_model_compaction(
                model_id,
                chosen_window,
                paths=resolved,
                pi_provider=pi_provider,
                require_target=require_target,
            )
        except (ValueError, CompactionSyncError) as err:
            print(f"保存失败：{err}", file=sys.stderr)
            continue


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage unified Claude + Pi model compaction windows.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("bootstrap", help="Seed shared store from existing Claude/Pi configs and sync both.")
    sub.add_parser("sync", help="Sync shared store to Claude and Pi configs.")
    sub.add_parser("show", help="Show shared store alongside live Claude and Pi compaction windows.")

    p_set = sub.add_parser("set", help="Set compaction window for one model and sync both.")
    p_set.add_argument("model", help="Canonical model ID (e.g. openrouter/claude-opus-5.5)")
    p_set.add_argument("window", help="Target window (e.g. 400k, 512Ki, 950K, 524288, 80%%)")
    p_set.add_argument("--context", type=int, default=0, help="Model context window for validation/%%")
    p_set.add_argument("--pi-provider", default=None, help="Explicit Pi provider when model ID exists in multiple providers")

    ns = parser.parse_args(argv)
    paths = resolve_paths()

    if ns.cmd == "bootstrap":
        store, reports = bootstrap_and_sync_all(paths=paths)
        c_matched = sum(1 for r in reports.values() if r.claude_settings_matched)
        c_changed = sum(1 for r in reports.values() if r.claude_settings_changed)
        p_matched = sum(1 for r in reports.values() if r.pi_settings_matched)
        p_changed = sum(1 for r in reports.values() if r.pi_settings_changed)
        print(f"已初始化并同步 {len(store)} 个共享模型 → {paths.store_path}")
        print(f"Claude: 匹配 {c_matched}（修改 {c_changed}） · Pi: 匹配 {p_matched}（修改 {p_changed}）")
        for r in reports.values():
            for warn in r.warnings:
                print(f"警告 [{r.model_id}]: {warn}", file=sys.stderr)
        return 0

    if ns.cmd == "sync":
        reports = sync_all(paths=paths)
        c_changed = sum(1 for r in reports.values() if r.claude_settings_changed)
        p_changed = sum(1 for r in reports.values() if r.pi_settings_changed)
        print(f"已校验 {len(reports)} 条配置（Claude 修改 {c_changed}，Pi 修改 {p_changed}）")
        for r in reports.values():
            for warn in r.warnings:
                print(f"警告 [{r.model_id}]: {warn}", file=sys.stderr)
        return 0

    if ns.cmd == "set":
        ctx = ns.context
        if ctx <= 0:
            routing = _read_json_dict(paths.claude_routing_path) or {}
            row = (routing.get("models") or {}).get(ns.model)
            if isinstance(row, Mapping):
                ctx = int(row.get("context_tokens") or 0)
            if ctx <= 0:
                pi_models_raw = _read_json_dict(paths.pi_models_path) or {}
                matches, _ = _match_pi_models_strict(_list_pi_models(pi_models_raw), ns.model, pi_provider=ns.pi_provider)
                if matches:
                    ctx = matches[0][2]
        tokens = parse_compaction_input(ns.window, context_tokens=ctx)
        report = set_model_compaction(ns.model, tokens, paths=paths, pi_provider=ns.pi_provider)
        print(
            f"{report.model_id} -> {format_window_label(report.window)} ({report.window:,}) "
            f"[store_changed={report.store_changed}, "
            f"claude_matched={report.claude_settings_matched}/changed={report.claude_settings_changed}, "
            f"pi_matched={report.pi_settings_matched}/changed={report.pi_settings_changed}]"
        )
        for warn in report.warnings:
            print(f"警告: {warn}", file=sys.stderr)
        return 0

    if ns.cmd == "show":
        store = load_store(paths.store_path)
        pi_store = load_pi_store_overrides(paths.store_path)
        c_settings = _read_json_dict(paths.claude_settings_path)
        c_routing = _read_json_dict(paths.claude_routing_path)
        p_models_raw = _read_json_dict(paths.pi_models_path) or {}
        p_settings = _read_json_dict(paths.pi_settings_path)
        all_pi = _list_pi_models(p_models_raw)
        pi_by_mid: dict[str, list[tuple[str, int]]] = {}
        for prov, mid, ctx in all_pi:
            pi_by_mid.setdefault(mid, []).append((prov, ctx))

        print(f"{'模型':32s}  {'共享':>6s}  {'Claude':>7s}  {'Pi':>7s}")
        for mid in sorted(store):
            s_lbl = format_window_label(store[mid])
            c_kind, c_val = resolve_claude_compaction_state(mid, c_settings, c_routing)
            c_lbl = "auto" if c_kind == "auto" else (format_window_label(c_val) if c_val else "—")
            p_entries = pi_by_mid.get(mid, [])
            if len(p_entries) == 1:
                prov, ctx = p_entries[0]
                p_val = effective_pi_compaction_window(prov, mid, ctx, p_settings)
                p_lbl = format_window_label(p_val) if p_val is not None else ("关" if not pi_compaction_enabled(p_settings) else "—")
            elif len(p_entries) > 1:
                p_lbl = f"{len(p_entries)} prov"
            else:
                p_lbl = "—"
            print(f"{mid:32s}  {s_lbl:>6s}  {c_lbl:>7s}  {p_lbl:>7s}")
        for full_key in sorted(pi_store):
            s_lbl = format_window_label(pi_store[full_key])
            prov, mid = full_key.split("/", 1)
            matches = [ctx for p, m, ctx in all_pi if p == prov and m == mid]
            p_val = effective_pi_compaction_window(prov, mid, matches[0], p_settings) if matches else None
            p_lbl = format_window_label(p_val) if p_val is not None else "—"
            print(f"{full_key:32s}  {s_lbl:>6s}  {'—':>7s}  {p_lbl:>7s}")
        return 0

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(_cli_main())
    except (ValueError, CompactionSyncError) as error:
        print(f"compaction-sync: {error}", file=sys.stderr)
        raise SystemExit(1)
