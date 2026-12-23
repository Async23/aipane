#!/usr/bin/env python3
"""Read-only concurrent probe engine for aip-agent-upgrade.

Strictly zero-write: never executes `brew update`, `grok update --check`,
`pi update`, `verify-native-install.mjs`, or any command that mutates caches,
locks, configs, or tmux session registries. Python 3.9+ pure stdlib.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import inventory


SCHEMA_VERSION = 1

TERMINAL_STATES = (
    "已升级",
    "已是最新",
    "仅检查",
    "未安装",
    "已拦截",
    "已回退",
    "失败",
)

HARD_GATES = (
    "dirty-source",
    "breaking-major",
    "cross-track",
    "coupling-conflict",
    "unknown-origin",
    "unknown-adapter",
    "self-ancestor",
    "ext-git-dirty",
    "ext-git-ahead",
    "size-threshold",
    "probe-error",
    "offline-skipped",
)

DEFAULT_ENDPOINTS: dict[str, str] = {
    "npm_registry": "https://registry.npmjs.org",
    "brew_api_cask": "https://formulae.brew.sh/api/cask/{token}.json",
    "brew_api_formula": "https://formulae.brew.sh/api/formula/{token}.json",
    "claude_latest": "https://downloads.claude.ai/claude-code-releases/latest",
    "claude_stable": "https://downloads.claude.ai/claude-code-releases/stable",
    "claude_manifest": "https://downloads.claude.ai/claude-code-releases/{version}/manifest.json",
    "grok_stable": "https://x.ai/cli/stable",
    "grok_alpha": "https://x.ai/cli/alpha",
    "grok_gcs_stable": "https://storage.googleapis.com/grok-build-public-artifacts/cli/stable",
    "grok_gcs_alpha": "https://storage.googleapis.com/grok-build-public-artifacts/cli/alpha",
    "grok_binary": "https://storage.googleapis.com/grok-build-public-artifacts/cli/grok-{version}-{platform}",
    "kimi_latest_json": "https://code.kimi.com/kimi-code/latest.json",
    "kimi_latest_text": "https://code.kimi.com/kimi-code/latest",
    "agy_releases_latest": "https://github.com/google-antigravity/antigravity-cli/releases/latest",
}

PROXY_ENV_CANDIDATES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024

SEMVER_RE = re.compile(
    r"(?<![A-Za-z0-9._-])v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?(?![A-Za-z0-9._-])"
)
CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)
RELEASE_TAG_RE = re.compile(r"/releases/tag/([^/?#]+)")
VALIDATED_VER_RE = re.compile(r'UPSTREAM_VALIDATED_VERSION\s*=\s*"([^"]+)"')
VALIDATED_VERS_RE = re.compile(r"UPSTREAM_VALIDATED_VERSIONS\s*(?::\s*readonly\s+|=\s*)\[(.*?)\]", re.DOTALL)
QUOTED_STR_RE = re.compile(r'"([^"]+)"')
GROK_TRACK_RE = re.compile(r"\[([A-Za-z0-9_-]+)\]\s*$")
DOCTOR_LINE_RE = re.compile(r"^(OK|WARN|FAIL)\s+(.+)$")

AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token)?\s*[^\s,;\"']+")
BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
URL_WITH_QUERY_RE = re.compile(r"(https?://[^\s\"'<>?#]+)\?([^\s\"'<>#]+)")
QUERY_PAIR_RE = re.compile(r"([^=&]+)=([^&]*)")
SECRET_KV_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|client[_-]?secret|private[_-]?key|secret|password|passwd|cookie|"
    r"credential|token|signature|sig|x-amz-signature|x-goog-signature)[A-Za-z0-9_.-]*)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;\"'&)]+)"
)
KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[bpars]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,})\b"
)
NPM_RC_REGISTRY_RE = re.compile(r"^\s*(@[A-Za-z0-9._-]+:)?registry\s*=\s*(.+?)\s*$")
SECRET_CLI_FLAG_RE = re.compile(r"(?i)(--(?:token|api-key|password|secret|auth)\s+)(\"[^\"]*\"|'[^']*'|[^\s]+)")
DOCTOR_NUM_COUNT_RE = re.compile(r"\b\d+\s+(?:sqlite|proto|shadowed|suspected orphans?|codex|pi|live|new conversations?|logs?|error\(s\)|warning\(s\))\b", re.IGNORECASE)
DOCTOR_KV_NUM_RE = re.compile(r"\b(suspected_orphans|database_locked|another_opener|scanned_logs|new_conversations|age|size)=\d+\b", re.IGNORECASE)
DOCTOR_LAST_DAYS_RE = re.compile(r"\blast\s+\d+d\b", re.IGNORECASE)
DOCTOR_BYTES_RE = re.compile(r"\(\d+B\)", re.IGNORECASE)
DOCTOR_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?\b")
DOCTOR_UUID_LIST_RE = re.compile(r":\s*[0-9a-f]{8}-[0-9a-f-]{27}(?:,\s*[0-9a-f-]{36})*(?:\s*\(\+\d+\s+more\))?", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def redact_secrets(value: Any) -> Any:
    """Recursively scrub URL query values, auth headers, bearer tokens, and secret KV pairs."""
    if isinstance(value, str):
        text = AUTH_HEADER_RE.sub(r"\1<redacted>", value)
        text = BEARER_RE.sub(r"\1<redacted>", text)

        def _scrub_url(match: re.Match[str]) -> str:
            base, query = match.group(1), match.group(2)
            parts: list[str] = []
            for seg in query.split("&"):
                qm = QUERY_PAIR_RE.match(seg)
                if qm:
                    parts.append(f"{qm.group(1)}=<redacted>")
                elif seg:
                    parts.append("<redacted>")
            return f"{base}?{'&'.join(parts)}"

        text = URL_WITH_QUERY_RE.sub(_scrub_url, text)
        text = SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
        text = SECRET_CLI_FLAG_RE.sub(r"\1<redacted>", text)
        text = KNOWN_TOKEN_RE.sub("<redacted>", text)
        return text
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, dict):
        return {k: redact_secrets(v) for k, v in value.items()}
    return value


def _redact_keys_and_values(value: Any, home_str: str) -> Any:
    if isinstance(value, dict):
        return {
            _redact_keys_and_values(k, home_str) if isinstance(k, str) else k: _redact_keys_and_values(v, home_str)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_keys_and_values(item, home_str) for item in value]
    return redact_secrets(inventory.redact_home(value, home_str))


def redact_payload(value: Any, home_str: str) -> Any:
    return _redact_keys_and_values(value, home_str)


def detect_proxy_env_names(env: dict[str, str] | None = None) -> list[str]:
    source = os.environ if env is None else env
    return [name for name in PROXY_ENV_CANDIDATES if source.get(name)]


def _tail_text(text: str, max_chars: int = 800, max_lines: int = 12) -> str:
    if not text:
        return ""
    lines = text.strip().splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return redact_secrets(joined)


def run_readonly_cmd(
    argv: list[str],
    *,
    timeout: float = 8.0,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run a bounded read-only command with stdin=/dev/null. Returns (rc, out, err, timed_out)."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", False
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s", True
    except OSError as exc:
        return -1, "", str(exc), False


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    follow_redirects: bool = True,
    max_redirects: int = 6,
    read_bytes: int | None = MAX_HTTP_BODY_BYTES,
) -> dict[str, Any]:
    """Perform a zero-write HTTP request tracking redirects and final host.

    Never writes caches or downloads full package bodies when `read_bytes == 0`.
    """
    opener = build_opener(_NoRedirectHandler)
    current_url = url
    req_headers = {"User-Agent": "aipane-agent-upgrade/1"}
    if headers:
        req_headers.update(headers)

    redirects = 0
    while True:
        parsed = urlparse(current_url)
        if parsed.scheme not in ("http", "https"):
            return {
                "ok": False,
                "status": None,
                "error_kind": "probe-error",
                "error": f"unsupported URL scheme: {parsed.scheme!r}",
                "headers": {},
                "body": b"",
                "final_url": current_url,
                "final_host": (parsed.hostname or "").lower() or None,
                "location": None,
            }
        req = Request(current_url, method=method, headers=req_headers)
        status: int | None = None
        resp_headers: dict[str, str] = {}
        body = b""
        resp_obj: Any = None
        try:
            resp_obj = opener.open(req, timeout=timeout)
            status = getattr(resp_obj, "status", None) or resp_obj.getcode()
            resp_headers = {k.lower(): v for k, v in resp_obj.headers.items()}
            if read_bytes is None or read_bytes > 0:
                limit = MAX_HTTP_BODY_BYTES if read_bytes is None else read_bytes
                raw = resp_obj.read(limit + 1)
                if len(raw) > limit:
                    resp_obj.close()
                    return {
                        "ok": False,
                        "status": status,
                        "error_kind": "probe-error",
                        "error": f"response exceeded {limit} bytes",
                        "headers": resp_headers,
                        "body": b"",
                        "final_url": current_url,
                        "final_host": (parsed.hostname or "").lower() or None,
                        "location": resp_headers.get("location"),
                    }
                if resp_headers.get("content-encoding", "").lower() == "gzip" and raw:
                    try:
                        decompressed = gzip.decompress(raw)
                        if len(decompressed) > MAX_HTTP_BODY_BYTES:
                            raise ValueError("gzip response too large")
                        body = decompressed
                    except Exception:
                        body = raw
                else:
                    body = raw
            resp_obj.close()
        except HTTPError as err:
            status = err.code
            resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else ())}
            try:
                err.close()
            except Exception:
                pass
            if status in (301, 302, 303, 307, 308):
                loc = resp_headers.get("location")
                if not follow_redirects or not loc:
                    return {
                        "ok": True,
                        "status": status,
                        "error_kind": None,
                        "error": None,
                        "headers": resp_headers,
                        "body": b"",
                        "final_url": current_url,
                        "final_host": (parsed.hostname or "").lower() or None,
                        "location": loc,
                    }
                if redirects >= max_redirects:
                    return {
                        "ok": False,
                        "status": status,
                        "error_kind": "probe-error",
                        "error": "too many redirects",
                        "headers": resp_headers,
                        "body": b"",
                        "final_url": current_url,
                        "final_host": (parsed.hostname or "").lower() or None,
                        "location": loc,
                    }
                current_url = urljoin(current_url, loc)
                redirects += 1
                continue
            return {
                "ok": False,
                "status": status,
                "error_kind": "probe-error",
                "error": f"HTTP {status}",
                "headers": resp_headers,
                "body": b"",
                "final_url": current_url,
                "final_host": (parsed.hostname or "").lower() or None,
                "location": resp_headers.get("location"),
            }
        except (socket.timeout, TimeoutError) as exc:
            return {
                "ok": False,
                "status": None,
                "error_kind": "timeout",
                "error": str(exc) or "request timed out",
                "headers": {},
                "body": b"",
                "final_url": current_url,
                "final_host": (parsed.hostname or "").lower() or None,
                "location": None,
            }
        except URLError as exc:
            reason = exc.reason
            is_timeout = isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower()
            return {
                "ok": False,
                "status": None,
                "error_kind": "timeout" if is_timeout else "probe-error",
                "error": str(reason),
                "headers": {},
                "body": b"",
                "final_url": current_url,
                "final_host": (parsed.hostname or "").lower() or None,
                "location": None,
            }
        except OSError as exc:
            return {
                "ok": False,
                "status": None,
                "error_kind": "probe-error",
                "error": str(exc),
                "headers": {},
                "body": b"",
                "final_url": current_url,
                "final_host": (parsed.hostname or "").lower() or None,
                "location": None,
            }

        loc = resp_headers.get("location")
        if status in (301, 302, 303, 307, 308) and follow_redirects and loc:
            if redirects >= max_redirects:
                return {
                    "ok": False,
                    "status": status,
                    "error_kind": "probe-error",
                    "error": "too many redirects",
                    "headers": resp_headers,
                    "body": b"",
                    "final_url": current_url,
                    "final_host": (parsed.hostname or "").lower() or None,
                    "location": loc,
                }
            current_url = urljoin(current_url, loc)
            redirects += 1
            continue

        return {
            "ok": status is not None and 200 <= status < 400,
            "status": status,
            "error_kind": None if (status is not None and 200 <= status < 400) else "probe-error",
            "error": None if (status is not None and 200 <= status < 400) else f"HTTP {status}",
            "headers": resp_headers,
            "body": body,
            "final_url": current_url,
            "final_host": (parsed.hostname or "").lower() or None,
            "location": loc,
        }


def probe_remote_size(
    url: str,
    *,
    use_range_get: bool,
    timeout: float = 8.0,
) -> tuple[int | None, str, list[str], str | None]:
    """Return `(bytes_or_None, size_basis, final_hosts, error_kind)` without downloading body."""
    if use_range_get:
        resp = http_request(
            url,
            method="GET",
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            timeout=timeout,
            follow_redirects=True,
            read_bytes=0,
        )
        hosts = [resp["final_host"]] if resp.get("final_host") else []
        if not resp["ok"]:
            return None, "unknown", hosts, resp.get("error_kind")
        cr = resp["headers"].get("content-range", "")
        m = CONTENT_RANGE_RE.search(cr)
        if resp["status"] == 206 and m:
            return int(m.group(1)), "exact", hosts, None
        cl = resp["headers"].get("content-length")
        if resp["status"] == 200 and cl and cl.isdigit():
            return int(cl), "content-length", hosts, None
        return None, "unknown", hosts, None

    resp = http_request(
        url,
        method="HEAD",
        headers={"Accept-Encoding": "identity"},
        timeout=timeout,
        follow_redirects=True,
        read_bytes=0,
    )
    hosts = [resp["final_host"]] if resp.get("final_host") else []
    if not resp["ok"]:
        return None, "unknown", hosts, resp.get("error_kind")
    cl = resp["headers"].get("content-length")
    if cl and cl.isdigit():
        return int(cl), "content-length", hosts, None
    return None, "unknown", hosts, None


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# SemVer parsing, ordering, and range matching (pure stdlib)
# ---------------------------------------------------------------------------

def parse_semver(raw: str | None) -> tuple[int, int, int, tuple[str, ...]] | None:
    if not raw:
        return None
    m = SEMVER_RE.search(raw.strip())
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = tuple(m.group(4).split(".")) if m.group(4) else ()
    return (major, minor, patch, pre)


def extract_version(text: str | None) -> str | None:
    if not text:
        return None
    m = SEMVER_RE.search(text)
    if not m:
        return None
    ver = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    if m.group(4):
        ver = f"{ver}-{m.group(4)}"
    return ver


def compare_semver(a: str | None, b: str | None) -> int | None:
    pa, pb = parse_semver(a), parse_semver(b)
    if pa is None or pb is None:
        return None
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    pre_a, pre_b = pa[3], pb[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    for ia, ib in zip(pre_a, pre_b):
        if ia == ib:
            continue
        na, nb = ia.isdigit(), ib.isdigit()
        if na and nb:
            return -1 if int(ia) < int(ib) else 1
        if na != nb:
            return -1 if na else 1
        return -1 if ia < ib else 1
    if len(pre_a) == len(pre_b):
        return 0
    return -1 if len(pre_a) < len(pre_b) else 1


def _cmp_core(a: tuple[int, int, int, tuple[str, ...]], b: tuple[int, int, int, tuple[str, ...]]) -> int:
    va = f"{a[0]}.{a[1]}.{a[2]}" + (f"-{'.'.join(a[3])}" if a[3] else "")
    vb = f"{b[0]}.{b[1]}.{b[2]}" + (f"-{'.'.join(b[3])}" if b[3] else "")
    res = compare_semver(va, vb)
    return 0 if res is None else res


def _match_comparator(ver: tuple[int, int, int, tuple[str, ...]], tok: str) -> bool:
    tok = tok.strip()
    if not tok or tok in ("*", "x", "X"):
        return True
    if tok.startswith("^"):
        raw = tok[1:].lstrip("v")
        nums = raw.split("-")[0].split(".")
        try:
            maj = int(nums[0])
            min_ = int(nums[1]) if len(nums) > 1 and nums[1].isdigit() else 0
            pat = int(nums[2]) if len(nums) > 2 and nums[2].isdigit() else 0
        except ValueError:
            return True
        pre = tuple(raw.split("-", 1)[1].split(".")) if "-" in raw else ()
        low = (maj, min_, pat, pre)
        if _cmp_core(ver, low) < 0:
            return False
        if maj > 0:
            return ver[:3] < (maj + 1, 0, 0)
        if min_ > 0:
            return ver[:3] < (0, min_ + 1, 0)
        return ver[:3] < (0, 0, pat + 1)
    if tok.startswith("~"):
        raw = tok[1:].lstrip("v")
        nums = raw.split("-")[0].split(".")
        try:
            maj = int(nums[0])
            min_ = int(nums[1]) if len(nums) > 1 and nums[1].isdigit() else None
            pat = int(nums[2]) if len(nums) > 2 and nums[2].isdigit() else 0
        except ValueError:
            return True
        if min_ is None:
            return (maj, 0, 0) <= ver[:3] < (maj + 1, 0, 0)
        return (maj, min_, pat) <= ver[:3] < (maj, min_ + 1, 0)

    for op in (">=", "<=", ">", "<", "="):
        if tok.startswith(op):
            rhs_raw = tok[len(op):].strip().lstrip("v")
            nums = rhs_raw.split("-")[0].split(".")
            if len(nums) < 3:
                try:
                    maj = int(nums[0])
                    min_ = int(nums[1]) if len(nums) > 1 and nums[1].isdigit() else None
                except ValueError:
                    return True
                if op == ">=":
                    low = (maj, min_ if min_ is not None else 0, 0)
                    return ver[:3] >= low
                if op == "<":
                    high = (maj + 1, 0, 0) if min_ is None else (maj, min_, 0)
                    return ver[:3] < high
                if op == ">":
                    if min_ is None:
                        return ver[:3] >= (maj + 1, 0, 0)
                    return ver[:3] >= (maj, min_ + 1, 0)
                if op == "<=":
                    if min_ is None:
                        return ver[:3] < (maj + 1, 0, 0)
                    return ver[:3] < (maj, min_ + 1, 0)
                if op == "=":
                    if min_ is None:
                        return ver[0] == maj
                    return ver[0] == maj and ver[1] == min_
            rhs = parse_semver(rhs_raw)
            if rhs is None:
                return True
            cmp = _cmp_core(ver, rhs)
            if op == ">=":
                return cmp >= 0
            if op == "<=":
                return cmp <= 0
            if op == ">":
                return cmp > 0
            if op == "<":
                return cmp < 0
            return cmp == 0

    rhs = parse_semver(tok)
    if rhs is None:
        return True
    return _cmp_core(ver, rhs) == 0


def matches_semver_range(version: str | None, range_expr: str | None) -> bool | None:
    """Return True/False if both version and range_expr parse, else None."""
    ver = parse_semver(version)
    if ver is None or not range_expr or not range_expr.strip():
        return None
    branches = [b.strip() for b in range_expr.split("||") if b.strip()]
    if not branches:
        return None
    for branch in branches:
        # Collapse spaces around operators like ">= 24"
        normalized = re.sub(r"([<>=^~]+)\s+", r"\1", branch)
        tokens = [t for t in normalized.split() if t]
        if all(_match_comparator(ver, tok) for tok in tokens):
            return True
    return False


def is_breaking_major(before: str | None, candidate: str | None) -> bool:
    pa, pb = parse_semver(before), parse_semver(candidate)
    if pa is None or pb is None:
        return False
    return pb[0] > pa[0]


def is_prerelease(version: str | None) -> bool:
    p = parse_semver(version)
    return bool(p and p[3])


def detect_platform_key() -> tuple[str, str]:
    """Return (claude_platform, grok_platform) dynamically."""
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = machine in ("arm64", "aarch64")
    if sys_name == "darwin":
        return ("darwin-arm64" if is_arm else "darwin-x64", "macos-aarch64" if is_arm else "macos-x86_64")
    if sys_name == "linux":
        return ("linux-arm64" if is_arm else "linux-x64", "linux-aarch64" if is_arm else "linux-x86_64")
    return (f"{sys_name}-{machine}", f"{sys_name}-{machine}")


# ---------------------------------------------------------------------------
# Effective npm registry configuration (env + .npmrc, zero secrets read)
# ---------------------------------------------------------------------------

def _parse_npmrc_registries(path: Path) -> tuple[str | None, dict[str, str]]:
    default_reg: str | None = None
    scoped: dict[str, str] = {}
    if not path.is_file():
        return None, {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        m = NPM_RC_REGISTRY_RE.match(stripped)
        if not m:
            continue
        scope_prefix, raw_url = m.group(1), m.group(2).strip().strip("\"'")
        if "${" in raw_url or not (raw_url.startswith("http://") or raw_url.startswith("https://")):
            continue
        norm = raw_url.rstrip("/")
        if scope_prefix:
            scoped[scope_prefix[:-1].lower()] = norm
        else:
            default_reg = norm
    return default_reg, scoped


def resolve_npm_registry(
    package_name: str,
    *,
    home_dir: Path,
    prefix: str | None = None,
    env: dict[str, str] | None = None,
    default_registry: str | None = None,
) -> str:
    """Resolve effective npm registry honoring scoped env/.npmrc without leaking tokens."""
    source_env = os.environ if env is None else env
    fallback = (default_registry or DEFAULT_ENDPOINTS["npm_registry"]).rstrip("/")
    scope: str | None = None
    if package_name.startswith("@") and "/" in package_name:
        scope = package_name.split("/", 1)[0].lower()

    # Environment overrides (case-insensitive npm_config_*)
    env_lower = {k.lower(): v for k, v in source_env.items() if v}
    if scope:
        scoped_env = env_lower.get(f"npm_config_{scope}:registry")
        if scoped_env and (scoped_env.startswith("http://") or scoped_env.startswith("https://")):
            return scoped_env.rstrip("/")

    # Check .npmrc files (lowest -> highest precedence: prefix -> user)
    eff_default = fallback
    eff_scoped: dict[str, str] = {}
    rc_paths: list[Path] = []
    if prefix:
        rc_paths.append(Path(prefix) / "etc" / "npmrc")
    rc_paths.append(home_dir / ".npmrc")
    for rc in rc_paths:
        d_reg, s_reg = _parse_npmrc_registries(rc)
        if d_reg:
            eff_default = d_reg
        eff_scoped.update(s_reg)

    global_env = env_lower.get("npm_config_registry")
    if global_env and (global_env.startswith("http://") or global_env.startswith("https://")):
        eff_default = global_env.rstrip("/")

    if scope and scope in eff_scoped:
        return eff_scoped[scope]
    return eff_default


def fetch_npm_package(
    package_name: str,
    *,
    registry: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    encoded = quote(package_name, safe="")
    url = f"{registry.rstrip('/')}/{encoded}"
    resp = http_request(
        url,
        method="GET",
        headers={
            "Accept": "application/vnd.npm.install-v1+json, application/json;q=0.9",
            "Accept-Encoding": "gzip",
        },
        timeout=timeout,
    )
    if not resp["ok"]:
        return {
            "ok": False,
            "url": url,
            "error_kind": resp.get("error_kind") or "probe-error",
            "error": resp.get("error"),
            "final_host": resp.get("final_host"),
        }
    try:
        data = json.loads(resp["body"].decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("packument not an object")
    except Exception as exc:
        return {
            "ok": False,
            "url": url,
            "error_kind": "probe-error",
            "error": f"invalid JSON: {exc}",
            "final_host": resp.get("final_host"),
        }
    return {
        "ok": True,
        "url": url,
        "data": data,
        "final_host": resp.get("final_host"),
    }


def fetch_npm_version_meta(
    package_name: str,
    version: str,
    *,
    registry: str,
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    encoded = quote(package_name, safe="")
    url = f"{registry.rstrip('/')}/{encoded}/{quote(version, safe='')}"
    resp = http_request(
        url,
        method="GET",
        headers={"Accept": "application/json", "Accept-Encoding": "gzip"},
        timeout=timeout,
    )
    if not resp["ok"]:
        return None
    try:
        data = json.loads(resp["body"].decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def extract_npm_release_url(packument: dict[str, Any], ver_meta: dict[str, Any] | None = None) -> str | None:
    sources = [ver_meta or {}, packument]
    for src in sources:
        homepage = src.get("homepage")
        if isinstance(homepage, str) and homepage.startswith(("https://", "http://")):
            return homepage.split("#", 1)[0]
        repo = src.get("repository")
        raw = repo.get("url") if isinstance(repo, dict) else (repo if isinstance(repo, str) else None)
        if isinstance(raw, str):
            if raw.startswith("git+"):
                raw = raw[4:]
            if raw.endswith(".git"):
                raw = raw[:-4]
            if raw.startswith(("https://", "http://")):
                return raw
    return None


def is_pnpm_profile(prefix: str | None) -> bool:
    if not prefix:
        return False
    p = Path(prefix)
    return (p / "pnpm-workspace.yaml").is_file() or (p / "pnpm-lock.yaml").is_file()


def build_npm_upgrade_cmd(
    package_name: str,
    version: str,
    prefix: str,
    ver_meta: dict[str, Any],
) -> tuple[list[str], str]:
    """Derive npm or pnpm install argv dynamically from target version metadata."""
    if is_pnpm_profile(prefix):
        return ["pnpm", "add", f"{package_name}@{version}"], "pnpm-profile"

    cmd = ["npm", "install", "-g", "--prefix", prefix, f"{package_name}@{version}"]
    scripts = ver_meta.get("scripts") if isinstance(ver_meta.get("scripts"), dict) else {}
    has_install_script = bool(ver_meta.get("hasInstallScript")) or any(
        k in scripts for k in ("preinstall", "install", "postinstall")
    )
    if has_install_script:
        opt_deps = ver_meta.get("optionalDependencies")
        allow_names = [package_name]
        if isinstance(opt_deps, dict) and opt_deps:
            dep_keys = sorted(k for k in opt_deps.keys() if isinstance(k, str))
            if len(dep_keys) <= 12:
                allow_names.extend(dep_keys)
        cmd.extend([
            "--include=optional",
            "--ignore-scripts=false",
            f"--allow-scripts={','.join(allow_names)}",
        ])
    return cmd, "npm-prefix"


def check_npm_bin_symlinks(manifest_path: str | None, prefix: str | None) -> dict[str, Any]:
    """Verify every `package.json` `bin` symlink under `<prefix>/bin` resolves into package dir."""
    if not manifest_path or not prefix:
        return {"status": "not-checked", "checked": [], "broken": []}
    mp = Path(manifest_path)
    pkg_dir = mp.parent
    manifest = inventory.read_json_file(mp)
    if not manifest:
        return {"status": "not-checked", "checked": [], "broken": []}
    bin_field = manifest.get("bin")
    entries: dict[str, str] = {}
    if isinstance(bin_field, str):
        name = Path(str(manifest.get("name", pkg_dir.name))).name
        entries[name] = bin_field
    elif isinstance(bin_field, dict):
        for k, v in bin_field.items():
            if isinstance(k, str) and isinstance(v, str):
                entries[k] = v
    if not entries:
        return {"status": "ok", "checked": [], "broken": []}

    pkg_real = Path(os.path.realpath(str(pkg_dir)))
    checked: list[str] = []
    broken: list[str] = []
    bin_dir = (Path(prefix) / "node_modules" / ".bin") if is_pnpm_profile(prefix) else (Path(prefix) / "bin")
    for name in sorted(entries.keys()):
        checked.append(name)
        link = bin_dir / name
        if not os.path.lexists(link):
            broken.append(f"{name}: missing")
            continue
        try:
            target_real = Path(os.path.realpath(str(link)))
            target_real.relative_to(pkg_real)
            if not target_real.is_file():
                broken.append(f"{name}: target missing")
        except ValueError:
            broken.append(f"{name}: escapes package dir")
    return {
        "status": "ok" if not broken else "fail",
        "checked": checked,
        "broken": broken,
    }


def check_better_sqlite3_memory(manifest_path: str | None, search_path: str) -> dict[str, Any]:
    """Pure read-only `:memory:` SELECT 1 check. NEVER executes verify-native-install.mjs."""
    if not manifest_path:
        return {"status": "not-applicable", "detail": ""}
    mp = Path(manifest_path)
    manifest = inventory.read_json_file(mp)
    if not manifest:
        return {"status": "not-applicable", "detail": ""}
    all_deps: dict[str, Any] = {}
    for key in ("optionalDependencies", "dependencies"):
        sub = manifest.get(key)
        if isinstance(sub, dict):
            all_deps.update(sub)
    if "better-sqlite3" not in all_deps:
        return {"status": "not-applicable", "detail": ""}
    sqlite_dir = mp.parent / "node_modules" / "better-sqlite3"
    if not sqlite_dir.is_dir():
        return {"status": "not-installed", "detail": "better-sqlite3 not present in node_modules"}
    node_bin = shutil.which("node", path=search_path)
    if not node_bin:
        return {"status": "not-checked", "detail": "node not found"}
    script = (
        "import('better-sqlite3').then(({default: D}) => {"
        " const db = new D(':memory:');"
        " const row = db.prepare('SELECT 1 AS ok').get();"
        " db.close();"
        " if (!row || row.ok !== 1) process.exit(2);"
        " console.log('ok');"
        "}).catch(e => { console.error(e.message); process.exit(1); });"
    )
    rc, out, err, timed_out = run_readonly_cmd(
        [node_bin, "--input-type=module", "-e", script],
        timeout=5.0,
        cwd=str(mp.parent),
    )
    if rc == 0 and "ok" in out:
        return {"status": "ok", "detail": "better-sqlite3 :memory: SELECT 1 ok"}
    return {
        "status": "fail",
        "detail": _tail_text(err or out or ("timeout" if timed_out else f"exit {rc}"), max_chars=240, max_lines=3),
    }


# ---------------------------------------------------------------------------
# Dynamic dsh / dsh-tui coupling check (zero hardcoded plugin/user names)
# ---------------------------------------------------------------------------

def _parse_pnpm_workspace_yaml(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"exists": False, "minimumReleaseAgeExclude": [], "allowBuilds": {}}
    if not path.is_file():
        return result
    result["exists"] = True
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result

    section: str | None = None
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0 and ":" in stripped:
            key = stripped.split(":", 1)[0].strip()
            section = key if key in ("minimumReleaseAgeExclude", "allowBuilds") else None
            continue
        if section == "minimumReleaseAgeExclude" and stripped.startswith("-"):
            val = stripped[1:].strip().strip("\"'")
            if val:
                result["minimumReleaseAgeExclude"].append(val)
        elif section == "allowBuilds" and ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip().strip("\"'")
            v = v.strip().lower()
            result["allowBuilds"][k] = True if v == "true" else (False if v == "false" else v)
    return result


def _parse_dsh_validated_versions(pkg_dir: Path) -> tuple[str | None, list[str]]:
    candidates: list[Path] = []
    contract_dts = pkg_dir / "lib" / "types" / "dsh-adapter" / "contract.d.ts"
    if contract_dts.is_file():
        candidates.append(contract_dts)
    chunks_dir = pkg_dir / "lib" / "bundle" / "chunks"
    if chunks_dir.is_dir():
        for f in sorted(chunks_dir.glob("chunk-*.js")):
            try:
                if f.stat().st_size <= 512 * 1024:
                    candidates.append(f)
            except OSError:
                continue

    single: str | None = None
    multi: list[str] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if single is None:
            m1 = VALIDATED_VER_RE.search(text)
            if m1:
                single = m1.group(1)
        if not multi:
            m2 = VALIDATED_VERS_RE.search(text)
            if m2:
                multi = QUOTED_STR_RE.findall(m2.group(1))
        if single and multi:
            break
    return single, multi


def _find_enclosing_package_json(resolved_path: str) -> tuple[Path | None, dict[str, Any] | None]:
    p = Path(resolved_path)
    for parent in (p if p.is_dir() else p.parent, *p.parents):
        mp = parent / "package.json"
        if mp.is_file():
            data = inventory.read_json_file(mp)
            if data and isinstance(data.get("name"), str):
                return mp, data
    return None, None


def probe_node_versions(search_path: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    node_bin = shutil.which("node", path=search_path)
    if node_bin:
        rc, out, _, _ = run_readonly_cmd([node_bin, "--version"], timeout=4.0)
        if rc == 0:
            v = extract_version(out) or out.strip()
            versions["node"] = v
    for prefix in ("/opt/homebrew/opt", "/usr/local/opt"):
        cand = Path(prefix) / "node@24" / "bin" / "node"
        if cand.is_file() and os.access(cand, os.X_OK):
            rc, out, _, _ = run_readonly_cmd([str(cand), "--version"], timeout=4.0)
            if rc == 0:
                versions["node@24"] = extract_version(out) or out.strip()
                break
    return versions


def probe_dsh_coupling(
    *,
    dsh_tui_prefix: str | None,
    dsh_tui_manifest_path: str | None,
    dsh_tui_candidate_engines: dict[str, Any] | None,
    dsh_tui_candidate_ver: str | None,
    dsh_tui_has_update: bool = False,
    home_dir: Path,
    search_path: str,
    node_versions: dict[str, str],
    registry_override: str | None,
    timeout: float,
    offline: bool,
) -> dict[str, Any]:
    details: dict[str, Any] = {}
    conflicts: list[str] = []
    upstream_conflicts: list[str] = []
    advisories: list[str] = []

    active_dsh_bin = shutil.which("dsh", path=search_path)
    if not active_dsh_bin:
        fallback_bin = home_dir / ".local" / "bin" / "dsh"
        if inventory.is_executable_file(fallback_bin):
            active_dsh_bin = str(fallback_bin)

    active_dsh_ver: str | None = None
    active_dsh_pkg: str | None = None
    if active_dsh_bin:
        _, real_dsh = inventory.follow_symlinks(active_dsh_bin)
        details["active_dsh_path"] = real_dsh
        _, dsh_manifest = _find_enclosing_package_json(real_dsh)
        if dsh_manifest:
            active_dsh_pkg = dsh_manifest.get("name")
            active_dsh_ver = dsh_manifest.get("version")
        if not active_dsh_ver:
            rc, out, _, _ = run_readonly_cmd([active_dsh_bin, "--version"], timeout=4.0)
            if rc == 0:
                active_dsh_ver = extract_version(out)
        details["active_dsh_version"] = active_dsh_ver
        details["active_dsh_package"] = active_dsh_pkg

    # Discover sibling profiles dynamically under ~/.dsh/profiles/*
    profiles_root = home_dir / ".dsh" / "profiles"
    sibling_profiles: list[str] = []
    stale_copies: list[dict[str, str]] = []
    if profiles_root.is_dir():
        for entry in sorted(profiles_root.iterdir()):
            if not entry.is_dir() or entry.name == "node_modules":
                continue
            if (entry / "package.json").is_file():
                sibling_profiles.append(entry.name)
        if active_dsh_pkg:
            stale_pkg_json = profiles_root / "node_modules" / Path(*active_dsh_pkg.split("/")) / "package.json"
            stale_data = inventory.read_json_file(stale_pkg_json) if stale_pkg_json.is_file() else None
            if stale_data and stale_data.get("version"):
                stale_ver = str(stale_data["version"])
                if active_dsh_ver and stale_ver != active_dsh_ver:
                    stale_copies.append({
                        "path": str(stale_pkg_json.parent),
                        "version": stale_ver,
                        "active_version": active_dsh_ver,
                    })
                    msg = f"stale dsh copy ({stale_ver}) drifts from active dsh ({active_dsh_ver})"
                    if dsh_tui_has_update:
                        conflicts.append(msg)
                    else:
                        upstream_conflicts.append(msg)
    details["sibling_profiles"] = sibling_profiles
    if stale_copies:
        details["stale_dsh_copies"] = stale_copies

    # pnpm-workspace.yaml constraints
    if dsh_tui_prefix:
        ws = _parse_pnpm_workspace_yaml(Path(dsh_tui_prefix) / "pnpm-workspace.yaml")
        if ws["exists"]:
            details["pnpm_workspace"] = {
                "minimumReleaseAgeExclude": ws["minimumReleaseAgeExclude"],
                "allowBuilds": ws["allowBuilds"],
            }
            if dsh_tui_candidate_ver and ws["minimumReleaseAgeExclude"]:
                joined = " ".join(ws["minimumReleaseAgeExclude"])
                if dsh_tui_candidate_ver not in joined:
                    advisories.append("pnpm-release-age-rule")
                    details["pnpm_candidate_in_exclude"] = False

    # UPSTREAM_VALIDATED_VERSION(S)
    validated_single: str | None = None
    validated_list: list[str] = []
    if dsh_tui_manifest_path:
        pkg_dir = Path(dsh_tui_manifest_path).parent
        validated_single, validated_list = _parse_dsh_validated_versions(pkg_dir)
        manifest = inventory.read_json_file(Path(dsh_tui_manifest_path)) or {}
        if dsh_tui_candidate_engines is None:
            dsh_tui_candidate_engines = manifest.get("engines")
    if validated_single:
        details["upstream_validated_version"] = validated_single
    if validated_list:
        details["upstream_validated_versions"] = validated_list
        if active_dsh_ver and active_dsh_ver not in validated_list:
            conflicts.append(
                f"active dsh {active_dsh_ver} not in dsh-tui validated set (latest validated {validated_single})"
            )

    # Check local node vs dsh-tui engines.node
    active_node = node_versions.get("node")
    if isinstance(dsh_tui_candidate_engines, dict) and dsh_tui_candidate_engines.get("node"):
        req = str(dsh_tui_candidate_engines["node"])
        details["dsh_tui_engines_node"] = req
        if active_node and matches_semver_range(active_node, req) is False:
            conflicts.append(f"node {active_node} fails dsh-tui engines.node ({req})")

    # Read upstream dsh latest engines.node & compatibility (read-only)
    if not offline and active_dsh_pkg:
        reg = resolve_npm_registry(
            active_dsh_pkg,
            home_dir=home_dir,
            prefix=None,
            default_registry=registry_override,
        )
        pack = fetch_npm_package(active_dsh_pkg, registry=reg, timeout=timeout)
        if pack["ok"]:
            tags = pack["data"].get("dist-tags") if isinstance(pack["data"].get("dist-tags"), dict) else {}
            dsh_latest = tags.get("latest")
            if isinstance(dsh_latest, str):
                details["upstream_dsh_latest"] = dsh_latest
                ver_entry = (pack["data"].get("versions") or {}).get(dsh_latest) or {}
                dsh_engines = ver_entry.get("engines") if isinstance(ver_entry.get("engines"), dict) else None
                if dsh_engines is None or not dsh_engines.get("node"):
                    meta = fetch_npm_version_meta(active_dsh_pkg, dsh_latest, registry=reg, timeout=timeout)
                    if meta and isinstance(meta.get("engines"), dict):
                        dsh_engines = meta["engines"]
                if dsh_engines and dsh_engines.get("node"):
                    req = str(dsh_engines["node"])
                    details["upstream_dsh_engines_node"] = req
                    if active_node and matches_semver_range(active_node, req) is False:
                        msg = f"node {active_node} fails {active_dsh_pkg}@{dsh_latest} engines.node ({req})"
                        if dsh_tui_has_update:
                            conflicts.append(msg)
                        else:
                            upstream_conflicts.append(msg)
                if validated_list and dsh_latest not in validated_list:
                    details["upstream_dsh_validated_by_installed_tui"] = False
                    msg = (
                        f"upstream {active_dsh_pkg}@{dsh_latest} not yet validated by installed dsh-tui (max {validated_single})"
                    )
                    if dsh_tui_has_update:
                        conflicts.append(msg)
                    else:
                        upstream_conflicts.append(msg)

    if upstream_conflicts:
        details["upstream_conflicts"] = upstream_conflicts
        advisories.append("coupling-upstream-conflict")
    if conflicts:
        details["conflicts"] = conflicts
        status = "conflict"
    else:
        status = "ok"
    return {"status": status, "details": details, "advisories": _dedupe(advisories)}


# ---------------------------------------------------------------------------
# Pi user extensions probe (always parses `pi list --no-approve`)
# ---------------------------------------------------------------------------

def _split_npm_spec(spec: str) -> str:
    """Strip `npm:` prefix and optional trailing `@version` tag."""
    raw = spec[4:] if spec.startswith("npm:") else spec
    if raw.startswith("@"):
        slash = raw.find("/")
        if slash == -1:
            return raw
        at = raw.find("@", slash + 1)
        return raw[:at] if at != -1 else raw
    at = raw.find("@")
    return raw[:at] if at != -1 else raw


def parse_pi_list(output: str) -> list[dict[str, Any]]:
    """Parse `pi list --no-approve` User packages section."""
    rows: list[dict[str, Any]] = []
    in_user = False
    pending_spec: str | None = None
    for raw in output.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.endswith(":") and not raw.startswith(" "):
            in_user = stripped.lower().startswith("user packages")
            pending_spec = None
            continue
        if not in_user:
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if pending_spec is None or indent <= 2:
            pending_spec = stripped
        else:
            spec = pending_spec
            pending_spec = None
            if spec.startswith("npm:"):
                kind = "npm"
                pkg_name = _split_npm_spec(spec)
            elif spec.startswith("git:") or spec.startswith("git+"):
                kind = "git"
                pkg_name = spec
            else:
                kind = "local"
                pkg_name = spec
            rows.append({
                "spec": spec,
                "kind": kind,
                "package": pkg_name,
                "path": stripped,
            })
    return rows


def probe_pi_extensions(
    pi_bin: str,
    *,
    home_dir: Path,
    search_path: str,
    npm_registry_override: str | None,
    timeout: float,
    offline: bool,
) -> dict[str, Any]:
    rc, out, err, timed_out = run_readonly_cmd([pi_bin, "list", "--no-approve"], timeout=min(timeout, 10.0))
    if rc != 0:
        return {
            "status": "probe-error",
            "error": _tail_text(err or out or ("timeout" if timed_out else f"exit {rc}"), max_chars=240, max_lines=4),
            "offline_skipped": False,
            "packages": [],
            "git_count": 0,
            "all_npm_up_to_date": False,
            "gates": ["probe-error"],
            "advisories": [],
            "final_hosts": [],
        }

    parsed = parse_pi_list(out)
    gates: list[str] = []
    advisories: list[str] = []
    final_hosts: list[str] = []
    packages: list[dict[str, Any]] = []
    npm_indices: list[int] = []

    git_bin = shutil.which("git", path=search_path)
    git_count = 0

    for entry in parsed:
        kind = entry["kind"]
        pkg_path = Path(entry["path"])
        installed_ver: str | None = None
        pkg_json = pkg_path / "package.json"
        if pkg_json.is_file():
            pdata = inventory.read_json_file(pkg_json)
            if pdata and isinstance(pdata.get("version"), str):
                installed_ver = pdata["version"]

        row: dict[str, Any] = {
            "spec": entry["spec"],
            "kind": kind,
            "package": entry["package"],
            "path": entry["path"],
            "installed": installed_ver,
            "candidate": None,
            "probe_status": "not-checked",
            "git_dirty": False,
            "git_ahead": 0,
        }

        if kind == "npm":
            npm_indices.append(len(packages))
        elif kind == "git":
            git_count += 1
            if git_bin and pkg_path.is_dir():
                repo_root = inventory.find_git_root(pkg_path, home_dir)
                if repo_root:
                    rc_s, out_s, _, _ = run_readonly_cmd(
                        [git_bin, "-C", str(repo_root), "status", "--porcelain"],
                        timeout=4.0,
                    )
                    if rc_s == 0 and out_s.strip():
                        row["git_dirty"] = True
                        gates.append("ext-git-dirty")
                    rc_a, out_a, _, _ = run_readonly_cmd(
                        [git_bin, "-C", str(repo_root), "rev-list", "--count", "@{u}..HEAD"],
                        timeout=4.0,
                    )
                    if rc_a == 0 and out_a.strip().isdigit():
                        ahead = int(out_a.strip())
                        row["git_ahead"] = ahead
                        if ahead > 0:
                            gates.append("ext-git-ahead")
                    else:
                        row["git_ahead"] = None
                        row["git_upstream_missing"] = True
                        advisories.append("ext-git-no-upstream")
            row["probe_status"] = "not-checked"
        else:
            # Local path package: dirty git repo is advisory ONLY (never a hard gate!)
            if git_bin and pkg_path.exists():
                repo_root = inventory.find_git_root(pkg_path, home_dir)
                if repo_root:
                    rc_s, out_s, _, _ = run_readonly_cmd(
                        [git_bin, "-C", str(repo_root), "status", "--porcelain"],
                        timeout=4.0,
                    )
                    if rc_s == 0 and out_s.strip():
                        row["git_dirty"] = True
                        advisories.append("ext-local-dirty")
            row["probe_status"] = "local"
        packages.append(row)

    # Probe all npm: extensions concurrently against effective registry
    all_npm_ok = True
    any_npm_update = False
    if npm_indices:
        if offline:
            all_npm_ok = False
            gates.append("offline-skipped")
            for idx in npm_indices:
                packages[idx]["probe_status"] = "offline-skipped"
        else:
            def _check_one(idx: int) -> tuple[int, dict[str, Any]]:
                pkg_name = packages[idx]["package"]
                reg = resolve_npm_registry(
                    pkg_name,
                    home_dir=home_dir,
                    prefix=None,
                    default_registry=npm_registry_override,
                )
                return idx, fetch_npm_package(pkg_name, registry=reg, timeout=timeout)

            with ThreadPoolExecutor(max_workers=min(8, len(npm_indices))) as pool:
                futs = [pool.submit(_check_one, i) for i in npm_indices]
                for fut in as_completed(futs):
                    idx, pack = fut.result()
                    if pack.get("final_host"):
                        final_hosts.append(pack["final_host"])
                    if not pack["ok"]:
                        all_npm_ok = False
                        packages[idx]["probe_status"] = pack.get("error_kind") or "probe-error"
                        packages[idx]["error"] = pack.get("error")
                        gates.append("probe-error")
                        continue
                    tags = pack["data"].get("dist-tags") if isinstance(pack["data"].get("dist-tags"), dict) else {}
                    latest = tags.get("latest")
                    if isinstance(latest, str):
                        packages[idx]["candidate"] = latest
                        packages[idx]["probe_status"] = "ok"
                        inst = packages[idx]["installed"]
                        cmp = compare_semver(inst, latest)
                        if (cmp is not None and cmp < 0) or (inst is not None and cmp is None and inst != latest):
                            any_npm_update = True
                    else:
                        all_npm_ok = False
                        packages[idx]["probe_status"] = "probe-error"
                        gates.append("probe-error")

    return {
        "status": "ok" if not any(g in ("probe-error", "offline-skipped") for g in gates) else "partial",
        "offline_skipped": offline and bool(npm_indices),
        "packages": packages,
        "git_count": git_count,
        "npm_count": len(npm_indices),
        "has_npm_updates": any_npm_update,
        "all_npm_up_to_date": bool(all_npm_ok and not any_npm_update),
        "gates": _dedupe(gates),
        "advisories": _dedupe(advisories),
        "final_hosts": _dedupe(final_hosts),
    }


# ---------------------------------------------------------------------------
# Companions: aipane-doctor, aipane-patch-claude-stop, grok inspect, sessions
# ---------------------------------------------------------------------------

def normalize_doctor_finding(severity: str, message: str) -> dict[str, Any]:
    """Normalize a doctor WARN/FAIL line to `(severity, check_kind, stable_subject)`."""
    msg = message.strip()
    low = msg.lower()
    if "suspected orphan" in low:
        kind, subject = "agy-orphan-db", "suspected-orphans"
    elif "lock telemetry" in low:
        kind, subject = "agy-lock-telemetry", "lock-events"
    elif "shadowed conversation" in low:
        m = re.search(r"\(([^)]+)\)", msg)
        kind, subject = "agy-shadowed-db", (m.group(1) if m else "shadowed")
    elif "session storage drift" in low:
        m = re.search(r"\(([^)]+)\)", msg)
        kind, subject = "session-storage-drift", (m.group(1) if m else "drift")
    elif "legacy activity command" in low:
        subject = msg.split(":", 2)[1].strip() if ":" in msg else msg
        kind = "legacy-activity-command"
    else:
        subject = msg
        kind = "check"
    # Scrub dynamic counts, timestamps, UUID samples, and byte sizes
    stable_subject = DOCTOR_UUID_LIST_RE.sub("", subject)
    stable_subject = DOCTOR_KV_NUM_RE.sub(lambda m: f"{m.group(1)}=*", stable_subject)
    stable_subject = DOCTOR_NUM_COUNT_RE.sub("*", stable_subject)
    stable_subject = DOCTOR_LAST_DAYS_RE.sub("last *d", stable_subject)
    stable_subject = DOCTOR_BYTES_RE.sub("(*B)", stable_subject)
    stable_subject = DOCTOR_TS_RE.sub("*", stable_subject)
    stable_subject = re.sub(r"\s+", " ", stable_subject).strip()
    return {
        "severity": severity,
        "check_kind": kind,
        "stable_subject": stable_subject,
        "key": f"{severity}|{kind}|{stable_subject}",
        "message": msg,
    }


def run_aipane_doctor(doctor_bin: str | None, *, timeout: float = 15.0) -> dict[str, Any]:
    if not doctor_bin:
        return {
            "status": "not-found",
            "errors": 0,
            "warnings": 0,
            "findings": [],
            "diff": {"new_fails": [], "new_warns": [], "resolved": []},
        }
    rc, out, err, timed_out = run_readonly_cmd([doctor_bin], timeout=timeout)
    if timed_out:
        return {
            "status": "error",
            "errors": 0,
            "warnings": 0,
            "detail": f"aipane-doctor timed out after {timeout}s",
            "findings": [],
            "diff": {"new_fails": [], "new_warns": [], "resolved": []},
        }
    findings: list[dict[str, Any]] = []
    errors = 0
    warnings = 0
    for line in (out or "").splitlines():
        m = DOCTOR_LINE_RE.match(line.strip())
        if not m:
            continue
        sev, msg = m.group(1), m.group(2)
        if sev == "FAIL":
            errors += 1
            findings.append(normalize_doctor_finding("FAIL", msg))
        elif sev == "WARN":
            warnings += 1
            findings.append(normalize_doctor_finding("WARN", msg))
    if rc != 0 and errors == 0:
        return {
            "status": "error",
            "errors": errors,
            "warnings": warnings,
            "detail": _tail_text(err or out, max_chars=240, max_lines=3),
            "findings": findings,
            "diff": {"new_fails": [], "new_warns": [], "resolved": []},
        }
    status = "fail" if errors > 0 else ("warn" if warnings > 0 else "ok")
    return {
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
        "diff": {"new_fails": [], "new_warns": [], "resolved": []},
    }


def diff_doctor_reports(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[str]]:
    before_keys = {f["key"] for f in before.get("findings", []) if isinstance(f, dict) and f.get("key")}
    after_items = [f for f in after.get("findings", []) if isinstance(f, dict) and f.get("key")]
    after_keys = {f["key"] for f in after_items}
    new_fails = [f["message"] for f in after_items if f["severity"] == "FAIL" and f["key"] not in before_keys]
    new_warns = [f["message"] for f in after_items if f["severity"] == "WARN" and f["key"] not in before_keys]
    resolved = sorted(before_keys - after_keys)
    return {
        "new_fails": new_fails,
        "new_warns": new_warns,
        "resolved": resolved,
    }


def run_claude_stop_patch_check(
    patch_bin: str | None,
    *,
    claude_installed: bool,
    timeout: float = 10.0,
) -> dict[str, Any]:
    if not claude_installed:
        return {"status": "not-applicable", "detail": "claude not installed"}
    if not patch_bin:
        return {"status": "not-checked", "detail": "aipane-patch-claude-stop not found"}
    rc, out, err, timed_out = run_readonly_cmd([patch_bin, "--check"], timeout=timeout)
    combined = (out + "\n" + err).strip()
    low = combined.lower()
    if timed_out:
        return {"status": "not-checked", "detail": f"timeout after {timeout}s"}
    if rc == 0:
        if "outdated" in low or "not patched" in low or "unpatched" in low:
            return {"status": "outdated", "detail": _tail_text(combined, max_chars=240, max_lines=3)}
        return {"status": "ok", "detail": _tail_text(combined, max_chars=240, max_lines=3) or "ok"}
    if any(tok in low for tok in ("install tweakcc", "dependencies first", "cannot find", "enoent", "tsx", "no such file")):
        return {"status": "not-checked", "detail": _tail_text(combined, max_chars=240, max_lines=3)}
    if any(tok in low for tok in ("outdated", "needs patch", "not patched", "unpatched", "mismatch")):
        return {"status": "outdated", "detail": _tail_text(combined, max_chars=240, max_lines=3)}
    return {"status": "not-checked", "detail": _tail_text(combined, max_chars=240, max_lines=3) or f"exit {rc}"}


def capture_grok_inspect(grok_bin: str | None, *, timeout: float = 10.0) -> dict[str, Any]:
    if not grok_bin:
        return {"ok": False, "errors": [], "warnings": []}
    rc, out, err, _ = run_readonly_cmd([grok_bin, "inspect"], timeout=timeout)
    if rc != 0:
        return {"ok": False, "errors": [], "warnings": [], "detail": _tail_text(err or out, max_chars=240, max_lines=3)}
    errors: list[str] = []
    warnings: list[str] = []
    section: str | None = None
    for raw in out.splitlines():
        s = raw.strip()
        if not s:
            section = None
            continue
        if s == "Hook Load Errors":
            section = "errors"
            continue
        if s == "Config Warnings":
            section = "warnings"
            continue
        if not s.startswith("└") and not s.startswith("├"):
            section = None
            continue
        item = s.lstrip("└├ ").strip()
        if re.match(r"^\d+\s+(error|warning)\(s\)$", item):
            continue
        if section == "errors":
            errors.append(item)
        elif section == "warnings":
            warnings.append(item)
    return {"ok": True, "errors": errors, "warnings": warnings}


def diff_grok_inspect(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[str]]:
    b_err = set(before.get("errors", []))
    b_warn = set(before.get("warnings", []))
    return {
        "new_errors": [e for e in after.get("errors", []) if e not in b_err],
        "new_warnings": [w for w in after.get("warnings", []) if w not in b_warn],
    }


def _own_pid_chain(rows: list[tuple[int, int, str]]) -> set[int]:
    parent_map = {pid: ppid for pid, ppid, _ in rows}
    chain: set[int] = {os.getpid()}
    cur = os.getppid()
    while cur > 1 and cur not in chain:
        chain.add(cur)
        if cur not in parent_map:
            break
        cur = parent_map[cur]
    return chain


def find_open_sessions(
    inv_tools: list[dict[str, Any]],
    process_table: list[tuple[int, int, str]],
) -> list[dict[str, Any]]:
    if not process_table:
        return []
    own_pids = _own_pid_chain(process_table)
    ignore = {"node", "python", "python3", "sh", "su", "zsh", "bash", "env"}
    matchers: list[tuple[str, set[str], set[str], set[str]]] = []
    for item in inv_tools:
        dt = item.get("default_target")
        target = dt if dt else item
        fulls: set[str] = set()
        reals: set[str] = set()
        bases: set[str] = set()
        for raw in (target.get("entry_path"), target.get("resolved_path"), target.get("argv0")):
            if not raw:
                continue
            if "/" in raw:
                fulls.add(raw)
                try:
                    reals.add(os.path.realpath(raw))
                except OSError:
                    pass
            b = Path(raw).name
            if b and len(b) >= 2 and b not in ignore:
                bases.add(b)
        matchers.append((item["key"], fulls, reals, bases))

    def _token_matches(tok: str, fulls: set[str], reals: set[str], bases: set[str]) -> bool:
        if "/" in tok:
            if tok in fulls:
                return True
            try:
                if os.path.realpath(tok) in reals:
                    return True
            except OSError:
                return False
            return False
        return tok in bases

    sessions: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for pid, _, args in process_table:
        if pid in own_pids:
            continue
        tokens = args.split()
        if not tokens:
            continue
        exe_tok = tokens[0]
        probe_toks = [exe_tok]
        if Path(exe_tok).name in ignore and len(tokens) >= 2:
            probe_toks.append(tokens[1])
        for key, fulls, reals, bases in matchers:
            matched = any(_token_matches(pt, fulls, reals, bases) for pt in probe_toks)
            if matched and (key, pid) not in seen:
                seen.add((key, pid))
                exe_label = exe_tok
                if key == "g" and any(k in args.lower() for k in ("daemon", "leader")):
                    exe_label = f"{exe_tok} (leader/daemon)"
                sessions.append({"key": key, "pid": pid, "exe": exe_label, "stale": False})
    return sessions


def collect_disk_free_bytes(inv_tools: list[dict[str, Any]], home_dir: Path) -> dict[str, int]:
    """Check free disk bytes per unique target filesystem."""
    candidates: list[Path] = [home_dir]
    for item in inv_tools:
        dt = item.get("default_target")
        target = dt if dt else item
        for raw in (target.get("origin", {}).get("prefix"), target.get("resolved_path")):
            if raw:
                candidates.append(Path(raw))

    by_dev: dict[int, tuple[str, int]] = {}
    for cand in candidates:
        probe = cand
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            st = os.stat(probe)
            if st.st_dev in by_dev:
                continue
            usage = shutil.disk_usage(probe)
            by_dev[st.st_dev] = (str(probe), int(usage.free))
        except OSError:
            continue
    return {path: free for path, free in by_dev.values()}


# ---------------------------------------------------------------------------
# Adapter selection & individual tool probe builders
# ---------------------------------------------------------------------------

def effective_target(inv_item: dict[str, Any]) -> dict[str, Any]:
    return inv_item["default_target"] if inv_item.get("default_target") else inv_item


def _base_tool_record(inv_item: dict[str, Any]) -> dict[str, Any]:
    eff = effective_target(inv_item)
    origin = eff.get("origin") or {}
    return {
        "key": inv_item["key"],
        "label": inv_item["label"],
        "action": "unknown",
        "status": "仅检查",
        "adapter": "unknown-adapter",
        "origin": {
            "kind": origin.get("kind") or "unknown",
            "prefix": origin.get("prefix"),
            "package": origin.get("package"),
            "via_wrapper": bool(inv_item.get("via_wrapper")),
            "resolution": eff.get("resolution") or inv_item.get("resolution"),
        },
        "track": {
            "current": None,
            "requested": None,
            "available_prerelease": None,
        },
        "versions": {
            "before": None,
            "candidate": None,
            "final": None,
            "resolved_check": None,
            "launch_check": None,
            "consistent": None,
        },
        "network": {
            "probe_status": "not-checked",
            "source_url": None,
            "final_hosts": [],
            "estimated_bytes": None,
            "size_basis": "unknown",
            "via_proxy_env": False,
        },
        "coupling": {"status": "ok", "details": {}},
        "shadows": list(inv_item.get("shadows", [])) + (
            list(inv_item["default_target"].get("shadows", [])) if inv_item.get("default_target") else []
        ),
        "local_delta": inv_item.get("local_delta", "none"),
        "wrapper_delta": inv_item.get("wrapper_delta", "none"),
        "is_self_ancestor": bool(inv_item.get("is_self_ancestor")),
        "lock_domain": None,
        "gates": [],
        "advisories": [],
        "reasons": [],
        "planned_command": None,
        "release_url": None,
        "extensions": None,
        "verify": {
            "native_check": {"status": "not-checked", "detail": ""},
            "smoke": {"status": "skipped", "detail": ""},
            "evidence": [],
        },
        "backup_paths": [],
        "rollback_hint": None,
        "elapsed_ms": 0,
        "_internal": {
            "entry_path": eff.get("entry_path"),
            "resolved_path": eff.get("resolved_path"),
            "wrapper_entry_path": inv_item.get("entry_path") if inv_item.get("default_target") else None,
            "launch_argv0": inv_item.get("argv0"),
            "package_manifest": origin.get("package_manifest"),
            "installer": None,
            "cwd": None,
            "env_extra": {},
        },
    }


def _probe_dual_version(
    inv_item: dict[str, Any],
    *,
    timeout: float,
) -> tuple[str | None, str | None, bool | None]:
    """Run `--version` on resolved binary/entry and (if wrapped) launch wrapper."""
    eff = effective_target(inv_item)
    resolved_bin = eff.get("entry_path") or eff.get("resolved_path")
    res_ver: str | None = None
    res_raw: str = ""
    if resolved_bin:
        rc, out, err, _ = run_readonly_cmd([resolved_bin, "--version"], timeout=min(timeout, 6.0))
        if rc == 0:
            res_raw = (out or err).strip()
            res_ver = extract_version(res_raw)

    launch_ver: str | None = None
    if inv_item.get("default_target") and inv_item.get("entry_path"):
        wbin = inv_item["entry_path"]
        rc, out, err, _ = run_readonly_cmd([wbin, "--version"], timeout=min(timeout, 6.0))
        if rc == 0:
            launch_ver = extract_version((out or err).strip())
    elif inv_item.get("entry_path") and inv_item["entry_path"] != resolved_bin:
        rc, out, err, _ = run_readonly_cmd([inv_item["entry_path"], "--version"], timeout=min(timeout, 6.0))
        if rc == 0:
            launch_ver = extract_version((out or err).strip())
    else:
        launch_ver = res_ver

    consistent: bool | None = None
    if res_ver and launch_ver:
        consistent = (res_ver == launch_ver)
    return res_ver, launch_ver, consistent


def _detect_adapter(inv_item: dict[str, Any]) -> str:
    eff = effective_target(inv_item)
    origin = eff.get("origin") or {}
    kind = origin.get("kind")
    if kind == "npm" and origin.get("package"):
        return "npm"
    if kind == "homebrew-cask" and origin.get("package"):
        return "homebrew-cask"
    if kind == "homebrew-formula" and origin.get("package"):
        return "homebrew-formula"
    resolved = (eff.get("resolved_path") or "").lower()
    entry_name = Path(eff.get("entry_path") or eff.get("argv0") or "").name.lower()
    if entry_name == "claude" or "/claude/versions/" in resolved:
        return "claude-native"
    if entry_name == "grok" or "/.grok/" in resolved:
        return "grok-native"
    if entry_name == "kimi" or "/.kimi-code/" in resolved:
        return "kimi-native"
    if entry_name == "agy":
        return "agy-native"
    return "unknown-adapter"


def _read_claude_channel(home_dir: Path) -> str | None:
    settings = inventory.read_json_file(home_dir / ".claude" / "settings.json")
    if not settings:
        return None
    for key in ("channel", "updateChannel", "autoUpdatesChannel"):
        val = settings.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return None


def _read_grok_config_channel(home_dir: Path) -> str | None:
    cfg = home_dir / ".grok" / "config.toml"
    if not cfg.is_file():
        return None
    try:
        for raw in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "channel":
                return v.strip().strip("\"'").lower()
    except OSError:
        return None
    return None


def _apply_common_gates_and_advisories(
    rec: dict[str, Any],
    *,
    proxy_vars: list[str],
    confirm_above_bytes: int | None,
) -> None:
    if rec["local_delta"] == "dirty-source":
        rec["gates"].append("dirty-source")
        rec["reasons"].append("uncommitted local edits in tool source tree")
    if rec["wrapper_delta"] == "dirty-source":
        rec["advisories"].append("wrapper-dirty")
        rec["reasons"].append("wrapper script has uncommitted local edits")

    for sh in rec["shadows"]:
        if sh.get("kind") == "homebrew-cask" and rec["origin"]["kind"] != "homebrew-cask":
            rec["advisories"].append("shadow-desktop-cask")
        elif sh.get("kind") == "path":
            rec["advisories"].append("shadow-path")

    net = rec["network"]
    if proxy_vars:
        net["via_proxy_env"] = True
        rec["advisories"].append("proxy-env-set")

    before = rec["versions"]["before"]
    cand = rec["versions"]["candidate"]
    cmp = compare_semver(before, cand)
    has_update = (cmp is not None and cmp < 0) or (
        before is not None and cand is not None and cmp is None and before != cand
    )

    if has_update and is_breaking_major(before, cand):
        rec["gates"].append("breaking-major")
        rec["reasons"].append(f"major version bump {before} -> {cand}")

    if has_update and confirm_above_bytes is not None:
        est = net.get("estimated_bytes")
        if isinstance(est, int) and est >= confirm_above_bytes:
            rec["gates"].append("size-threshold")
            rec["reasons"].append(f"estimated size {est} bytes >= threshold {confirm_above_bytes}")

    if has_update and net.get("size_basis") == "unknown":
        rec["advisories"].append("size-unknown")

    if rec["coupling"]["status"] == "conflict":
        rec["gates"].append("coupling-conflict")
        for c in rec["coupling"]["details"].get("conflicts", []):
            rec["reasons"].append(c)

    if rec["versions"]["consistent"] is False:
        rec["advisories"].append("version-mismatch")
        rec["reasons"].append(
            f"resolved ({rec['versions']['resolved_check']}) != launch ({rec['versions']['launch_check']})"
        )

    rec["gates"] = _dedupe(rec["gates"])
    rec["advisories"] = _dedupe(rec["advisories"])
    rec["reasons"] = _dedupe(rec["reasons"])


def _finalize_action_and_status(rec: dict[str, Any]) -> None:
    if rec["origin"]["resolution"] == "missing":
        rec["action"] = "uninstalled"
        rec["status"] = "未安装"
        rec["gates"] = []
        return

    before = rec["versions"]["before"]
    cand = rec["versions"]["candidate"]
    cmp = compare_semver(before, cand)
    has_cli_update = (cmp is not None and cmp < 0) or (
        before is not None and cand is not None and cmp is None and before != cand
    )
    ext = rec.get("extensions")
    has_ext_work = bool(
        isinstance(ext, dict) and (ext.get("has_npm_updates") or ext.get("git_count", 0) > 0)
    )
    has_update = has_cli_update or has_ext_work

    if rec["is_self_ancestor"] and has_update:
        rec["gates"] = _dedupe(rec["gates"] + ["self-ancestor"])
        rec["action"] = "self-upgrade-last"
        rec["status"] = "已拦截"
        rec["reasons"] = _dedupe(rec["reasons"] + ["tool is ancestor of current process; upgrade last/manually"])
        return

    if rec["adapter"] == "unknown-adapter":
        gate = "unknown-origin" if rec["origin"]["kind"] == "unknown" else "unknown-adapter"
        rec["gates"] = _dedupe(rec["gates"] + [gate])
        rec["action"] = "blocked"
        rec["status"] = "已拦截"
        return

    # Only gate on probe/offline/coupling/git errors when relevant
    if rec["gates"]:
        rec["action"] = "blocked"
        rec["status"] = "已拦截"
        return

    if has_cli_update:
        rec["action"] = "upgrade"
        rec["status"] = "仅检查"
    elif has_ext_work:
        rec["action"] = "upgrade-extensions"
        rec["status"] = "仅检查"
    else:
        rec["action"] = "up-to-date"
        rec["status"] = "已是最新"


def probe_single_tool(
    inv_item: dict[str, Any],
    *,
    home_dir: Path,
    search_path: str,
    node_versions: dict[str, str],
    proxy_vars: list[str],
    pre: bool,
    channel: str | None,
    offline: bool,
    timeout: float,
    confirm_above_bytes: int | None,
    endpoints: dict[str, str],
    npm_registry_override: str | None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    rec = _base_tool_record(inv_item)
    eff = effective_target(inv_item)
    origin = eff.get("origin") or {}

    if rec["origin"]["resolution"] == "missing":
        rec["action"] = "uninstalled"
        rec["status"] = "未安装"
        rec["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return rec

    rec["adapter"] = _detect_adapter(inv_item)
    res_ver, launch_ver, consistent = _probe_dual_version(inv_item, timeout=timeout)
    version_hint = origin.get("version_hint")
    before = res_ver or version_hint
    rec["versions"]["before"] = before
    rec["versions"]["resolved_check"] = res_ver
    rec["versions"]["launch_check"] = launch_ver
    rec["versions"]["consistent"] = consistent

    adapter = rec["adapter"]

    if adapter == "npm":
        pkg = origin["package"]
        prefix = origin.get("prefix") or ""
        cur_track = "prerelease" if is_prerelease(before) else "latest"
        req_track = channel or ("prerelease" if pre else cur_track)
        rec["track"]["current"] = cur_track
        rec["track"]["requested"] = req_track

        bin_check = check_npm_bin_symlinks(origin.get("package_manifest"), prefix)
        sqlite_check = check_better_sqlite3_memory(origin.get("package_manifest"), search_path)
        rec["verify"]["native_check"] = sqlite_check if sqlite_check["status"] != "not-applicable" else bin_check
        if bin_check["status"] == "fail":
            rec["verify"]["evidence"].append(f"broken bin symlinks: {', '.join(bin_check['broken'])}")
        elif bin_check["status"] == "ok" and bin_check.get("checked") and sqlite_check["status"] != "not-applicable":
            rec["verify"]["evidence"].append(f"bin symlinks ok: {', '.join(bin_check['checked'])}")

        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            reg = resolve_npm_registry(
                pkg,
                home_dir=home_dir,
                prefix=prefix or None,
                default_registry=npm_registry_override,
            )
            pack = fetch_npm_package(pkg, registry=reg, timeout=timeout)
            rec["network"]["source_url"] = pack.get("url")
            if pack.get("final_host"):
                rec["network"]["final_hosts"] = [pack["final_host"]]
            if not pack["ok"]:
                err_kind = pack.get("error_kind") or "probe-error"
                rec["network"]["probe_status"] = err_kind
                rec["gates"].append("probe-error")
                rec["reasons"].append(f"npm probe failed: {pack.get('error')}")
            else:
                pdata = pack["data"]
                tags = pdata.get("dist-tags") if isinstance(pdata.get("dist-tags"), dict) else {}
                latest = tags.get("latest") if isinstance(tags.get("latest"), str) else None
                pre_tags = {k: v for k, v in tags.items() if k != "latest" and isinstance(v, str)}
                best_pre: str | None = None
                for tag_ver in pre_tags.values():
                    if best_pre is None or (compare_semver(best_pre, tag_ver) or 0) < 0:
                        best_pre = tag_ver
                if best_pre and (not latest or (compare_semver(latest, best_pre) or 0) < 0):
                    rec["track"]["available_prerelease"] = best_pre

                candidate: str | None = None
                if channel:
                    if channel in tags and isinstance(tags[channel], str):
                        candidate = tags[channel]
                    else:
                        rec["network"]["probe_status"] = "probe-error"
                        rec["gates"].append("probe-error")
                        rec["reasons"].append(f"npm dist-tag {channel!r} not found")
                elif pre:
                    candidate = rec["track"]["available_prerelease"] or latest
                else:
                    if is_prerelease(before):
                        # Keep matching prerelease channel if present, else latest
                        candidate = tags.get("next") or tags.get("rc") or best_pre or latest
                        if candidate and latest and (compare_semver(candidate, latest) or 0) < 0:
                            candidate = latest
                    else:
                        candidate = latest

                if candidate:
                    rec["network"]["probe_status"] = "ok"
                    rec["versions"]["candidate"] = candidate
                    versions_map = pdata.get("versions") if isinstance(pdata.get("versions"), dict) else {}
                    ver_entry = versions_map.get(candidate) if isinstance(versions_map.get(candidate), dict) else {}

                    # Fetch full version JSON if install-v1+json stripped `scripts`!
                    ver_meta = dict(ver_entry)
                    scripts_field = ver_entry.get("scripts")
                    if ver_entry.get("hasInstallScript") and (
                        not isinstance(scripts_field, dict) or not scripts_field
                    ):
                        full_meta = fetch_npm_version_meta(pkg, candidate, registry=reg, timeout=timeout)
                        if full_meta:
                            ver_meta = full_meta

                    rec["release_url"] = extract_npm_release_url(pdata, ver_meta)
                    cmp = compare_semver(before, candidate)
                    needs_dl = (cmp is not None and cmp < 0) or (before is not None and cmp is None and before != candidate)
                    dist = ver_meta.get("dist") if isinstance(ver_meta.get("dist"), dict) else {}
                    tarball = dist.get("tarball") if isinstance(dist.get("tarball"), str) else None
                    if needs_dl and tarball:
                        sz, basis, hosts, _ = probe_remote_size(tarball, use_range_get=True, timeout=timeout)
                        if sz is not None:
                            rec["network"]["estimated_bytes"] = sz
                            rec["network"]["size_basis"] = basis
                        elif isinstance(dist.get("unpackedSize"), int):
                            rec["network"]["estimated_bytes"] = dist["unpackedSize"]
                            rec["network"]["size_basis"] = "unpacked-upper"
                        if hosts:
                            rec["network"]["final_hosts"] = _dedupe(rec["network"]["final_hosts"] + hosts)
                    elif isinstance(dist.get("unpackedSize"), int) and not needs_dl:
                        rec["network"]["estimated_bytes"] = 0
                        rec["network"]["size_basis"] = "exact"

                    if prefix:
                        cmd, installer = build_npm_upgrade_cmd(pkg, candidate, prefix, ver_meta)
                        rec["planned_command"] = cmd
                        rec["_internal"]["installer"] = installer
                        if installer == "pnpm-profile":
                            rec["_internal"]["cwd"] = prefix

                    if channel and channel != cur_track:
                        rec["gates"].append("cross-track")
                        rec["reasons"].append(f"track switch requested: {cur_track} -> {channel}")
                    elif pre and cur_track != "prerelease":
                        rec["gates"].append("cross-track")
                        rec["reasons"].append("prerelease track requested from stable install")

                    # Dynamic dsh-tui coupling check
                    if pkg == "@deepseek-harness-tui/dsh-tui" or Path(eff.get("argv0") or "").name == "dsh-tui":
                        coup = probe_dsh_coupling(
                            dsh_tui_prefix=prefix or None,
                            dsh_tui_manifest_path=origin.get("package_manifest"),
                            dsh_tui_candidate_engines=ver_meta.get("engines") if isinstance(ver_meta.get("engines"), dict) else None,
                            dsh_tui_candidate_ver=candidate,
                            dsh_tui_has_update=needs_dl,
                            home_dir=home_dir,
                            search_path=search_path,
                            node_versions=node_versions,
                            registry_override=npm_registry_override,
                            timeout=timeout,
                            offline=offline,
                        )
                        rec["coupling"] = {"status": coup["status"], "details": coup["details"]}
                        rec["advisories"].extend(coup["advisories"])
                        if coup["details"].get("upstream_conflicts"):
                            rec["reasons"].extend(coup["details"]["upstream_conflicts"])

        # Pi user extensions check
        if pkg == "@earendil-works/pi-coding-agent" or Path(eff.get("argv0") or "").name == "pi":
            pi_bin = eff.get("entry_path") or eff.get("resolved_path")
            if pi_bin:
                ext = probe_pi_extensions(
                    pi_bin,
                    home_dir=home_dir,
                    search_path=search_path,
                    npm_registry_override=npm_registry_override,
                    timeout=timeout,
                    offline=offline,
                )
                rec["extensions"] = ext
                rec["gates"].extend(ext.get("gates", []))
                rec["advisories"].extend(ext.get("advisories", []))
                if ext.get("final_hosts"):
                    rec["network"]["final_hosts"] = _dedupe(rec["network"]["final_hosts"] + ext["final_hosts"])
                if "ext-git-dirty" in ext.get("gates", []):
                    rec["reasons"].append("git: Pi extension has uncommitted edits")
                if "ext-git-ahead" in ext.get("gates", []):
                    rec["reasons"].append("git: Pi extension has unpushed local commits")

    elif adapter in ("homebrew-cask", "homebrew-formula"):
        token = origin["package"]
        is_cask = adapter == "homebrew-cask"
        rec["lock_domain"] = "homebrew"
        rec["track"]["current"] = "stable"
        rec["track"]["requested"] = channel or ("prerelease" if pre else "stable")
        if pre or (channel and channel != "stable"):
            rec["gates"].append("cross-track")
            rec["reasons"].append(f"Homebrew {'cask' if is_cask else 'formula'} does not track {rec['track']['requested']}")
        rec["planned_command"] = (
            ["brew", "upgrade", "--cask", token] if is_cask else ["brew", "upgrade", token]
        )
        rec["_internal"]["env_extra"] = {"HOMEBREW_NO_AUTO_UPDATE": "1"}

        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            api_tpl = endpoints["brew_api_cask"] if is_cask else endpoints["brew_api_formula"]
            api_url = api_tpl.format(token=quote(token, safe=""))
            rec["network"]["source_url"] = api_url
            resp = http_request(api_url, method="GET", headers={"Accept": "application/json"}, timeout=timeout)
            if resp.get("final_host"):
                rec["network"]["final_hosts"] = [resp["final_host"]]
            data: dict[str, Any] | None = None
            if resp["ok"]:
                try:
                    parsed_json = json.loads(resp["body"].decode("utf-8"))
                    if isinstance(parsed_json, dict):
                        data = parsed_json
                except Exception:
                    data = None
            if data is None:
                # Fallback to brew info with auto-update disabled
                brew_bin = shutil.which("brew", path=search_path)
                if brew_bin:
                    brew_env = {**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"}
                    sub = ["--cask", token] if is_cask else [token]
                    rc, out, err, timed_out = run_readonly_cmd(
                        [brew_bin, "info", *sub, "--json=v2"],
                        timeout=min(timeout, 10.0),
                        env=brew_env,
                    )
                    if rc == 0:
                        try:
                            j = json.loads(out)
                            items = j.get("casks" if is_cask else "formulae") or []
                            if items and isinstance(items[0], dict):
                                data = items[0]
                        except Exception:
                            data = None
            if data is None:
                err_kind = resp.get("error_kind") or "probe-error"
                rec["network"]["probe_status"] = err_kind
                rec["gates"].append("probe-error")
                rec["reasons"].append(f"Homebrew probe failed: {resp.get('error')}")
            else:
                rec["network"]["probe_status"] = "ok"
                raw_ver = data.get("version") if is_cask else (data.get("versions") or {}).get("stable")
                cand = raw_ver.split(",", 1)[0] if isinstance(raw_ver, str) else None
                rec["versions"]["candidate"] = cand
                homepage = data.get("homepage")
                if isinstance(homepage, str) and homepage.startswith(("https://", "http://")):
                    rec["release_url"] = homepage
                if is_cask and data.get("auto_updates"):
                    rec["advisories"].append("cask-auto-updates")
                dl_url = data.get("url") if is_cask else None
                cmp = compare_semver(before, cand)
                needs_dl = (cmp is not None and cmp < 0) or (before is not None and cmp is None and before != cand)
                if needs_dl and isinstance(dl_url, str) and dl_url.startswith(("http://", "https://")):
                    sz, basis, hosts, _ = probe_remote_size(dl_url, use_range_get=False, timeout=timeout)
                    if sz is not None:
                        rec["network"]["estimated_bytes"] = sz
                        rec["network"]["size_basis"] = basis
                    if hosts:
                        rec["network"]["final_hosts"] = _dedupe(rec["network"]["final_hosts"] + hosts)
                elif not needs_dl:
                    rec["network"]["estimated_bytes"] = 0
                    rec["network"]["size_basis"] = "exact"

    elif adapter == "claude-native":
        cfg_channel = _read_claude_channel(home_dir)
        rec["track"]["current"] = cfg_channel or "latest"
        requested = channel or ("latest" if pre else (cfg_channel or "latest"))
        rec["track"]["requested"] = requested
        cli_bin = eff.get("entry_path") or eff.get("resolved_path") or "claude"
        rec["planned_command"] = [cli_bin, "update"]

        inferred_track = cfg_channel or "latest"
        if channel and channel != inferred_track:
            rec["gates"].append("cross-track")
            rec["reasons"].append(f"track switch requested: {inferred_track} -> {channel}")

        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            r_lat = http_request(endpoints["claude_latest"], timeout=timeout)
            r_stb = http_request(endpoints["claude_stable"], timeout=timeout)
            lat_ver = extract_version(r_lat["body"].decode("utf-8", errors="replace")) if r_lat["ok"] else None
            stb_ver = extract_version(r_stb["body"].decode("utf-8", errors="replace")) if r_stb["ok"] else None
            rec["track"]["available_latest"] = lat_ver
            rec["track"]["available_stable"] = stb_ver
            hosts = [h for h in (r_lat.get("final_host"), r_stb.get("final_host")) if h]
            rec["network"]["final_hosts"] = _dedupe(hosts)
            rec["network"]["source_url"] = endpoints["claude_stable"] if requested == "stable" else endpoints["claude_latest"]

            cand = stb_ver if requested == "stable" else lat_ver
            if not cand:
                err_kind = r_lat.get("error_kind") or r_stb.get("error_kind") or "probe-error"
                rec["network"]["probe_status"] = err_kind
                rec["gates"].append("probe-error")
                rec["reasons"].append("failed to fetch Claude release version")
            else:
                rec["network"]["probe_status"] = "ok"
                # Never treat installed > stable as conflict/downgrade when no channel override is set
                rec["versions"]["candidate"] = cand
                cmp = compare_semver(before, cand)
                if cmp is not None and cmp < 0:
                    plat_key, _ = detect_platform_key()
                    m_url = endpoints["claude_manifest"].format(version=quote(cand, safe=""))
                    mr = http_request(m_url, timeout=timeout)
                    if mr["ok"]:
                        try:
                            mdata = json.loads(mr["body"].decode("utf-8"))
                            sz = ((mdata.get("platforms") or {}).get(plat_key) or {}).get("size")
                            if isinstance(sz, int):
                                rec["network"]["estimated_bytes"] = sz
                                rec["network"]["size_basis"] = "exact"
                        except Exception:
                            pass
                else:
                    rec["network"]["estimated_bytes"] = 0
                    rec["network"]["size_basis"] = "exact"

    elif adapter == "grok-native":
        # Strictly zero-write HTTP probe; NEVER runs `grok update --check --json`.
        ver_out_track: str | None = None
        gbin = eff.get("entry_path") or eff.get("resolved_path") or "grok"
        rc_v, out_v, _, _ = run_readonly_cmd([gbin, "--version"], timeout=min(timeout, 5.0))
        if rc_v == 0:
            tm = GROK_TRACK_RE.search(out_v.strip())
            if tm:
                ver_out_track = tm.group(1).lower()
        cur_track = ver_out_track or _read_grok_config_channel(home_dir) or "stable"
        requested = channel or ("alpha" if pre else cur_track)
        rec["track"]["current"] = cur_track
        rec["track"]["requested"] = requested

        cmd = [gbin, "update"]
        if requested != cur_track:
            if requested == "alpha":
                cmd.append("--alpha")
            elif requested == "stable":
                cmd.append("--stable")
            rec["gates"].append("cross-track")
            rec["reasons"].append(f"track switch requested: {cur_track} -> {requested}")
        rec["planned_command"] = cmd

        # Inspect sibling symlinks (agent, gork) across symlink_chain dirs and ~/.grok/bin
        cand_dirs: list[Path] = []
        for chain_path in eff.get("symlink_chain") or []:
            cand_dirs.append(Path(chain_path).parent)
        if eff.get("entry_path"):
            cand_dirs.append(Path(eff["entry_path"]).parent)
        cand_dirs.append(home_dir / ".grok" / "bin")
        siblings_found: list[str] = []
        seen_sib: set[str] = set()
        for gdir in cand_dirs:
            for sib in ("agent", "gork"):
                sp = gdir / sib
                if os.path.lexists(sp) and str(sp) not in seen_sib:
                    seen_sib.add(str(sp))
                    siblings_found.append(f"{sp}->{os.path.realpath(str(sp))}")
        if siblings_found:
            rec["verify"]["evidence"].append(f"siblings: {', '.join(siblings_found)}")

        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            def _fetch_grok_track(primary_key: str, fallback_key: str) -> tuple[str | None, dict[str, Any]]:
                r = http_request(endpoints[primary_key], timeout=timeout)
                if r["ok"]:
                    v = extract_version(r["body"].decode("utf-8", errors="replace"))
                    if v:
                        return v, r
                r2 = http_request(endpoints[fallback_key], timeout=timeout)
                if r2["ok"]:
                    v = extract_version(r2["body"].decode("utf-8", errors="replace"))
                    if v:
                        return v, r2
                return None, r2 if not r["ok"] else r

            stb_ver, r_stb = _fetch_grok_track("grok_stable", "grok_gcs_stable")
            alp_ver, r_alp = _fetch_grok_track("grok_alpha", "grok_gcs_alpha")
            if alp_ver and (not stb_ver or (compare_semver(stb_ver, alp_ver) or 0) < 0):
                rec["track"]["available_prerelease"] = alp_ver
            rec["track"]["available_stable"] = stb_ver
            hosts = [h for h in (r_stb.get("final_host"), r_alp.get("final_host")) if h]
            rec["network"]["final_hosts"] = _dedupe(hosts)
            cand = alp_ver if requested == "alpha" else stb_ver
            rec["network"]["source_url"] = endpoints["grok_alpha"] if requested == "alpha" else endpoints["grok_stable"]
            if not cand:
                err_kind = r_stb.get("error_kind") or r_alp.get("error_kind") or "probe-error"
                rec["network"]["probe_status"] = err_kind
                rec["gates"].append("probe-error")
                rec["reasons"].append("failed to fetch Grok release version")
            else:
                rec["network"]["probe_status"] = "ok"
                rec["versions"]["candidate"] = cand
                cmp = compare_semver(before, cand)
                if cmp is not None and cmp < 0:
                    _, grok_plat = detect_platform_key()
                    b_url = endpoints["grok_binary"].format(version=quote(cand, safe=""), platform=grok_plat)
                    sz, basis, b_hosts, _ = probe_remote_size(b_url, use_range_get=False, timeout=timeout)
                    if sz is not None:
                        rec["network"]["estimated_bytes"] = sz
                        rec["network"]["size_basis"] = basis
                    if b_hosts:
                        rec["network"]["final_hosts"] = _dedupe(rec["network"]["final_hosts"] + b_hosts)
                else:
                    rec["network"]["estimated_bytes"] = 0
                    rec["network"]["size_basis"] = "exact"

    elif adapter == "kimi-native":
        kbin = eff.get("entry_path") or eff.get("resolved_path") or "kimi"
        rec["track"]["current"] = "stable"
        rec["track"]["requested"] = channel or ("prerelease" if pre else "stable")
        if pre or (channel and channel != "stable"):
            rec["gates"].append("cross-track")
            rec["reasons"].append("Kimi adapter tracks latest.json only")
        rec["planned_command"] = [kbin, "upgrade", "--yes"]

        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            rec["network"]["source_url"] = endpoints["kimi_latest_json"]
            resp = http_request(endpoints["kimi_latest_json"], timeout=timeout)
            if resp.get("final_host"):
                rec["network"]["final_hosts"] = [resp["final_host"]]
            cand: str | None = None
            if resp["ok"]:
                try:
                    j = json.loads(resp["body"].decode("utf-8"))
                    if isinstance(j, dict):
                        cand = extract_version(str(j.get("version") or ""))
                        if j.get("rollout") is not None:
                            rec["track"]["rollout"] = j["rollout"]
                        if j.get("publishedAt"):
                            rec["track"]["published_at"] = j["publishedAt"]
                except Exception:
                    cand = None
            if not cand:
                r2 = http_request(endpoints["kimi_latest_text"], timeout=timeout)
                if r2.get("final_host"):
                    rec["network"]["final_hosts"] = _dedupe(rec["network"]["final_hosts"] + [r2["final_host"]])
                if r2["ok"]:
                    cand = extract_version(r2["body"].decode("utf-8", errors="replace"))
            if not cand:
                rec["network"]["probe_status"] = resp.get("error_kind") or "probe-error"
                rec["gates"].append("probe-error")
                rec["reasons"].append("failed to fetch Kimi release metadata")
            else:
                rec["network"]["probe_status"] = "ok"
                rec["versions"]["candidate"] = cand
                cmp = compare_semver(before, cand)
                if cmp is not None and cmp < 0 and rec["track"].get("rollout"):
                    rec["advisories"].append("staged-rollout")
                    rec["reasons"].append("latest.json reports rollout metadata; kimi upgrade may lag")
                elif cmp is not None and cmp >= 0:
                    rec["network"]["estimated_bytes"] = 0
                    rec["network"]["size_basis"] = "exact"

    elif adapter == "agy-native":
        abin = eff.get("entry_path") or eff.get("resolved_path") or "agy"
        rec["track"]["current"] = "latest"
        rec["track"]["requested"] = channel or ("prerelease" if pre else "latest")
        rec["planned_command"] = [abin, "update"]
        if offline:
            rec["network"]["probe_status"] = "offline-skipped"
            rec["gates"].append("offline-skipped")
        else:
            url = endpoints["agy_releases_latest"]
            rec["network"]["source_url"] = url
            resp = http_request(url, method="HEAD", timeout=timeout, follow_redirects=False, read_bytes=0)
            if resp.get("final_host"):
                rec["network"]["final_hosts"] = [resp["final_host"]]
            loc = resp.get("location") or ""
            m = RELEASE_TAG_RE.search(loc)
            if resp["ok"] and m:
                tag = m.group(1)
                rec["network"]["probe_status"] = "ok"
                rec["versions"]["candidate"] = extract_version(tag) or tag.lstrip("v")
                rec["release_url"] = urljoin(url, loc) if loc.startswith("/") else loc
                cmp = compare_semver(before, rec["versions"]["candidate"])
                if cmp is not None and cmp >= 0:
                    rec["network"]["estimated_bytes"] = 0
                    rec["network"]["size_basis"] = "exact"
            else:
                rec["network"]["probe_status"] = resp.get("error_kind") or "probe-error"
                rec["gates"].append("probe-error")
                rec["reasons"].append(f"failed to resolve latest release redirect: {resp.get('error') or 'no Location'}")

    else:
        rec["network"]["probe_status"] = "not-checked"
        rec["reasons"].append("unrecognized native CLI origin; failing closed")

    _apply_common_gates_and_advisories(
        rec,
        proxy_vars=proxy_vars,
        confirm_above_bytes=confirm_above_bytes,
    )
    _finalize_action_and_status(rec)
    rec["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return rec


def summarize_states(tools: list[dict[str, Any]]) -> dict[str, int]:
    counts = {state: 0 for state in TERMINAL_STATES}
    for t in tools:
        st = t.get("status")
        if st in counts:
            counts[st] += 1
    return counts


def compute_batch_estimate(tools: list[dict[str, Any]]) -> tuple[int, int]:
    """Sum estimated download bytes and unknown-size count across tools with pending updates."""
    total_bytes = 0
    unknown_count = 0
    for t in tools:
        if t["action"] in ("uninstalled", "up-to-date"):
            continue
        before = t["versions"]["before"]
        cand = t["versions"]["candidate"]
        cmp = compare_semver(before, cand)
        has_cli_update = (cmp is not None and cmp < 0) or (
            before is not None and cand is not None and cmp is None and before != cand
        )
        if not has_cli_update:
            continue
        est = t["network"].get("estimated_bytes")
        if isinstance(est, int):
            total_bytes += est
        else:
            unknown_count += 1
    return total_bytes, unknown_count


def strip_internal(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out["tools"] = [{k: v for k, v in t.items() if k != "_internal"} for t in payload.get("tools", [])]
    return out


def run_probes(
    inv_payload: dict[str, Any],
    *,
    home_dir: Path,
    search_path: str,
    process_table: list[tuple[int, int, str]],
    pre: bool = False,
    channel: str | None = None,
    offline: bool = False,
    timeout: float = 8.0,
    confirm_above_bytes: int | None = None,
    confirm_batch_above_bytes: int | None = None,
    include_doctor: bool = True,
    include_claude_stop: bool = True,
    endpoints: dict[str, str] | None = None,
    npm_registry_override: str | None = None,
    env: dict[str, str] | None = None,
    keep_internal: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    merged_endpoints = {**DEFAULT_ENDPOINTS, **(endpoints or {})}
    inv_tools = inv_payload.get("tools", [])
    companions = inv_payload.get("companions") or {}
    proxy_vars = detect_proxy_env_names(env)
    brew_available = shutil.which("brew", path=search_path) is not None
    node_versions = probe_node_versions(search_path)

    claude_installed = any(
        _detect_adapter(item) == "claude-native" and effective_target(item).get("resolution") != "missing"
        for item in inv_tools
    )

    tool_results: dict[str, dict[str, Any]] = {}
    doctor_res: dict[str, Any] = {
        "status": "skipped",
        "errors": 0,
        "warnings": 0,
        "findings": [],
        "diff": {"new_fails": [], "new_warns": [], "resolved": []},
    }
    stop_res: dict[str, Any] = {"status": "not-applicable", "detail": ""}

    max_workers = max(4, min(20, len(inv_tools) + 4))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs: dict[Any, str] = {}
        for item in inv_tools:
            fut = pool.submit(
                probe_single_tool,
                item,
                home_dir=home_dir,
                search_path=search_path,
                node_versions=node_versions,
                proxy_vars=proxy_vars,
                pre=pre,
                channel=channel,
                offline=offline,
                timeout=timeout,
                confirm_above_bytes=confirm_above_bytes,
                endpoints=merged_endpoints,
                npm_registry_override=npm_registry_override,
            )
            futs[fut] = f"tool:{item['key']}"

        if include_doctor:
            futs[pool.submit(run_aipane_doctor, companions.get("aipane-doctor"), timeout=max(timeout, 12.0))] = "doctor"
        if include_claude_stop:
            futs[
                pool.submit(
                    run_claude_stop_patch_check,
                    companions.get("aipane-patch-claude-stop"),
                    claude_installed=claude_installed,
                    timeout=min(timeout, 10.0),
                )
            ] = "stop_patch"

        for fut in as_completed(futs):
            tag = futs[fut]
            if tag == "doctor":
                doctor_res = fut.result()
            elif tag == "stop_patch":
                stop_res = fut.result()
            elif tag.startswith("tool:"):
                tool_results[tag[5:]] = fut.result()

    # Preserve discovery order
    ordered_tools = [tool_results[item["key"]] for item in inv_tools]
    open_sessions = find_open_sessions(inv_tools, process_table)
    open_keys = {s["key"] for s in open_sessions}
    for t in ordered_tools:
        if t["key"] in open_keys:
            t["advisories"] = _dedupe(t["advisories"] + ["stale-open-sessions"])
        if doctor_res.get("warnings", 0) > 0:
            t["advisories"] = _dedupe(t["advisories"] + ["doctor-preexisting-warnings"])
        if t["adapter"] == "claude-native" and stop_res.get("status") == "not-checked":
            t["advisories"] = _dedupe(t["advisories"] + ["claude-stop-patch-not-checked"])

    batch_bytes, unknown_count = compute_batch_estimate(ordered_tools)
    if confirm_batch_above_bytes is not None and batch_bytes >= confirm_batch_above_bytes:
        for t in ordered_tools:
            if t["action"] in ("upgrade", "self-upgrade-last"):
                t["gates"] = _dedupe(t["gates"] + ["size-threshold"])
                t["reasons"] = _dedupe(
                    t["reasons"] + [f"batch estimated bytes {batch_bytes} >= threshold {confirm_batch_above_bytes}"]
                )
                if t["action"] == "upgrade":
                    t["action"] = "blocked"
                    t["status"] = "已拦截"

    disk_free = collect_disk_free_bytes(inv_tools, home_dir)
    mode = "offline" if offline else "check"
    has_probe_issue = any(
        t["action"] != "uninstalled"
        and (
            t["network"]["probe_status"] in ("probe-error", "timeout", "offline-skipped")
            or any(g in ("probe-error", "offline-skipped") for g in t.get("gates", []))
        )
        for t in ordered_tools
    )
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "ok": not has_probe_issue,
        "checked_at": utc_now_iso(),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "source": inv_payload.get("source"),
        "summary": summarize_states(ordered_tools),
        "batch_estimated_bytes": batch_bytes,
        "unknown_size_count": unknown_count,
        "disk_free_bytes": disk_free,
        "env": {
            "proxy_env_vars": proxy_vars,
            "node_versions": node_versions,
            "brew_available": brew_available,
        },
        "doctor": doctor_res,
        "claude_stop_patch": stop_res,
        "open_sessions": open_sessions,
        "unmatched_filters": inv_payload.get("unmatched_filters", []),
        "tools": ordered_tools,
    }
    return payload if keep_internal else strip_internal(payload)
