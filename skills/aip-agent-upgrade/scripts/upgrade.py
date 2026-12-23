#!/usr/bin/env python3
"""Deep CLI entrypoint for checking, applying, and verifying aipane agent upgrades.

Subcommands:
  check   (default) Strict read-only probe across discovered agents & companions.
  apply   Execute eligible non-gated upgrades concurrently (shared lock_domain serialized).
  verify  Standalone dual-path, native-check, doctor, stop-patch, and smoke verifier.

Exit codes:
  0  Clean completion (updates available in `check` still exit 0).
  1  Execution/verification failure (`failed` or `rolled-back`) or unexpected error.
  2  Hard contract/arg error (`ai --help` drift, bad flags, invalid `--only`/`--plan`).
  3  Partial/blocked (`check`: probe-error/timeout/offline-skipped; `apply`: gated with 0 failures).

Python 3.9+ pure stdlib only.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import inventory  # noqa: E402
import probes  # noqa: E402


OFFLINE_SKIP_MARKER = "skipped package updates (offline mode)"


class UsageError(RuntimeError):
    """Raised on CLI argument or contract errors (exit 2, empty stdout)."""


class _QuietArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def run_managed_cmd(
    argv: list[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run a subprocess isolated in its own process group; killpg on timeout."""
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                out, err = proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    out, err = proc.communicate(timeout=1.0)
                except Exception:
                    out, err = "", ""
            return -1, out or "", (err or "") + f"\ntimeout after {timeout}s (process group killed)", True
        return -1, "", f"timeout after {timeout}s", True
    except OSError as exc:
        return -1, "", str(exc), False


def build_smoke_command(key: str, session_name: str, launch_argv: list[str]) -> list[str]:
    """Construct detached tmux smoke command with strict aipane registry isolation."""
    inner = [
        "env",
        "AIPANE_REGISTRY=/dev/null",
        "AIPANE_NO_SESSION_ID=1",
        *launch_argv,
    ]
    cmd_str = " ".join(shlex.quote(tok) for tok in inner)
    return [
        "tmux",
        "new-session",
        "-d",
        "-s",
        session_name,
        "-x",
        "120",
        "-y",
        "36",
        cmd_str,
    ]


def _resolve_smoke_argv(tool: dict[str, Any]) -> list[str] | None:
    internal = tool.get("_internal") or {}
    entry = internal.get("wrapper_entry_path") or internal.get("entry_path") or internal.get("resolved_path")
    if not entry:
        return None
    return [str(entry)]


def run_tmux_smoke(
    tool: dict[str, Any],
    *,
    timeout: float,
    search_path: str,
) -> dict[str, Any]:
    """Smoke-launch a non-self tool in an isolated detached tmux session and always clean up."""
    if tool.get("is_self_ancestor"):
        return {"status": "skipped", "detail": "never smoke-test self-ancestor tool"}
    if tool.get("action") == "uninstalled":
        return {"status": "skipped", "detail": "uninstalled"}
    tmux_bin = shutil.which("tmux", path=search_path)
    if not tmux_bin:
        return {"status": "skipped", "detail": "tmux not found"}
    launch_argv = _resolve_smoke_argv(tool)
    if not launch_argv:
        return {"status": "skipped", "detail": "no executable entrypoint"}

    session_name = f"aipane-upgrade-smoke-{tool['key']}-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    create_argv = build_smoke_command(tool["key"], session_name, launch_argv)
    create_argv[0] = tmux_bin
    smoke_budget = min(max(timeout, 2.0), 8.0)

    try:
        rc, _, err, timed_out = run_managed_cmd(create_argv, timeout=5.0)
        if rc != 0:
            return {
                "status": "fail",
                "detail": probes._tail_text(err or ("timeout" if timed_out else f"tmux exit {rc}"), max_chars=240, max_lines=3),
            }
        deadline = time.monotonic() + smoke_budget
        last_screen = ""
        exited = False
        while time.monotonic() < deadline:
            rc_c, out_c, _, _ = run_managed_cmd(
                [tmux_bin, "capture-pane", "-t", session_name, "-p"],
                timeout=2.0,
            )
            if rc_c != 0:
                exited = True
                break
            screen = (out_c or "").strip()
            if screen:
                last_screen = screen
                if len(screen) >= 8:
                    break
            time.sleep(0.2)
        if exited and not last_screen:
            return {"status": "fail", "detail": "smoke session exited immediately with empty output"}
        if not last_screen:
            return {"status": "fail", "detail": f"no output rendered within {smoke_budget:.1f}s"}
        return {
            "status": "ok",
            "detail": f"rendered {len(last_screen)} chars in isolated tmux (AIPANE_REGISTRY=/dev/null)",
        }
    finally:
        # Attempt gentle quit before guaranteed session kill
        try:
            run_managed_cmd([tmux_bin, "send-keys", "-t", session_name, "C-c"], timeout=1.5)
            time.sleep(0.15)
        except Exception:
            pass
        try:
            run_managed_cmd([tmux_bin, "kill-session", "-t", session_name], timeout=2.5)
        except Exception:
            pass


