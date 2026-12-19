#!/usr/bin/env python3
"""Read-only, offline inventory of coding agents launched by aipane.

Parses live `ai --help` output (never invokes `ai <tool>` to avoid mutating
tmux pane session registries), resolves symlinks and POSIX shell `exec`
wrappers, fingerprints installation origins from local filesystem metadata,
detects PATH/Caskroom shadows and dirty git source trees, checks whether the
current process is an ancestor of a target agent, and redacts $HOME to `~`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any


SCHEMA_VERSION = 1

TOOL_LINE_RE = re.compile(r"^\s+([a-z0-9])\s+(.+?)\s{2,}\((.+)\)\s*$")
PANE_HELP_VAR_RE = re.compile(r"^\s+([a-z0-9])\s+.+?\(\$\{(AIPANE_[A-Z0-9_]+_LAUNCH_CMD)\}\)\s*$")
CORE_DEFAULT_RE = re.compile(
    r'^\s*typeset\s+-g\s+(AIPANE_[A-Z0-9_]+_LAUNCH_CMD)="\$\{\1:-([^}]+)\}"\s*$'
)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
POSIX_EXEC_RE = re.compile(r"^\s*exec\s+(?:--\s+)?([^\s;&|]+)")
POSIX_SHELLS = {"sh", "dash", "bash", "zsh", "ash", "ksh"}
DEFAULT_CASKROOMS = ("/opt/homebrew/Caskroom", "/usr/local/Caskroom")


class InventoryError(RuntimeError):
    """Raised when the authoritative `ai --help` input cannot be used."""


def redact_home(value: Any, home_str: str) -> Any:
    """Recursively replace leading $HOME paths with `~`."""
    if not home_str:
        return value
    norm_home = home_str.rstrip("/")
    if not norm_home:
        return value
    if isinstance(value, str):
        if value == norm_home:
            return "~"
        prefix = norm_home + "/"
        if prefix in value:
            return value.replace(prefix, "~/")
        return value
    if isinstance(value, list):
        return [redact_home(item, norm_home) for item in value]
    if isinstance(value, dict):
        return {k: redact_home(v, norm_home) for k, v in value.items()}
    return value


def parse_help_text(text: str) -> list[dict[str, str]]:
    """Parse the `Tools:` block from `ai --help`. Fail loudly on drift."""
    lines = text.splitlines()
    in_tools = False
    found_header = False
    tools: list[dict[str, str]] = []

    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not in_tools:
            if stripped == "Tools:":
                in_tools = True
                found_header = True
            continue

        if not stripped:
            break
        if not raw_line[0].isspace():
            break

        match = TOOL_LINE_RE.match(raw_line)
        if not match:
            raise InventoryError(
                f"unable to parse Tools entry at line {lineno}: {raw_line.strip()!r}"
            )
        key, label, launch_cmd = match.group(1), match.group(2).strip(), match.group(3).strip()
        tools.append({"key": key, "label": label, "launch_command": launch_cmd})

    if not found_header:
        raise InventoryError("missing 'Tools:' section in ai --help output")
    if not tools:
        raise InventoryError("no tools parsed from 'Tools:' section in ai --help output")
    return tools


def discover_default_argv0_map(repo_root: Path | None) -> dict[str, str]:
    """Read key -> default argv0 from cmd/pane.zsh + lib/core.zsh (zero hardcoding)."""
    if repo_root is None:
        return {}
    pane_zsh = repo_root / "cmd" / "pane.zsh"
    core_zsh = repo_root / "lib" / "core.zsh"
    if not (pane_zsh.is_file() and core_zsh.is_file()):
        return {}

    var_to_default_cmd: dict[str, str] = {}
    try:
        for line in core_zsh.read_text(encoding="utf-8").splitlines():
            m = CORE_DEFAULT_RE.match(line)
            if m:
                var_to_default_cmd[m.group(1)] = m.group(2)
    except OSError:
        return {}

    key_to_argv0: dict[str, str] = {}
    try:
        for line in pane_zsh.read_text(encoding="utf-8").splitlines():
            m = PANE_HELP_VAR_RE.match(line)
            if m:
                key, var_name = m.group(1), m.group(2)
                default_cmd = var_to_default_cmd.get(var_name)
                if default_cmd:
                    argv0, _, _ = extract_argv0(default_cmd)
                    if argv0:
                        key_to_argv0[key] = argv0
    except OSError:
        return {}
    return key_to_argv0


def fetch_ai_help(search_path: str) -> tuple[str, str]:
    """Obtain live `ai --help` stdout without invoking any agent."""
    ai_bin = shutil.which("ai", path=search_path)
    candidates: list[tuple[list[str], str]] = []
    if ai_bin:
        candidates.append(([ai_bin, "--help"], "ai --help"))
    zsh_bin = shutil.which("zsh", path=search_path) or shutil.which("zsh")
    if zsh_bin:
        candidates.append(([zsh_bin, "-ic", "ai --help"], "zsh -ic 'ai --help'"))

    if not candidates:
        raise InventoryError("neither 'ai' nor 'zsh' found on PATH")

    last_error = "unknown failure"
    for cmd, label in candidates:
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
                env={**os.environ, "PATH": search_path},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = f"{label}: {exc}"
            continue
        if proc.returncode == 0 and "Tools:" in proc.stdout:
            return proc.stdout, label
        err_snippet = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = err_snippet[0] if err_snippet else f"exit code {proc.returncode}"
        last_error = f"{label} failed ({detail})"

    raise InventoryError(f"failed to read live ai --help ({last_error})")


def extract_argv0(launch_command: str) -> tuple[str, list[str], list[str]]:
    """Strip leading `env` and KEY=VAL assignments to extract executable token."""
    warnings: list[str] = []
    try:
        tokens = shlex.split(launch_command)
    except ValueError as exc:
        warnings.append(f"shlex parse fallback for launch_command: {exc}")
        tokens = launch_command.split()

    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "env" or tok.endswith("/env"):
            idx += 1
            while idx < n:
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-u", "-C", "-S"):
                    idx += 2
                    continue
                if sub.startswith("-") and sub != "-":
                    idx += 1
                    continue
                if ENV_ASSIGN_RE.match(sub):
                    idx += 1
                    continue
                break
            continue
        if ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        break

    if idx >= n:
        return "", [], warnings
    return tokens[idx], tokens[idx + 1 :], warnings


def expand_token_path(token: str, home_dir: Path) -> Path:
    if token == "~":
        return home_dir
    if token.startswith("~/"):
        return home_dir / token[2:]
    return Path(token)


def is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def find_all_on_path(name: str, search_path: str) -> list[str]:
    """Return every executable path matching `name` across PATH directories."""
    if not name or "/" in name:
        return []
    found: list[str] = []
    seen_dirs: set[str] = set()
    for raw_dir in search_path.split(os.pathsep):
        directory = raw_dir or "."
        if directory in seen_dirs:
            continue
        seen_dirs.add(directory)
        candidate = Path(directory) / name
        if is_executable_file(candidate):
            found.append(str(candidate))
    return found


def resolve_executable(argv0: str, search_path: str, home_dir: Path) -> str | None:
    if not argv0:
        return None
    if "/" in argv0 or argv0.startswith("~"):
        cand = expand_token_path(argv0, home_dir)
        return str(cand) if is_executable_file(cand) else None
    matches = find_all_on_path(argv0, search_path)
    return matches[0] if matches else None


def follow_symlinks(start: str, max_hops: int = 16) -> tuple[list[str], str]:
    """Walk symlinks hop-by-hop and return (chain, final_resolved_path)."""
    current = Path(os.path.abspath(start))
    chain: list[str] = [str(current)]
    seen: set[str] = {str(current)}

    for _ in range(max_hops):
        if not current.is_symlink():
            break
        try:
            target = os.readlink(current)
        except OSError:
            break
        next_path = Path(target)
        if not next_path.is_absolute():
            next_path = current.parent / next_path
        next_abs = Path(os.path.abspath(str(next_path)))
        if str(next_abs) in seen:
            break
        seen.add(str(next_abs))
        chain.append(str(next_abs))
        current = next_abs

    resolved = os.path.realpath(str(current))
    if resolved != chain[-1]:
        chain.append(resolved)
    return chain, resolved


def inspect_shebang(path: str) -> tuple[str | None, str]:
    """Return (interpreter_name_or_None, decoded_head_text)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8192)
    except OSError:
        return None, ""
    if not head.startswith(b"#!"):
        return None, ""
    first_line = head.splitlines()[0].decode("utf-8", errors="replace")[2:].strip()
    parts = first_line.split()
    if not parts:
        return None, ""
    interp = Path(parts[0]).name
    if interp == "env" and len(parts) >= 2:
        for part in parts[1:]:
            if not part.startswith("-"):
                interp = Path(part).name
                break
    return interp, head.decode("utf-8", errors="replace")