def _parse_expect_args(raw_list: list[str] | None) -> dict[str, str]:
    expected: dict[str, str] = {}
    for entry in raw_list or []:
        if "=" not in entry:
            raise UsageError(f"invalid --expect value {entry!r}; expected KEY=VER")
        key, ver = entry.split("=", 1)
        key = key.strip().lower()
        ver = ver.strip()
        if not key or not ver:
            raise UsageError(f"invalid --expect value {entry!r}; expected KEY=VER")
        expected[key] = ver
    return expected


def _load_plan_expectations(plan_arg: str | None) -> dict[str, str]:
    """Read `--plan -` ONCE in parent (or file) and extract expected candidate versions."""
    if not plan_arg:
        return {}
    try:
        raw = sys.stdin.read() if plan_arg == "-" else Path(plan_arg).read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"failed to read --plan {plan_arg!r}: {exc}") from exc
    if not raw.strip():
        raise UsageError(f"empty --plan input ({plan_arg!r})")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise UsageError(f"malformed --plan JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        raise UsageError("--plan JSON must be an object containing a 'tools' list")
    expected: dict[str, str] = {}
    for entry in data["tools"]:
        if not isinstance(entry, dict) or "key" not in entry:
            raise UsageError("--plan tool entry missing 'key'")
        versions = entry.get("versions") if isinstance(entry.get("versions"), dict) else {}
        cand = versions.get("candidate")
        if isinstance(cand, str) and cand:
            expected[str(entry["key"]).lower()] = cand
    return expected


def _parse_allow_gates(raw_list: list[str] | None, allow_self: bool) -> set[str]:
    allowed: set[str] = set()
    for entry in raw_list or []:
        for tok in entry.split(","):
            t = tok.strip()
            if t:
                allowed.add(t)
    if allow_self:
        allowed.add("self-ancestor")
    return allowed


def _snapshot_pi_versions(pi_bin: str, timeout: float) -> dict[str, str | None]:
    rc, out, _, _ = probes.run_readonly_cmd([pi_bin, "list", "--no-approve"], timeout=min(timeout, 10.0))
    if rc != 0:
        return {}
    snap: dict[str, str | None] = {}
    for entry in probes.parse_pi_list(out):
        ver: str | None = None
        mp = Path(entry["path"]) / "package.json"
        if mp.is_file():
            pdata = inventory.read_json_file(mp)
            if pdata and isinstance(pdata.get("version"), str):
                ver = pdata["version"]
        snap[entry["spec"]] = ver
    return snap


def _version_reached(actual: str | None, candidate: str | None) -> bool:
    """Return True iff measured post-upgrade version reaches or exceeds candidate."""
    if not actual or not candidate:
        return False
    cmp = probes.compare_semver(actual, candidate)
    if cmp is not None:
        return cmp >= 0
    return actual == candidate


def _measure_dual_version(internal: dict[str, Any], timeout: float) -> tuple[str | None, str | None, bool]:
    """Freshly measure resolved/entry version and (if wrapped) launch version."""
    eff_bin = internal.get("entry_path") or internal.get("resolved_path")
    res_ver: str | None = None
    if eff_bin:
        rc_v, out_v, err_v, _ = probes.run_readonly_cmd([eff_bin, "--version"], timeout=min(timeout, 6.0))
        if rc_v == 0:
            res_ver = probes.extract_version((out_v or err_v).strip())

    wrap_bin = internal.get("wrapper_entry_path")
    launch_ver: str | None = None
    if wrap_bin:
        rc_w, out_w, err_w, _ = probes.run_readonly_cmd([wrap_bin, "--version"], timeout=min(timeout, 6.0))
        if rc_w == 0:
            launch_ver = probes.extract_version((out_w or err_w).strip())
    else:
        launch_ver = res_ver

    consistent = bool(res_ver and launch_ver and res_ver == launch_ver)
    return res_ver, launch_ver, consistent


def _execute_tool_upgrade(
    tool: dict[str, Any],
    *,
    timeout: float,
    force_extensions: bool,
    lock_map: dict[str, threading.Lock],
    grok_baseline: dict[str, Any] | None,
    search_path: str,
    brew_state: dict[str, Any] | None = None,
) -> bool:
    """Execute one eligible tool upgrade in-place. Returns True if anything mutated."""
    t0 = time.monotonic()
    internal = tool.get("_internal") or {}
    cmd = tool.get("planned_command")
    ext = tool.get("extensions")
    is_pi = isinstance(ext, dict)
    is_brew = tool.get("adapter") in ("homebrew-cask", "homebrew-formula")
    mutated = False
    before_ver = tool["versions"]["before"]
    cand_ver = tool["versions"]["candidate"]
    cmp = probes.compare_semver(before_ver, cand_ver)
    needs_cli_upgrade = (cmp is not None and cmp < 0) or (
        before_ver is not None and cand_ver is not None and cmp is None and before_ver != cand_ver
    )

    def _run_cmd(
        argv: list[str],
        *,
        env_override: dict[str, str | None] | None = None,
    ) -> tuple[int, str, str, bool]:
        env = dict(os.environ)
        env.update(internal.get("env_extra") or {})
        if env_override:
            for k, v in env_override.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return run_managed_cmd(argv, timeout=timeout, env=env, cwd=internal.get("cwd"))

    if needs_cli_upgrade:
        if not isinstance(cmd, list) or not cmd:
            tool["action"] = "blocked"
            tool["status"] = "已拦截"
            tool["gates"] = probes._dedupe(tool["gates"] + ["unknown-adapter"])
            tool["reasons"].append("missing planned_command")
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return False

        # Resolve argv[0] via search_path if bare command name
        exec_argv = list(cmd)
        if "/" not in exec_argv[0]:
            resolved_cmd = shutil.which(exec_argv[0], path=search_path)
            if resolved_cmd:
                exec_argv[0] = resolved_cmd

        ld = tool.get("lock_domain")
        seen_brew_seq = 0
        if ld:
            lock = lock_map.setdefault(ld, threading.Lock())
            with lock:
                if is_brew and brew_state is not None:
                    seen_brew_seq = int(brew_state.get("update_seq", 0))
                rc, out, err, timed_out = _run_cmd(exec_argv)
        else:
            rc, out, err, timed_out = _run_cmd(exec_argv)

        combined_cli_out = (err + "\n" + out).strip()
        tail = probes._tail_text(combined_cli_out, max_chars=500, max_lines=10)
        if rc != 0:
            tool["status"] = "失败"
            tool["action"] = "blocked"
            reason = f"command timed out after {timeout}s" if timed_out else f"command exited {rc}"
            tool["reasons"].append(reason)
            if tail:
                tool["verify"]["evidence"].append(tail)
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return False
        if tail:
            tool["verify"]["evidence"].append(tail)

        # Fresh dual-path version check (never keep stale pre-upgrade values)
        res_ver, launch_ver, consistent = _measure_dual_version(internal, timeout)

        # Lazy Homebrew index refresh: if `brew upgrade` exited 0 under HOMEBREW_NO_AUTO_UPDATE=1
        # but the local index was stale (version still below candidate), run `brew update` once per
        # batch under the shared homebrew lock and retry the upgrade.
        if is_brew and brew_state is not None and not _version_reached(res_ver, cand_ver):
            brew_lock = lock_map.setdefault(ld or "homebrew", threading.Lock())
            retried = False
            with brew_lock:
                if int(brew_state.get("update_seq", 0)) == 0 and brew_state.get("update_error") is None:
                    rc_u, out_u, err_u, to_u = _run_cmd(
                        [exec_argv[0], "update"],
                        env_override={"HOMEBREW_NO_AUTO_UPDATE": None},
                    )
                    if rc_u == 0:
                        brew_state["update_seq"] = 1
                    else:
                        u_reason = f"brew update timed out after {timeout}s" if to_u else f"brew update exited {rc_u}"
                        brew_state["update_error"] = u_reason
                        u_tail = probes._tail_text((err_u + "\n" + out_u).strip(), max_chars=500, max_lines=10)
                        if u_tail:
                            tool["verify"]["evidence"].append(u_tail)
                if brew_state.get("update_error"):
                    tool["reasons"] = probes._dedupe(tool["reasons"] + [str(brew_state["update_error"])])
                elif int(brew_state.get("update_seq", 0)) > seen_brew_seq:
                    retried = True
                    rc2, out2, err2, to2 = _run_cmd(exec_argv)
                    combined_cli_out = (err2 + "\n" + out2).strip()
                    tail2 = probes._tail_text(combined_cli_out, max_chars=500, max_lines=10)
                    tool["verify"]["evidence"].append("refreshed Homebrew index via brew update and retried")
                    if rc2 != 0:
                        tool["status"] = "失败"
                        tool["action"] = "blocked"
                        reason2 = (
                            f"retry command timed out after {timeout}s" if to2 else f"retry command exited {rc2}"
                        )
                        tool["reasons"].append(reason2)
                        if tail2:
                            tool["verify"]["evidence"].append(tail2)
                        tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                        return False
                    if tail2:
                        tool["verify"]["evidence"].append(tail2)
            if retried:
                res_ver, launch_ver, consistent = _measure_dual_version(internal, timeout)

        tool["versions"]["resolved_check"] = res_ver
        tool["versions"]["launch_check"] = launch_ver
        tool["versions"]["final"] = res_ver
        tool["versions"]["consistent"] = consistent

        cli_changed = bool(res_ver and (before_ver is None or res_ver != before_ver))
        if not res_ver or not launch_ver or not consistent:
            mutated = cli_changed
            tool["status"] = "失败"
            tool["action"] = "verify-failed"
            if not res_ver or not launch_ver:
                tool["reasons"].append("post-upgrade version check failed")
            else:
                tool["reasons"].append(
                    f"dual-path version mismatch after upgrade: resolved ({res_ver}) != launch ({launch_ver})"
                )
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return mutated

        if not _version_reached(res_ver, cand_ver):
            mutated = cli_changed
            cmp_before = probes.compare_semver(before_ver, res_ver) if before_ver else None
            is_downgrade = cmp_before is not None and cmp_before < 0
            is_kimi_rollout_hold = (
                tool["adapter"] == "kimi-native"
                and "staged-rollout" in tool.get("advisories", [])
                and not is_downgrade
                and "to update manually, run:" not in combined_cli_out.lower()
            )
            if is_kimi_rollout_hold:
                tool["status"] = "已拦截"
                tool["action"] = "blocked"
                tool["gates"] = probes._dedupe(tool["gates"] + ["staged-rollout"])
                tool["reasons"].append(
                    f"staged rollout kept version at {res_ver} (manifest reports {cand_ver})"
                )
            else:
                tool["status"] = "失败"
                tool["action"] = "verify-failed"
                if res_ver == before_ver:
                    tool["reasons"].append(
                        f"post-upgrade version unchanged ({res_ver}; expected {cand_ver})"
                    )
                elif is_downgrade:
                    tool["reasons"].append(
                        f"unexpected downgrade after upgrade ({before_ver} -> {res_ver}; expected {cand_ver})"
                    )
                else:
                    tool["reasons"].append(
                        f"post-upgrade version {res_ver} did not reach candidate {cand_ver}"
                    )
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return mutated

        mutated = True
    elif is_pi:
        res_ver, launch_ver, consistent = _measure_dual_version(internal, timeout)
        if res_ver:
            tool["versions"]["resolved_check"] = res_ver
            tool["versions"]["final"] = res_ver
        if launch_ver:
            tool["versions"]["launch_check"] = launch_ver
        if res_ver and launch_ver:
            tool["versions"]["consistent"] = consistent

    # Pi user extensions handled sequentially inside Pi's own worker
    if is_pi:
        pi_bin = internal.get("entry_path") or internal.get("resolved_path") or "pi"
        can_skip = (
            not force_extensions
            and ext.get("git_count", 0) == 0
            and ext.get("all_npm_up_to_date") is True
            and not any(g in ("probe-error", "offline-skipped") for g in ext.get("gates", []))
        )
        if can_skip:
            tool["verify"]["evidence"].append("verified-noop-via-registry")
        else:
            before_snap = _snapshot_pi_versions(pi_bin, timeout)
            rc_e, out_e, err_e, timed_out_e = run_managed_cmd(
                [pi_bin, "update", "--extensions", "--no-approve"],
                timeout=timeout,
            )
            combined = (out_e + "\n" + err_e).strip()
            ext_tail = probes._tail_text(combined, max_chars=500, max_lines=10)
            if OFFLINE_SKIP_MARKER in combined.lower():
                ext["offline_skipped"] = True
                tool["gates"] = probes._dedupe(tool["gates"] + ["offline-skipped"])
                tool["reasons"].append("Pi extensions skipped (offline mode); exit 0 does not mean up-to-date")
                if ext_tail:
                    tool["verify"]["evidence"].append(ext_tail)
                tool["status"] = "已拦截"
                tool["action"] = "blocked"
                tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                return mutated
            if rc_e != 0:
                tool["reasons"].append(
                    f"pi update --extensions --no-approve failed ({'timeout' if timed_out_e else f'exit {rc_e}'})"
                )
                if ext_tail:
                    tool["verify"]["evidence"].append(ext_tail)
                tool["status"] = "失败"
                tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                return mutated
            after_snap = _snapshot_pi_versions(pi_bin, timeout)
            changed_exts: list[str] = []
            for pkg_row in ext.get("packages", []):
                spec = pkg_row["spec"]
                new_v = after_snap.get(spec)
                old_v = before_snap.get(spec, pkg_row.get("installed"))
                if new_v and new_v != old_v:
                    changed_exts.append(f"{spec}: {old_v} -> {new_v}")
                    pkg_row["installed"] = new_v
                    mutated = True
            if changed_exts:
                tool["verify"]["evidence"].append("extensions updated: " + ", ".join(changed_exts))
            elif ext_tail:
                tool["verify"]["evidence"].append(ext_tail)

    # Native post-upgrade checks (read-only)
    if tool["adapter"] == "npm":
        prefix = tool["origin"].get("prefix")
        manifest_path = internal.get("package_manifest")
        # If prefix is redacted? Internal stays raw before final redaction
        bin_chk = probes.check_npm_bin_symlinks(manifest_path, prefix)
        sq_chk = probes.check_better_sqlite3_memory(manifest_path, search_path)
        if sq_chk["status"] != "not-applicable":
            tool["verify"]["native_check"] = sq_chk
        else:
            tool["verify"]["native_check"] = bin_chk
        if bin_chk["status"] == "fail":
            tool["verify"]["evidence"].append(f"broken bin symlinks: {', '.join(bin_chk['broken'])}")
            tool["status"] = "失败"
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return mutated
        if sq_chk["status"] == "fail":
            tool["verify"]["evidence"].append(f"native check failed: {sq_chk['detail']}")
            tool["status"] = "失败"
            tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            return mutated

    if tool["adapter"] == "grok-native" and mutated:
        gbin = internal.get("entry_path") or internal.get("resolved_path")
        if grok_baseline and gbin:
            after_inspect = probes.capture_grok_inspect(gbin, timeout=min(timeout, 10.0))
            diff = probes.diff_grok_inspect(grok_baseline, after_inspect)
            if diff["new_errors"] or diff["new_warnings"]:
                tool["verify"]["evidence"].append(
                    f"grok inspect new errors={len(diff['new_errors'])}, warnings={len(diff['new_warnings'])}"
                )
                tool["verify"]["grok_inspect_diff"] = diff

    if mutated:
        tool["status"] = "已升级"
        tool["action"] = "up-to-date"
    else:
        tool["versions"]["final"] = tool["versions"]["resolved_check"] or before_ver
        tool["status"] = "已是最新"
        tool["action"] = "up-to-date"

    tool["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return mutated


def _should_run_smoke(smoke_mode: str, tool: dict[str, Any], mutated: bool) -> bool:
    if tool.get("is_self_ancestor") or tool.get("action") == "uninstalled":
        return False
    if smoke_mode == "none":
        return False
    if smoke_mode == "all":
        return True
    return mutated  # auto


def format_human_report(payload: dict[str, Any]) -> str:
    headers = ("#", "Key", "Label", "Status", "Action", "Before", "Target/Final", "Size", "Gates/Notes")
    rows: list[tuple[str, ...]] = []
    for idx, t in enumerate(payload.get("tools", []), start=1):
        est = t["network"].get("estimated_bytes")
        if isinstance(est, int):
            size_str = f"{est / (1024 * 1024):.1f}MiB" if est >= 1024 * 1024 else f"{est}B"
            if t["network"].get("size_basis") == "unpacked-upper":
                size_str = f"<={size_str}"
        else:
            size_str = "unknown"
        after = t["versions"].get("final") or t["versions"].get("candidate") or "-"
        notes = ",".join(t.get("gates") or []) or ",".join(t.get("advisories") or []) or "-"
        rows.append((
            str(idx),
            str(t["key"]),
            str(t["label"]),
            str(t["status"]),
            str(t["action"]),
            str(t["versions"].get("before") or "-"),
            str(after),
            size_str,
            notes,
        ))
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))

    def _line(cols: tuple[str, ...]) -> str:
        return "  ".join(cols[i].ljust(widths[i]) for i in range(len(cols))).rstrip()

    lines = [
        f"mode={payload['mode']} checked_at={payload['checked_at']} elapsed={payload['elapsed_ms']}ms "
        f"batch_est={payload['batch_estimated_bytes']}B unknown_sizes={payload['unknown_size_count']}",
        _line(headers),
        _line(tuple("-" * w for w in widths)),
    ]
    lines.extend(_line(r) for r in rows)
    summary_parts = [f"{k}:{v}" for k, v in (payload.get("summary") or {}).items() if v]
    lines.append("summary: " + (", ".join(summary_parts) or "none"))
    doc = payload.get("doctor") or {}
    lines.append(f"doctor: {doc.get('status')} (errors={doc.get('errors', 0)}, warnings={doc.get('warnings', 0)})")
    sp = payload.get("claude_stop_patch") or {}
    lines.append(f"claude_stop_patch: {sp.get('status')}")
    if payload.get("unmatched_filters"):
        lines.append("unmatched_filters: " + ", ".join(payload["unmatched_filters"]))
    return "\n".join(lines)