def extract_posix_exec_target(script_text: str) -> str | None:
    """Return the unwrapped target if the script has a single clear `exec <bin>`."""
    targets: list[str] = []
    for line in script_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = POSIX_EXEC_RE.match(stripped)
        if not match:
            continue
        raw = match.group(1).strip("\"'")
        if not raw or "$" in raw or raw.startswith("-"):
            continue
        targets.append(raw)
    if len(targets) == 1:
        return targets[0]
    return None


def read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def classify_origin(resolved_path: str | None) -> dict[str, Any]:
    """Fingerprint installation origin purely from filesystem layout & manifests."""
    empty = {
        "kind": "unknown",
        "prefix": None,
        "package": None,
        "version_hint": None,
        "package_manifest": None,
    }
    if not resolved_path:
        return empty

    path = Path(resolved_path)
    parts = path.parts

    # 1. Homebrew Caskroom: <prefix>/Caskroom/<cask>/<version>/...
    for idx, part in enumerate(parts):
        if part == "Caskroom" and idx + 1 < len(parts):
            prefix = str(Path(*parts[:idx])) if idx > 0 else "/"
            cask = parts[idx + 1]
            ver = parts[idx + 2] if idx + 2 < len(parts) else None
            return {
                "kind": "homebrew-cask",
                "prefix": prefix,
                "package": cask,
                "version_hint": ver,
                "package_manifest": None,
            }

    # 2. Homebrew Cellar: <prefix>/Cellar/<formula>/<version>/...
    for idx, part in enumerate(parts):
        if part == "Cellar" and idx + 1 < len(parts):
            prefix = str(Path(*parts[:idx])) if idx > 0 else "/"
            formula = parts[idx + 1]
            ver = parts[idx + 2] if idx + 2 < len(parts) else None
            return {
                "kind": "homebrew-formula",
                "prefix": prefix,
                "package": formula,
                "version_hint": ver,
                "package_manifest": None,
            }

    # 3. npm node_modules: <prefix>/[lib/]node_modules/[@scope/]<pkg>/...
    nm_indices = [idx for idx, part in enumerate(parts) if part == "node_modules"]
    if nm_indices:
        nm_idx = nm_indices[-1]
        if nm_idx + 1 < len(parts):
            first = parts[nm_idx + 1]
            if first.startswith("@") and nm_idx + 2 < len(parts):
                pkg_name = f"{first}/{parts[nm_idx + 2]}"
                pkg_dir = Path(*parts[: nm_idx + 3])
            else:
                pkg_name = first
                pkg_dir = Path(*parts[: nm_idx + 2])
            if nm_idx >= 1 and parts[nm_idx - 1] == "lib":
                prefix = str(Path(*parts[: nm_idx - 1])) if nm_idx > 1 else "/"
            else:
                prefix = str(Path(*parts[:nm_idx])) if nm_idx > 0 else "/"
            manifest_path = pkg_dir / "package.json"
            manifest = read_json_file(manifest_path) if manifest_path.is_file() else None
            return {
                "kind": "npm",
                "prefix": prefix,
                "package": (manifest.get("name") if manifest else None) or pkg_name,
                "version_hint": manifest.get("version") if manifest else None,
                "package_manifest": str(manifest_path) if manifest_path.is_file() else None,
            }

    # 4. Ancestor package.json declaring this file in "bin" (local/linked npm pkg)
    for parent in path.parents:
        manifest_path = parent / "package.json"
        if manifest_path.is_file():
            manifest = read_json_file(manifest_path)
            if manifest and isinstance(manifest.get("name"), str):
                bin_field = manifest.get("bin")
                bin_targets: list[str] = []
                if isinstance(bin_field, str):
                    bin_targets = [bin_field]
                elif isinstance(bin_field, dict):
                    bin_targets = [v for v in bin_field.values() if isinstance(v, str)]
                for rel in bin_targets:
                    try:
                        if os.path.realpath(str(parent / rel)) == resolved_path:
                            return {
                                "kind": "npm",
                                "prefix": str(parent),
                                "package": manifest.get("name"),
                                "version_hint": manifest.get("version"),
                                "package_manifest": str(manifest_path),
                            }
                    except OSError:
                        continue
            break

    # 5. Cargo bin: .../.cargo/bin/<bin>
    for idx in range(len(parts) - 2):
        if parts[idx] == ".cargo" and parts[idx + 1] == "bin":
            prefix = str(Path(*parts[: idx + 1]))
            return {
                "kind": "cargo",
                "prefix": prefix,
                "package": path.name,
                "version_hint": None,
                "package_manifest": None,
            }

    return {
        "kind": "native-or-custom",
        "prefix": str(path.parent),
        "package": None,
        "version_hint": None,
        "package_manifest": None,
    }


def find_git_root(path: Path, home_dir: Path) -> Path | None:
    """Walk upward to find enclosing `.git` dir/file, stopping before $HOME."""
    try:
        home_real = Path(os.path.realpath(str(home_dir)))
    except OSError:
        home_real = home_dir
    cur = path if path.is_dir() else path.parent
    for candidate in (cur, *cur.parents):
        if candidate == home_real:
            return None
        if (candidate / ".git").exists():
            return candidate
    return None


def detect_local_delta(
    resolved_path: str | None,
    entry_path: str | None,
    origin: dict[str, Any],
    home_dir: Path,
    skip_git: bool,
) -> str:
    """Detect uncommitted local edits relevant to this installation."""
    if skip_git or not resolved_path:
        return "none"
    git_bin = shutil.which("git")
    if not git_bin:
        return "none"

    targets: list[Path] = [Path(resolved_path)]
    if entry_path and entry_path != resolved_path:
        targets.append(Path(entry_path))

    prefix_str = origin.get("prefix")
    prefix_path = Path(os.path.realpath(prefix_str)) if prefix_str else None

    for target in targets:
        repo_root = find_git_root(target, home_dir)
        if not repo_root:
            continue
        dedicated = False
        if origin.get("kind") in ("native-or-custom", "unknown"):
            dedicated = not (repo_root / "cmd" / "pane.zsh").exists()
        elif prefix_path is not None:
            try:
                repo_root.relative_to(prefix_path)
                dedicated = True
            except ValueError:
                dedicated = False

        cmd = [git_bin, "-C", str(repo_root), "status", "--porcelain", "--untracked-files=no"]
        if not dedicated:
            try:
                rel = os.path.relpath(os.path.realpath(str(target)), os.path.realpath(str(repo_root)))
            except ValueError:
                rel = str(target)
            cmd.extend(["--", rel])

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        if proc.returncode != 0:
            return "unknown"
        if proc.stdout.strip():
            return "dirty-source"

    return "none"