def _check_exit_code(payload: dict[str, Any]) -> int:
    for t in payload.get("tools", []):
        if t["action"] == "uninstalled":
            continue
        if t["network"]["probe_status"] in ("probe-error", "timeout", "offline-skipped"):
            return 3
        if any(g in ("probe-error", "offline-skipped") for g in t.get("gates", [])):
            return 3
    return 0


def _apply_exit_code(payload: dict[str, Any]) -> int:
    tools = payload.get("tools", [])
    if any(t["status"] in ("失败", "已回退") for t in tools):
        return 1
    if any(t["status"] == "已拦截" for t in tools):
        return 3
    return 0


def _verify_exit_code(payload: dict[str, Any]) -> int:
    tools = payload.get("tools", [])
    for t in tools:
        if t["status"] == "失败":
            return 1
        if t["verify"]["native_check"].get("status") == "fail":
            return 1
        if t["verify"]["smoke"].get("status") == "fail":
            return 1
        if t["versions"].get("consistent") is False:
            return 1
    doc = payload.get("doctor") or {}
    if doc.get("status") == "fail":
        return 1
    return 0


def _add_common_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--only", default=None, help="Filter tools by key, tool string, label, or argv0.")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-operation timeout in seconds.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output (default).")
    parser.add_argument("--human", action="store_true", help="Emit human-readable table.")


def build_parser() -> argparse.ArgumentParser:
    parser = _QuietArgumentParser(description="Check, apply, and verify aipane agent upgrades.")
    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser("check", help="Strict read-only check across agents.")
    _add_common_selection_args(p_check)
    track_c = p_check.add_mutually_exclusive_group()
    track_c.add_argument("--pre", action="store_true", help="Query prerelease track where supported.")
    track_c.add_argument("--channel", default=None, help="Query named release channel where supported.")
    p_check.add_argument("--offline", action="store_true", help="Skip all network probes (mark offline-skipped).")
    p_check.add_argument("--confirm-above-bytes", type=int, default=None, help="Gate single tool >= N bytes.")
    p_check.add_argument("--confirm-batch-above-bytes", type=int, default=None, help="Gate batch >= N bytes.")

    p_apply = sub.add_parser("apply", help="Apply eligible upgrades concurrently.")
    _add_common_selection_args(p_apply)
    p_apply.add_argument("--plan", default=None, help="Read JSON plan from `-` (stdin once) or file path for TOCTOU check.")
    p_apply.add_argument("--expect", action="append", default=None, help="Expected target version KEY=VER (repeatable).")
    track_a = p_apply.add_mutually_exclusive_group()
    track_a.add_argument("--pre", action="store_true", help="Allow prerelease track request.")
    track_a.add_argument("--channel", default=None, help="Request named release channel.")
    p_apply.add_argument("--allow-gate", action="append", default=None, help="Explicitly override a hard gate (repeatable/comma).")
    p_apply.add_argument("--confirm-above-bytes", type=int, default=None, help="Gate single tool >= N bytes.")
    p_apply.add_argument("--confirm-batch-above-bytes", type=int, default=None, help="Gate batch >= N bytes.")
    p_apply.add_argument("--force-extensions", action="store_true", help="Run Pi extension update even if registry probe matched latest.")
    p_apply.add_argument("--smoke", choices=("auto", "none", "all"), default="auto", help="Detached temp-tmux smoke policy.")
    p_apply.add_argument("--allow-self", action="store_true", help="Permit upgrading self-ancestor tool last.")

    p_verify = sub.add_parser("verify", help="Verify installed entrypoints, native checks, doctor, and smoke.")
    _add_common_selection_args(p_verify)
    p_verify.add_argument("--smoke", choices=("auto", "none", "all"), default="none", help="Detached temp-tmux smoke policy.")

    return parser