def collect_process_table(skip: bool = False) -> list[tuple[int, int, str]]:
    """Return `(pid, ppid, args)` rows from a single `ps` invocation."""
    if skip:
        return []
    ps_bin = shutil.which("ps")
    if not ps_bin:
        return []
    try:
        proc = subprocess.run(
            [ps_bin, "-eo", "pid=,ppid=,args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []

    rows: list[tuple[int, int, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        rows.append((pid, ppid, parts[2]))
    return rows


def collect_ancestor_commands(
    skip: bool,
    process_table: list[tuple[int, int, str]] | None = None,
) -> list[str]:
    """Walk parent PIDs from current process up to PID 1 using a single `ps`."""
    if skip:
        return []
    rows = collect_process_table(skip=False) if process_table is None else process_table
    if not rows:
        return []

    table: dict[int, tuple[int, str]] = {pid: (ppid, args) for pid, ppid, args in rows}
    ancestors: list[str] = []
    cur = os.getppid()
    seen: set[int] = set()
    while cur > 1 and cur not in seen and cur in table:
        seen.add(cur)
        ppid, args = table[cur]
        ancestors.append(args)
        cur = ppid
    return ancestors


def matches_ancestor(ancestors: list[str], candidates: list[str | None]) -> bool:
    if not ancestors:
        return False
    ignore_names = {"node", "python", "python3", "sh", "su", "zsh", "bash", "env"}
    needles: set[str] = set()
    for raw in candidates:
        if not raw:
            continue
        if "/" in raw:
            needles.add(raw)
        base = Path(raw).name
        if base and len(base) >= 2 and base not in ignore_names:
            needles.add(base)

    for cmdline in ancestors:
        tokens = cmdline.split()
        for needle in needles:
            if "/" in needle and needle in cmdline:
                return True
            if "/" not in needle:
                for tok in tokens[:3]:
                    if Path(tok).name == needle:
                        return True
    return False


def discover_caskrooms(override: str | None) -> list[Path]:
    if override is not None:
        if not override.strip():
            return []
        return [Path(p) for p in override.split(os.pathsep) if p and Path(p).is_dir()]
    return [Path(p) for p in DEFAULT_CASKROOMS if Path(p).is_dir()]


def detect_shadows(
    argv0: str,
    entry_path: str | None,
    resolved_path: str | None,
    origin: dict[str, Any],
    search_path: str,
    caskrooms: list[Path],
) -> list[dict[str, Any]]:
    shadows: list[dict[str, Any]] = []
    seen_real: set[str] = set()
    for p in (entry_path, resolved_path):
        if p:
            seen_real.add(os.path.realpath(p))

    names_to_check: list[str] = []
    if argv0:
        names_to_check.append(Path(argv0).name)
    if resolved_path:
        res_name = Path(resolved_path).name
        if res_name not in names_to_check and res_name not in ("cli.js", "bin.js", "index.js"):
            names_to_check.append(res_name)

    for name in names_to_check:
        for candidate in find_all_on_path(name, search_path):
            cand_real = os.path.realpath(candidate)
            if cand_real not in seen_real:
                seen_real.add(cand_real)
                shadows.append({"kind": "path", "name": name, "path": candidate})

    if origin.get("kind") != "homebrew-cask":
        seen_casks: set[str] = set()
        for name in names_to_check:
            if not name or name in seen_casks:
                continue
            for caskroom in caskrooms:
                cask_dir = caskroom / name
                if cask_dir.is_dir():
                    seen_casks.add(name)
                    shadows.append({"kind": "homebrew-cask", "name": name, "path": str(cask_dir)})
                    break

    return shadows


def resolve_executable_chain(
    argv0: str,
    *,
    search_path: str,
    home_dir: Path,
    caskrooms: list[Path],
    skip_git: bool,
) -> dict[str, Any]:
    """Resolve one executable token through symlinks and POSIX sh `exec` wrappers."""
    entry_path = resolve_executable(argv0, search_path, home_dir)
    symlink_chain: list[str] = []
    wrapper_chain: list[str] = []
    via_wrapper = False
    resolution = "missing"
    script_interpreter: str | None = None
    resolved_path: str | None = None

    if entry_path:
        cur_target = entry_path
        for hop in range(4):
            chain, real = follow_symlinks(cur_target)
            if hop == 0:
                symlink_chain = chain
            else:
                symlink_chain.extend([p for p in chain if p not in symlink_chain])
            resolved_path = real
            interp, head_text = inspect_shebang(real)
            if interp is None:
                resolution = "binary"
                break
            script_interpreter = interp
            if interp in POSIX_SHELLS:
                next_target = extract_posix_exec_target(head_text)
                if next_target:
                    next_resolved = resolve_executable(next_target, search_path, home_dir)
                    wrapper_chain.append(real)
                    via_wrapper = True
                    if next_resolved and os.path.realpath(next_resolved) != real:
                        cur_target = next_resolved
                        continue
                    resolution = "wrapper-manual"
                    break
                via_wrapper = True
                resolution = "wrapper-manual"
                break

            tentative_origin = classify_origin(real)
            if tentative_origin["kind"] in ("npm", "homebrew-formula", "homebrew-cask"):
                resolution = "package-entrypoint"
            else:
                via_wrapper = True
                resolution = "wrapper-manual"
            break

    origin = classify_origin(resolved_path)
    if entry_path and resolved_path and origin.get("prefix"):
        try:
            Path(os.path.realpath(entry_path)).relative_to(Path(os.path.realpath(origin["prefix"])))
        except ValueError:
            if wrapper_chain:
                via_wrapper = True

    shadows = detect_shadows(argv0, entry_path, resolved_path, origin, search_path, caskrooms)
    local_delta = detect_local_delta(resolved_path, entry_path, origin, home_dir, skip_git)

    return {
        "argv0": argv0,
        "entry_path": entry_path,
        "resolved_path": resolved_path,
        "symlink_chain": symlink_chain,
        "wrapper_chain": wrapper_chain,
        "via_wrapper": via_wrapper,
        "resolution": resolution,
        "script_interpreter": script_interpreter,
        "origin": origin,
        "shadows": shadows,
        "local_delta": local_delta,
    }


def inspect_tool(
    tool: dict[str, str],
    *,
    default_argv0: str | None,
    search_path: str,
    home_dir: Path,
    caskrooms: list[Path],
    ancestors: list[str],
    skip_git: bool,
) -> dict[str, Any]:
    key = tool["key"]
    label = tool["label"]
    launch_cmd = tool["launch_command"]
    argv0, _, parse_warnings = extract_argv0(launch_cmd)

    info = resolve_executable_chain(
        argv0,
        search_path=search_path,
        home_dir=home_dir,
        caskrooms=caskrooms,
        skip_git=skip_git,
    )

    default_target: dict[str, Any] | None = None
    if (
        info["resolution"] == "wrapper-manual"
        and default_argv0
        and Path(default_argv0).name != Path(argv0).name
    ):
        default_target = resolve_executable_chain(
            default_argv0,
            search_path=search_path,
            home_dir=home_dir,
            caskrooms=caskrooms,
            skip_git=skip_git,
        )

    # Separate wrapper script edits from upstream CLI dirty source trees.
    wrapper_delta = info["local_delta"] if info["resolution"] == "wrapper-manual" else "none"
    effective_delta = (
        default_target["local_delta"]
        if default_target is not None
        else ("none" if info["resolution"] == "wrapper-manual" else info["local_delta"])
    )

    ancestor_candidates: list[str | None] = [argv0, info["entry_path"], info["resolved_path"]]
    if default_target is not None:
        ancestor_candidates.extend(
            [default_target["argv0"], default_target["entry_path"], default_target["resolved_path"]]
        )
    is_self = matches_ancestor(ancestors, ancestor_candidates)

    return {
        "key": key,
        "label": label,
        "launch_command": launch_cmd,
        "argv0": argv0,
        "entry_path": info["entry_path"],
        "resolved_path": info["resolved_path"],
        "symlink_chain": info["symlink_chain"],
        "wrapper_chain": info["wrapper_chain"],
        "via_wrapper": info["via_wrapper"],
        "resolution": info["resolution"],
        "script_interpreter": info["script_interpreter"],
        "origin": info["origin"],
        "shadows": info["shadows"],
        "local_delta": effective_delta,
        "wrapper_delta": wrapper_delta,
        "default_target": default_target,
        "is_self_ancestor": is_self,
        "warnings": parse_warnings,
    }


def filter_tools(
    tools: list[dict[str, str]],
    only_raw: str | None,
    default_argv0_map: dict[str, str] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    if not only_raw:
        return tools, []

    tokens = [t.strip() for t in re.split(r"[\s,]+", only_raw.strip()) if t.strip()]
    if not tokens:
        return tools, []

    defaults = default_argv0_map or {}
    by_key = {t["key"].lower(): t for t in tools}
    selected_keys: list[str] = []
    unmatched: list[str] = []

    for tok in tokens:
        low = tok.lower()
        matched: list[dict[str, str]] = []
        if low in by_key:
            matched = [by_key[low]]
        else:
            for tool in tools:
                argv0, _, _ = extract_argv0(tool["launch_command"])
                argv0_base = Path(argv0).name.lower() if argv0 else ""
                default_base = Path(defaults.get(tool["key"], "")).name.lower()
                if (
                    low == tool["label"].lower()
                    or (argv0_base and low == argv0_base)
                    or (default_base and low == default_base)
                ):
                    matched.append(tool)
            if not matched and len(low) > 1 and all(ch in by_key for ch in low):
                matched = [by_key[ch] for ch in low]

        if not matched:
            unmatched.append(tok)
        else:
            for item in matched:
                if item["key"] not in selected_keys:
                    selected_keys.append(item["key"])

    filtered = [t for t in tools if t["key"] in selected_keys]
    return filtered, unmatched


def detect_companions(search_path: str, repo_root: Path | None) -> dict[str, str | None]:
    names = ("aipane-doctor", "aipane-patch-claude-stop")
    result: dict[str, str | None] = {}
    for name in names:
        found = shutil.which(name, path=search_path)
        if not found and repo_root is not None:
            candidate = repo_root / "bin" / name
            if is_executable_file(candidate):
                found = str(candidate)
        result[name] = found
    return result


def format_human(payload: dict[str, Any]) -> str:
    headers = ("Key", "Label", "Resolution", "Origin", "Resolved / Default Target", "Flags")
    rows: list[tuple[str, str, str, str, str, str]] = []
    for item in payload["tools"]:
        dt = item.get("default_target")
        origin = dt["origin"] if dt else item["origin"]
        origin_desc = origin["kind"]
        if origin.get("package"):
            origin_desc += f" ({origin['package']})"
        target_path = (dt["resolved_path"] if dt else item["resolved_path"]) or "(missing)"
        if dt:
            target_path = f"[via wrapper] {target_path}"
        flags: list[str] = []
        if item["via_wrapper"]:
            flags.append("wrapper")
        shadow_count = len(item["shadows"]) + (len(dt["shadows"]) if dt else 0)
        if shadow_count:
            flags.append(f"shadows:{shadow_count}")
        if item["local_delta"] != "none":
            flags.append(item["local_delta"])
        if item["wrapper_delta"] != "none":
            flags.append(f"wrapper:{item['wrapper_delta']}")
        if item["is_self_ancestor"]:
            flags.append("self")
        rows.append(
            (
                item["key"],
                item["label"],
                item["resolution"],
                origin_desc,
                target_path,
                ",".join(flags) or "-",
            )
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def render(cols: tuple[str, ...]) -> str:
        return "  ".join(cols[i].ljust(widths[i]) for i in range(len(cols))).rstrip()

    lines = [render(headers), render(tuple("-" * w for w in widths))]
    lines.extend(render(row) for row in rows)
    if payload.get("unmatched_filters"):
        lines.append(f"\nUnmatched filters: {', '.join(payload['unmatched_filters'])}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only offline inventory of coding agents launched by aipane."
    )
    parser.add_argument("--json", action="store_true", help="Output JSON (default).")
    parser.add_argument("--human", action="store_true", help="Output human-readable table.")
    parser.add_argument(
        "--only",
        default=None,
        help="Filter tools by key, tool string, label, or argv0 (comma/space separated).",
    )
    parser.add_argument(
        "--help-text",
        default=None,
        help="Fixture: path to saved `ai --help` text instead of executing `ai --help`.",
    )
    parser.add_argument("--path", dest="search_path", default=None, help="Fixture: override PATH.")
    parser.add_argument(
        "--brew-caskroom",
        default=None,
        help="Fixture: override Homebrew Caskroom directory (empty string disables).",
    )
    parser.add_argument("--home", default=None, help="Fixture: override home dir for `~` redaction.")
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Fixture: override aipane repo root for default CLI discovery (empty string disables).",
    )
    parser.add_argument("--no-git", action="store_true", help="Skip git dirty-source checks.")
    parser.add_argument(
        "--no-process-scan",
        action="store_true",
        help="Skip ancestor process scan for self-upgrade detection.",
    )
    return parser


def run_inventory(
    *,
    help_text_path: str | None = None,
    help_text: str | None = None,
    search_path: str | None = None,
    brew_caskroom: str | None = None,
    home: str | None = None,
    repo_root: str | None = None,
    no_git: bool = False,
    no_process_scan: bool = False,
    only: str | None = None,
    process_table: list[tuple[int, int, str]] | None = None,
    redact: bool = True,
) -> dict[str, Any]:
    """Run read-only offline inventory in-process and return the schema-v1 payload."""
    eff_path = search_path if search_path is not None else os.environ.get("PATH", "")
    home_dir = Path(home).expanduser() if home else Path.home()
    fixture_mode = help_text_path is not None or help_text is not None

    if repo_root is not None:
        resolved_repo: Path | None = (
            Path(repo_root).expanduser() if repo_root.strip() else None
        )
    elif fixture_mode:
        resolved_repo = None
    else:
        candidate_root = Path(__file__).resolve().parents[3]
        resolved_repo = (
            candidate_root if (candidate_root / "cmd" / "pane.zsh").is_file() else None
        )

    if help_text is not None:
        raw_help = help_text
        source = "help-text"
    elif help_text_path is not None:
        raw_help = Path(help_text_path).read_text(encoding="utf-8")
        source = "help-text"
    else:
        raw_help, source = fetch_ai_help(eff_path)
    parsed_tools = parse_help_text(raw_help)

    default_argv0_map = discover_default_argv0_map(resolved_repo)
    selected, unmatched = filter_tools(parsed_tools, only, default_argv0_map)
    caskrooms = discover_caskrooms(brew_caskroom)
    ancestors = collect_ancestor_commands(
        skip=no_process_scan or (fixture_mode and process_table is None),
        process_table=process_table,
    )

    items = [
        inspect_tool(
            tool,
            default_argv0=default_argv0_map.get(tool["key"]),
            search_path=eff_path,
            home_dir=home_dir,
            caskrooms=caskrooms,
            ancestors=ancestors,
            skip_git=no_git,
        )
        for tool in selected
    ]

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "source": source,
        "total_discovered": len(parsed_tools),
        "tools": items,
        "unmatched_filters": unmatched,
        "companions": detect_companions(eff_path, resolved_repo),
    }
    return redact_home(payload, str(home_dir)) if redact else payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        redacted = run_inventory(
            help_text_path=args.help_text,
            search_path=args.search_path,
            brew_caskroom=args.brew_caskroom,
            home=args.home,
            repo_root=args.repo_root,
            no_git=args.no_git,
            no_process_scan=args.no_process_scan,
            only=args.only,
            redact=True,
        )
    except (InventoryError, OSError) as exc:
        print(f"inventory: {exc}", file=sys.stderr)
        return 2

    if args.human:
        print(format_human(redacted))
    else:
        print(json.dumps(redacted, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # pragma: no cover - defensive fallback
        print(f"inventory: unexpected error: {exc}", file=sys.stderr)
        raise SystemExit(1)