def _validate_only(args: argparse.Namespace, inv_payload: dict[str, Any]) -> None:
    if args.only is not None and not args.only.strip():
        raise UsageError("--only must not be empty")
    if args.only and not inv_payload.get("tools"):
        raise UsageError(f"--only {args.only!r} matched no tools")


def execute(
    argv: list[str] | None = None,
    *,
    help_text_path: str | None = None,
    search_path: str | None = None,
    home: str | None = None,
    brew_caskroom: str | None = None,
    repo_root: str | None = None,
    no_git: bool = False,
    no_process_scan: bool = False,
    endpoints: dict[str, str] | None = None,
    npm_registry_override: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    """Core entrypoint usable both from CLI `main()` and offline unit tests."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv:
        raw_argv = ["check"]
    elif raw_argv[0] not in ("check", "apply", "verify", "-h", "--help"):
        raw_argv = ["check", *raw_argv]

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.command is None:
        args.command = "check"

    eff_path = search_path if search_path is not None else os.environ.get("PATH", "")
    home_dir = Path(home).expanduser() if home else Path.home()
    t_start = time.monotonic()

    # Validate --plan / --expect before touching anything else (read stdin once)
    plan_expected: dict[str, str] = {}
    cli_expected: dict[str, str] = {}
    if args.command == "apply":
        plan_expected = _load_plan_expectations(args.plan)
        cli_expected = _parse_expect_args(args.expect)
    expected_map = {**plan_expected, **cli_expected}

    # Single ps table shared by inventory ancestor detection & open-session scan
    fixture_mode = help_text_path is not None
    proc_table = inventory.collect_process_table(skip=no_process_scan or fixture_mode)

    inv_payload = inventory.run_inventory(
        help_text_path=help_text_path,
        search_path=eff_path,
        brew_caskroom=brew_caskroom,
        home=str(home_dir),
        repo_root=repo_root,
        no_git=no_git,
        no_process_scan=no_process_scan,
        only=args.only,
        process_table=proc_table if not fixture_mode else None,
        redact=False,
    )
    _validate_only(args, inv_payload)
    if args.only and inv_payload.get("unmatched_filters"):
        # Fail closed? Only fail if nothing matched (already handled above); keep unmatched in JSON.
        pass

    probe_timeout = min(max(float(args.timeout), 1.0), 15.0)

    if args.command == "check":
        raw_payload = probes.run_probes(
            inv_payload,
            home_dir=home_dir,
            search_path=eff_path,
            process_table=proc_table,
            pre=args.pre,
            channel=args.channel,
            offline=args.offline,
            timeout=probe_timeout,
            confirm_above_bytes=args.confirm_above_bytes,
            confirm_batch_above_bytes=args.confirm_batch_above_bytes,
            include_doctor=True,
            include_claude_stop=True,
            endpoints=endpoints,
            npm_registry_override=npm_registry_override,
            env=env,
            keep_internal=False,
        )
        raw_payload["elapsed_ms"] = int((time.monotonic() - t_start) * 1000)
        redacted = probes.redact_payload(raw_payload, str(home_dir))
        return _check_exit_code(redacted), redacted, "human" if args.human else "json"

    if args.command == "verify":
        raw_payload = probes.run_probes(
            inv_payload,
            home_dir=home_dir,
            search_path=eff_path,
            process_table=proc_table,
            offline=True,
            timeout=probe_timeout,
            include_doctor=True,
            include_claude_stop=True,
            endpoints=endpoints,
            npm_registry_override=npm_registry_override,
            env=env,
            keep_internal=True,
        )
        raw_payload["mode"] = "verify"
        # Reset offline gates since verify checks local state only
        smoke_targets = [
            t for t in raw_payload["tools"] if _should_run_smoke(args.smoke, t, mutated=False)
        ]
        if smoke_targets:
            with ThreadPoolExecutor(max_workers=min(6, len(smoke_targets))) as pool:
                futs = {
                    pool.submit(run_tmux_smoke, t, timeout=probe_timeout, search_path=eff_path): t
                    for t in smoke_targets
                }
                for fut in as_completed(futs):
                    futs[fut]["verify"]["smoke"] = fut.result()
        for t in raw_payload["tools"]:
            t["gates"] = [g for g in t["gates"] if g != "offline-skipped"]
            if t["action"] != "uninstalled":
                if (
                    t["verify"]["native_check"].get("status") == "fail"
                    or t["verify"]["smoke"].get("status") == "fail"
                    or t["versions"].get("consistent") is False
                ):
                    t["status"] = "失败"
                    t["action"] = "verify-failed"
                else:
                    t["status"] = "仅检查"
                    t["action"] = "verified"
        raw_payload["summary"] = probes.summarize_states(raw_payload["tools"])
        raw_payload["elapsed_ms"] = int((time.monotonic() - t_start) * 1000)
        stripped = probes.strip_internal(raw_payload)
        redacted = probes.redact_payload(stripped, str(home_dir))
        redacted["ok"] = _verify_exit_code(redacted) == 0
        return _verify_exit_code(redacted), redacted, "human" if args.human else "json"

    # apply mode: fresh in-memory probe + doctor baseline before mutating
    allowed_gates = _parse_allow_gates(args.allow_gate, args.allow_self)
    raw_payload = probes.run_probes(
        inv_payload,
        home_dir=home_dir,
        search_path=eff_path,
        process_table=proc_table,
        pre=args.pre,
        channel=args.channel,
        offline=False,
        timeout=probe_timeout,
        confirm_above_bytes=args.confirm_above_bytes,
        confirm_batch_above_bytes=args.confirm_batch_above_bytes,
        include_doctor=True,
        include_claude_stop=True,
        endpoints=endpoints,
        npm_registry_override=npm_registry_override,
        env=env,
        keep_internal=True,
    )
    raw_payload["mode"] = "apply"
    baseline_doctor = raw_payload["doctor"]

    eligible_non_self: list[dict[str, Any]] = []
    eligible_self: list[dict[str, Any]] = []

    for tool in raw_payload["tools"]:
        if tool["action"] == "uninstalled":
            continue
        k_low = tool["key"].lower()
        if k_low in expected_map:
            if tool["versions"].get("candidate") != expected_map[k_low]:
                tool["gates"] = probes._dedupe(tool["gates"] + ["plan-drift"])
                tool["reasons"].append(
                    f"TOCTOU version drift: expected {expected_map[k_low]}, got {tool['versions'].get('candidate')}"
                )
                tool["action"] = "blocked"
                tool["status"] = "已拦截"
                continue

        # Check remaining hard gates
        blocking = [g for g in tool["gates"] if g not in allowed_gates]
        if blocking:
            tool["status"] = "已拦截"
            if tool["action"] != "self-upgrade-last":
                tool["action"] = "blocked"
            continue

        # If all gates were explicitly overridden, decide if there is work to do
        before_ver = tool["versions"].get("before")
        cand_ver = tool["versions"].get("candidate")
        cmp = probes.compare_semver(before_ver, cand_ver)
        has_cli_update = (cmp is not None and cmp < 0) or (
            before_ver is not None and cand_ver is not None and cmp is None and before_ver != cand_ver
        )
        ext = tool.get("extensions")
        has_ext_work = isinstance(ext, dict) and (
            args.force_extensions or ext.get("has_npm_updates") or ext.get("git_count", 0) > 0
        )
        if not has_cli_update and not has_ext_work:
            if isinstance(ext, dict) and ext.get("all_npm_up_to_date") and ext.get("git_count", 0) == 0:
                tool["verify"]["evidence"].append("verified-noop-via-registry")
            tool["action"] = "up-to-date"
            tool["status"] = "已是最新"
            continue

        if tool.get("is_self_ancestor"):
            eligible_self.append(tool)
        else:
            eligible_non_self.append(tool)

    # Capture grok inspect baseline only if grok is eligible
    grok_baseline: dict[str, Any] | None = None
    for t in eligible_non_self:
        if t["adapter"] == "grok-native":
            gbin = (t.get("_internal") or {}).get("entry_path") or (t.get("_internal") or {}).get("resolved_path")
            grok_baseline = probes.capture_grok_inspect(gbin, timeout=min(probe_timeout, 10.0))
            break

    lock_map: dict[str, threading.Lock] = {}
    brew_state: dict[str, Any] = {"update_seq": 0, "update_error": None}
    mutated_keys: set[str] = set()
    mutated_tools: list[dict[str, Any]] = []

    if eligible_non_self:
        with ThreadPoolExecutor(max_workers=min(8, len(eligible_non_self))) as pool:
            futs = {
                pool.submit(
                    _execute_tool_upgrade,
                    t,
                    timeout=float(args.timeout),
                    force_extensions=args.force_extensions,
                    lock_map=lock_map,
                    grok_baseline=grok_baseline,
                    search_path=eff_path,
                    brew_state=brew_state,
                ): t
                for t in eligible_non_self
            }
            for fut in as_completed(futs):
                t = futs[fut]
                if fut.result():
                    mutated_keys.add(t["key"])
                    mutated_tools.append(t)

    # Self-ancestor tool runs strictly last (only when explicitly allowed)
    for t in eligible_self:
        if _execute_tool_upgrade(
            t,
            timeout=float(args.timeout),
            force_extensions=args.force_extensions,
            lock_map=lock_map,
            grok_baseline=grok_baseline,
            search_path=eff_path,
            brew_state=brew_state,
        ):
            mutated_keys.add(t["key"])
            mutated_tools.append(t)

    # Post-upgrade smoke (only mutated non-self tools in auto mode)
    smoke_targets = [
        t for t in raw_payload["tools"] if _should_run_smoke(args.smoke, t, mutated=(t["key"] in mutated_keys))
    ]
    if smoke_targets:
        with ThreadPoolExecutor(max_workers=min(6, len(smoke_targets))) as pool:
            futs = {
                pool.submit(run_tmux_smoke, t, timeout=probe_timeout, search_path=eff_path): t
                for t in smoke_targets
            }
            for fut in as_completed(futs):
                t = futs[fut]
                res = fut.result()
                t["verify"]["smoke"] = res
                if res.get("status") == "fail":
                    t["status"] = "失败"
                    t["reasons"].append(f"smoke check failed: {res.get('detail')}")

    # Re-run companions once only if >=1 tool mutated
    if mutated_keys:
        companions = inv_payload.get("companions") or {}
        after_doctor = probes.run_aipane_doctor(companions.get("aipane-doctor"), timeout=max(probe_timeout, 12.0))
        after_doctor["diff"] = probes.diff_doctor_reports(baseline_doctor, after_doctor)
        raw_payload["doctor"] = after_doctor
        if any(t["adapter"] == "claude-native" and t["key"] in mutated_keys for t in raw_payload["tools"]):
            raw_payload["claude_stop_patch"] = probes.run_claude_stop_patch_check(
                companions.get("aipane-patch-claude-stop"),
                claude_installed=True,
                timeout=min(probe_timeout, 10.0),
            )
        for sess in raw_payload.get("open_sessions", []):
            if sess["key"] in mutated_keys:
                sess["stale"] = True

    raw_payload["summary"] = probes.summarize_states(raw_payload["tools"])
    raw_payload["elapsed_ms"] = int((time.monotonic() - t_start) * 1000)
    stripped = probes.strip_internal(raw_payload)
    redacted = probes.redact_payload(stripped, str(home_dir))
    rc = _apply_exit_code(redacted)
    redacted["ok"] = rc == 0
    return rc, redacted, "human" if args.human else "json"


def main(argv: list[str] | None = None) -> int:
    try:
        rc, payload, fmt = execute(argv)
    except (UsageError, inventory.InventoryError, OSError) as exc:
        print(f"upgrade: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - defensive fallback
        print(f"upgrade: unexpected error: {exc}", file=sys.stderr)
        return 1

    if payload is not None:
        if fmt == "human":
            print(format_human_report(payload))
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
