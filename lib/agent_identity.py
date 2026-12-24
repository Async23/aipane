"""Pane-local Agent identity (harness / model / effort) normalization, evidence extraction, and tmux projection."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import time
from typing import Any, Iterator, Mapping

from agent_activity_contract import (
    ACTIVITY_FIELD_SEPARATOR,
    IDENTITY_OPTIONS,
    PANE_IDENTITY_CHIP_OPTION,
    PANE_IDENTITY_OWNER_OPTION,
    PANE_IDENTITY_RECORD_OPTION,
    PANE_IDENTITY_TONE_OPTION,
)
from agent_tones import (
    NEUTRAL_TONE,
    PROVIDER_PREFIXES,
    TONE_CODES,
    canonical_tone_code,
    resolve_agent_tone,
)

# Canonical harness registry: canonical_name -> (ai_key, short_alias, display_label)
HARNESS_META: dict[str, tuple[str, str, str]] = {
    "antigravity": ("a", "agy", "Antigravity"),
    "claude": ("c", "claude", "Claude Code"),
    "codex": ("x", "codex", "Codex"),
    "grok": ("g", "grok", "Grok Build"),
    "dsh": ("d", "dsh", "dsh"),
    "pi": ("p", "pi", "Pi"),
    "kimi": ("k", "kimi", "Kimi Code"),
    "mcode": ("m", "mcode", "MiniMax Code"),
}

_HARNESS_ALIASES: dict[str, str] = {
    "a": "antigravity",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "c": "claude",
    "claude": "claude",
    "claude-code": "claude",
    "x": "codex",
    "codex": "codex",
    "g": "grok",
    "grok": "grok",
    "d": "dsh",
    "dsh": "dsh",
    "dsh-tui": "dsh",
    "p": "pi",
    "pi": "pi",
    "k": "kimi",
    "kimi": "kimi",
    "kimi-code": "kimi",
    "m": "mcode",
    "mcode": "mcode",
    "minimax": "mcode",
    "minimax-code": "mcode",
}

_EFFORT_MAP: dict[str, str] = {
    "low": "low",
    "l": "low",
    "minimal": "min",
    "min": "min",
    "medium": "medium",
    "med": "medium",
    "m": "medium",
    "high": "high",
    "h": "high",
    "xhigh": "xhigh",
    "xh": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "very-high": "xhigh",
    "max": "max",
    "mx": "max",
    "ultra": "ultra",
    "ultracode": "xhigh",
    "auto": "auto",
    "off": "off",
    "think": "think",
}

_EFFORT_IGNORE = {"", "none", "null", "default", "unset", "unknown", "standard"}

_PROVIDER_PREFIXES = PROVIDER_PREFIXES

# Concise pure-ASCII channel tags used only during same-window chip disambiguation
# when two panes run the same underlying model through different provider prefixes.
_PROVIDER_SHORT_TAGS: dict[str, str] = {
    "openrouter": "or",
    "gcp": "gcp",
    "vertex": "vtx",
    "bedrock": "br",
    "aiproxy": "ap",
    "anthropic": "ant",
    "openai": "oai",
    "google": "ggl",
    "xai": "xai",
    "minimax-mplan": "mmp",
    "minimax-cn": "mcn",
    "minimax": "mm",
    "minimaxai": "mai",
    "mplan": "mp",
    "kimi-code": "kc",
    "moonshot": "ms",
    "moonshotai": "msa",
    "deepseek-official": "dso",
    "deepseek-api": "dsa",
    "deepseek": "ds",
    "deepseek-ai": "dai",
    "qwen": "qw",
    "alibaba": "ali",
    "dashscope": "dsc",
    "bailian-token-plan": "btp",
    "bailian": "bl",
    "zhipu": "zp",
    "zhipuai": "zpa",
    "zai": "zai",
    "thudm": "thu",
    "xiaomi": "xm",
    "ollama": "ol",
    "cursor-bridge": "cb",
    "cx": "cx",
    "cu": "cu",
    "router-codex": "rcx",
    "router-cursor": "rcu",
    "router": "rt",
}

_CLAUDE_VER_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*$")
_GROK_CMD_RE = re.compile(r"^grok(?:-[0-9a-zA-Z._-]+)?$")
_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$")
_ASCII_TOKEN_RE = re.compile(r"[^a-z0-9.\-]+")
_CLAUDE_FAMILY_RE = re.compile(
    r"^(?:claude[-_ ]?)?(opus|sonnet|haiku|fable)[-_ ]?(\d+(?:[.\-]\d+)?)(?:[-_ ].*)?$"
)
_GEMINI_NAMED_RE = re.compile(
    r"^gemini[-_ ]?(?:\d+(?:\.\d+)?[-_ ]?)?(neon|argon|carbon|hydrogen|helium|pro|flash|ultra)(?:[-_ ]?(\d+(?:\.\d+)?))?$"
)
_ORCH_TIER_MAP: dict[str, tuple[str, str]] = {
    "neon": ("orch-neon", "Orch Neon"),
    "carbon": ("orch-carb", "Orch Carbon"),
    "argon": ("orch-arg", "Orch Argon"),
    "hydrogen": ("orch-hyd", "Orch Hydrogen"),
    "helium": ("orch-hel", "Orch Helium"),
}
_ORCH_TIER_ALT = "neon|argon|carbon|hydrogen|helium"
_ORCH_EXPLICIT_TIER_RE = re.compile(rf"^orchestrator-(?:{_ORCH_TIER_ALT})$")
_ORCH_TIER_SEG_RE = re.compile(rf"(?:^|-)orchestrator-({_ORCH_TIER_ALT})(?:-|$)")
_ORCH_PAREN_TIER_RE = re.compile(rf"\(\s*({_ORCH_TIER_ALT})\s*\)", re.IGNORECASE)
_ORCH_EFFORT_SUFFIX_RE = re.compile(
    r"-(?:low|medium|med|high|xhigh|max|ultra|minimal|min|think|auto|off)$"
)
_GPT_NAMED_RE = re.compile(r"^gpt[-_ ]?(\d+(?:\.\d+)?)[-_ ]([a-z][a-z0-9]*)$")
_GPT_PLAIN_RE = re.compile(r"^gpt[-_ ]?(\d+(?:\.\d+)?)(?:[-_ ](?:codex|mini|nano|turbo))?$")
_GROK_VER_RE = re.compile(r"^grok[-_ ]?(\d+(?:\.\d+)?)(?:[-_ ](.*))?$")
_KIMI_VER_RE = re.compile(r"^(?:kimi[-_ ]?)?(k\d+(?:\.\d+)?)(?:[-_ ](.*))?$")
_QWEN_VER_RE = re.compile(r"^qwen[-_ ]?(\d+(?:\.\d+)?)(?:[-_ ](.*))?$")
_GLM_VER_RE = re.compile(r"^glm[-_ ]?(\d+(?:\.\d+)?)(?:[-_ ](.*))?$")
_MINIMAX_VER_RE = re.compile(r"^(?:minimax[-_ ]?)(m\d+(?:\.\d+)?)(?:[-_ ](.*))?$")
_DEEPSEEK_VER_RE = re.compile(r"^deepseek[-_ ]?(.*)$")
_MIMO_RE = re.compile(r"^mimo[-_ ]?v?(\d+(?:\.\d+)?)(?::([a-z0-9]+))?$")

# In-process file mtime cache: (kind, path_str) -> (mtime_ns, size, result)
_FILE_PARSE_CACHE: dict[tuple[str, str], tuple[int, int, tuple[str, str, str]]] = {}
_FILE_PARSE_CACHE_MAX = 256


def canonical_harness(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    return _HARNESS_ALIASES.get(raw.strip().lower(), "")


def harness_key(harness: str) -> str:
    canon = canonical_harness(harness)
    return HARNESS_META[canon][0] if canon in HARNESS_META else ""


def harness_alias(harness: str) -> str:
    canon = canonical_harness(harness)
    return HARNESS_META[canon][1] if canon in HARNESS_META else ""


def harness_label(harness: str) -> str:
    canon = canonical_harness(harness)
    return HARNESS_META[canon][2] if canon in HARNESS_META else ""


def command_compatible_with_harness(harness: str, current_command: str) -> bool:
    """Return True when tmux #{pane_current_command} can legally host `harness`."""
    canon = canonical_harness(harness)
    cmd = (current_command or "").strip()
    if not canon or not cmd:
        return False
    low = cmd.lower()
    if canon == "antigravity":
        return low == "agy"
    if canon == "claude":
        return low == "claude" or bool(_CLAUDE_VER_RE.match(cmd))
    if canon == "codex":
        return low == "codex" or low.startswith("codex-")
    if canon == "grok":
        return bool(_GROK_CMD_RE.match(low))
    if canon == "kimi":
        return low == "kimi" or low.startswith("kimi-")
    if canon == "dsh":
        return low in {"dsh", "dsh-tui", "node"}
    if canon == "pi":
        return low in {"pi", "node"} or low.startswith("pi-")
    if canon == "mcode":
        return low in {"mcode", "minimax", "node"} or low.startswith("mcode-")
    return False


def normalize_effort(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower().strip("[]()")
    if cleaned in _EFFORT_IGNORE:
        return ""
    if cleaned in _EFFORT_MAP:
        return _EFFORT_MAP[cleaned]
    if re.fullmatch(r"[a-z0-9_-]{1,8}", cleaned):
        return cleaned
    return ""


def _split_provider_prefix(raw: str) -> tuple[tuple[str, ...], str]:
    text = raw.strip()
    prefixes: list[str] = []
    changed = True
    while changed:
        changed = False
        low = text.lower()
        for prefix in _PROVIDER_PREFIXES:
            if low.startswith(prefix):
                prefixes.append(prefix.rstrip("/-"))
                text = text[len(prefix):]
                changed = True
                break
    return tuple(prefixes), text.strip()


def _strip_provider_prefix(raw: str) -> str:
    _, stripped = _split_provider_prefix(raw)
    return stripped


def _clean_ascii_short(text: str, limit: int = 8) -> str:
    ascii_only = _ASCII_TOKEN_RE.sub("", text.lower()).strip("-.")
    if len(ascii_only) <= limit:
        return ascii_only
    return ascii_only[:limit].rstrip("-.")


def format_model_names(
    harness: str,
    model_id: str,
    display_name: str = "",
) -> tuple[str, str]:
    """Return `(short_name, friendly_display)` for top border & ⌘⌥P picker.

    - `short_name`: pure ASCII, lowercase, <= 9 chars, readable without cryptic
      codes; strips redundant harness prefix (e.g. `grok-4.7` on `grok` -> `4.7`).
    - `friendly_display`: concise human label for the ⌘⌥P model column.
    """
    canon = canonical_harness(harness)
    raw_id = (model_id or "").strip()
    raw_disp = (display_name or "").strip()
    if raw_id.lower() in {"", "unknown", "<synthetic>", "default", "auto"}:
        if raw_disp.lower() in {"", "unknown", "<synthetic>", "default", "auto"}:
            return "", ""
        raw_id = raw_disp

    stripped = _strip_provider_prefix(raw_id)
    stripped = _DATE_SUFFIX_RE.sub("", stripped)
    low = stripped.lower()
    # Normalize display labels that may have been passed instead of IDs (e.g. "Gemini 4 Neon (XHigh)")
    low_no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", low).strip()
    norm = re.sub(r"[\s_]+", "-", low_no_paren)

    def _pick_disp(fallback: str) -> str:
        if raw_disp:
            # Strip trailing provider suffixes like " · OpenRouter" or "(Local)" for compact list column
            compact = raw_disp.split("·", 1)[0].strip()
            compact = re.sub(r"\s*\((?:low|medium|high|xhigh|max|ultra|local)\)\s*$", "", compact, flags=re.I).strip()
            if compact and len(compact) <= 18:
                return compact
        return fallback

    # 0. Gemini Orchestrator (must run before Gemini tier checks so
    #    `gemini-pro-orchestrator-neon` does not collapse to `neon`).
    orch_base = low.split("·", 1)[0].strip()
    orch_base = re.sub(r"\s*\[[^\]]*\]\s*", " ", orch_base).strip()
    orch_no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", orch_base).strip()
    orch_norm = re.sub(r"[\s_]+", "-", orch_no_paren).strip("-")
    id_orch_norm = re.sub(r"[\s_()]+", "-", orch_base).strip("-")
    id_orch_no_eff = id_orch_norm
    while True:
        updated = _DATE_SUFFIX_RE.sub("", id_orch_no_eff)
        updated = _ORCH_EFFORT_SUFFIX_RE.sub("", updated)
        if updated == id_orch_no_eff or not updated:
            break
        id_orch_no_eff = updated
    disp_base = raw_disp.split("·", 1)[0].strip()
    disp_base = re.sub(r"\s*\[[^\]]*\]\s*", " ", disp_base).strip().lower()
    disp_no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", disp_base).strip()
    disp_norm = re.sub(r"[\s_]+", "-", disp_no_paren).strip("-")
    is_gemini_orch = (
        (canon == "antigravity" and orch_norm == "orchestrator")
        or ("gemini" in orch_norm and "orchestrator" in orch_norm)
        or ("gemini" in disp_norm and "orchestrator" in disp_norm)
        or bool(_ORCH_EXPLICIT_TIER_RE.match(id_orch_no_eff))
    )
    if is_gemini_orch:
        orch_tier = ""
        for cand_match in (
            _ORCH_TIER_SEG_RE.search(orch_norm),
            _ORCH_PAREN_TIER_RE.search(orch_base),
            _ORCH_PAREN_TIER_RE.search(disp_base),
            _ORCH_TIER_SEG_RE.search(disp_norm),
        ):
            if cand_match:
                orch_tier = cand_match.group(1).lower()
                break
        if orch_tier in _ORCH_TIER_MAP:
            return _ORCH_TIER_MAP[orch_tier]
        return "orch", "Orchestrator"

    # 1. Gemini named tiers (Neon / Argon / Carbon / Hydrogen / Helium)
    m = _GEMINI_NAMED_RE.match(norm)
    if m:
        tier = m.group(1)
        ver = m.group(2) or ""
        if tier in {"neon", "argon", "carbon", "helium"}:
            return tier, tier.capitalize()
        if tier == "hydrogen":
            return "hydro", "Hydrogen"
        if ver:
            return f"g{ver}{tier[0]}", _pick_disp(f"Gemini {ver} {tier.capitalize()}")
        return f"gem-{tier[:3]}", _pick_disp(f"Gemini {tier.capitalize()}")
    if "neon" in norm and "gemini" in norm:
        return "neon", "Neon"
    if "argon" in norm and "gemini" in norm:
        return "argon", "Argon"
    if "carbon" in norm and "gemini" in norm:
        return "carbon", "Carbon"
    if "hydrogen" in norm and "gemini" in norm:
        return "hydro", "Hydrogen"
    if "helium" in norm and "gemini" in norm:
        return "helium", "Helium"
    if norm in {"neon", "argon", "carbon", "helium"}:
        return norm, norm.capitalize()
    if norm == "hydrogen":
        return "hydro", "Hydrogen"

    # Strip trailing effort tag on router aliases (e.g. gpt-5-5-xhigh -> gpt-5.5)
    norm_no_eff = re.sub(r"-(?:low|medium|high|xhigh|max|ultra)$", "", norm)
    norm_ver = re.sub(r"(gpt-\d+)-(\d+)$", r"\1.\2", norm_no_eff)

    # 2. GPT / Codex named & numeric models
    m = _GPT_NAMED_RE.match(norm_no_eff)
    if m:
        ver, family = m.group(1), m.group(2)
        disp = f"{ver}-{family.capitalize()}"
        if family in {"astra", "sol", "luna", "terra"}:
            if ver in {"6.2", "6.0"} or ver == "":
                return family, disp
            return _clean_ascii_short(f"{ver}{family}", 8), disp
        return _clean_ascii_short(f"{ver}-{family}", 8), disp
    m = _GPT_PLAIN_RE.match(norm_ver)
    if m:
        ver = m.group(1)
        suffix = ""
        if "mini" in norm_ver:
            suffix = "m"
        elif "nano" in norm_ver:
            suffix = "n"
        short = f"{ver}{suffix}" if canon == "codex" else f"gpt{ver}{suffix}"
        return _clean_ascii_short(short, 8), f"GPT-{ver}"

    # 3. Qwen family
    m = _QWEN_VER_RE.match(norm)
    if m:
        ver, tail = m.group(1), (m.group(2) or "")
        if "35b" in tail:
            return f"q{ver}-35b", f"Qwen {ver} 35B"
        if "flash" in tail:
            return f"q{ver}f", f"Qwen {ver} Flash"
        if "coder" in tail:
            return f"q{ver}c", f"Qwen {ver} Coder"
        if "max" in tail or not tail:
            return f"qwen{ver}", f"Qwen {ver} Max" if "max" in tail else f"Qwen {ver}"
        return _clean_ascii_short(f"q{ver}-{tail}", 8), _pick_disp(f"Qwen {ver} {tail}")

    # 4. Kimi family
    m = _KIMI_VER_RE.match(norm)
    if m:
        ver, tail = m.group(1), (m.group(2) or "")
        if "highspeed" in tail or "hs" in tail:
            return _clean_ascii_short(f"{ver}hs", 7), f"Kimi {ver.upper()} HS"
        if "pro" in tail:
            return ver, f"Kimi {ver.upper()} Pro"
        return ver, f"Kimi {ver.upper()}"

    # 5. Grok family
    m = _GROK_VER_RE.match(norm)
    if m:
        ver, tail = m.group(1), (m.group(2) or "")
        fast = "fast" in tail
        if canon == "grok":
            short = f"{ver}f" if fast else ver
        else:
            short = f"g{ver}f" if fast else f"grok{ver}"
        disp = f"Grok {ver} Fast" if fast else f"Grok {ver}"
        return _clean_ascii_short(short, 8), disp

    # 6. Claude family
    m = _CLAUDE_FAMILY_RE.match(norm)
    if m:
        fam, ver = m.group(1), m.group(2).replace("-", ".")
        fam_short = {"opus": "opus", "sonnet": "son", "haiku": "hai", "fable": "fab"}[fam]
        return _clean_ascii_short(f"{fam_short}{ver}", 8), f"{fam.capitalize()} {ver}"

    # 7. DeepSeek family
    m = _DEEPSEEK_VER_RE.match(norm)
    if m:
        tail = m.group(1) or ""
        if "flash" in tail:
            short = "flash" if canon == "dsh" else "ds-fl"
            return short, "DS V4.1 Flash"
        if "v4" in tail:
            short = "v4pro" if (canon == "dsh" and "pro" in tail) else ("v4" if canon == "dsh" else "ds-v4")
            return short, "DS V4 Pro" if "pro" in tail else "DeepSeek V4"
        if "r1" in tail or "reasoner" in tail:
            return ("r1" if canon == "dsh" else "ds-r1"), "DeepSeek R1"
        short = _clean_ascii_short(tail if canon == "dsh" else f"ds-{tail}", 8)
        return short or "ds", _pick_disp(f"DeepSeek {tail}" if tail else "DeepSeek")

    # 8. GLM family
    m = _GLM_VER_RE.match(norm)
    if m:
        ver = m.group(1)
        return _clean_ascii_short(f"glm{ver}", 8), f"GLM {ver}"

    # 9. MiniMax family
    m = _MINIMAX_VER_RE.match(norm)
    if m:
        ver = m.group(1)
        return _clean_ascii_short(ver, 8), f"MiniMax {ver.upper()}"

    # 10. MiMo / Ollama local tagged models
    m = _MIMO_RE.match(norm)
    if m:
        ver, tag = m.group(1), m.group(2) or ""
        short = f"mimo{tag}" if tag else f"mimo{ver}"
        return _clean_ascii_short(short, 8), f"MiMo {ver} {tag.upper()}".strip()

    # 11. Generic deterministic fallback (preserve `:tag` like Ollama models)
    if ":" in stripped:
        base, _, tag = stripped.partition(":")
        tag_clean = _clean_ascii_short(tag, 3)
        base_clean = _clean_ascii_short(base, max(3, 8 - len(tag_clean)))
        short = f"{base_clean}{tag_clean}" if tag_clean else base_clean
        return short, _pick_disp(stripped[:16])

    # Strip redundant harness prefix from unknown models (e.g. "grok-build" on grok)
    generic = norm
    h_alias = harness_alias(canon)
    for pref in (f"{canon}-", f"{h_alias}-"):
        if pref and len(pref) > 1 and generic.startswith(pref) and len(generic) > len(pref):
            generic = generic[len(pref):]
            break
    short = _clean_ascii_short(generic, 8)
    disp = _pick_disp(stripped[:16])
    return short, disp


def format_chip(harness: str, model_short: str = "") -> str:
    """Format the pure-ASCII top-border identity chip: `<key>/<short>` or `<key>`."""
    key = harness_key(harness)
    if not key:
        return ""
    short = _clean_ascii_short(model_short, 9) if model_short else ""
    return f"{key}/{short}" if short else key


@dataclass(frozen=True)
class PaneIdentity:
    harness: str
    harness_key: str
    harness_label: str
    owner: str
    chip: str
    model_id: str = ""
    model_display: str = ""
    model_short: str = ""
    effort: str = ""
    source: str = ""
    session_id: str = ""
    pane_id: str = ""
    pane_tty: str = ""
    socket_path: str = ""
    server_pid: str = ""
    process_pid: int = 0
    process_started_at: str = ""
    updated_at: int = 0
    tone: str = NEUTRAL_TONE

    def semantic_key(self) -> tuple[str, ...]:
        """Fields that warrant a tmux write when changed (ignores updated_at)."""
        return (
            self.harness,
            self.owner,
            self.chip,
            self.tone,
            self.model_id,
            self.model_display,
            self.model_short,
            self.effort,
            self.source,
            self.session_id,
            str(self.process_pid),
            self.process_started_at,
        )

    def to_record_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": 1,
            "harness": self.harness,
            "harness_key": self.harness_key,
            "harness_label": self.harness_label,
            "owner": self.owner,
            "chip": self.chip,
            "tone": self.tone,
            "model_id": self.model_id,
            "model_display": self.model_display,
            "model_short": self.model_short,
            "effort": self.effort,
            "source": self.source,
            "session_id": self.session_id,
            "pane": {
                "id": self.pane_id,
                "tty": self.pane_tty,
                "socket": self.socket_path,
                "server_pid": self.server_pid,
            },
            "process": {
                "pid": self.process_pid,
                "started_at": self.process_started_at,
            },
            "updated_at": self.updated_at,
        }
        return payload

    def to_record_json(self) -> str:
        return json.dumps(self.to_record_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_record_json(cls, raw: str) -> PaneIdentity | None:
        if not raw or not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("version") != 1:
            return None
        harness = canonical_harness(str(data.get("harness") or ""))
        if not harness:
            return None
        pane = data.get("pane") if isinstance(data.get("pane"), dict) else {}
        proc = data.get("process") if isinstance(data.get("process"), dict) else {}
        pid_raw = proc.get("pid", 0)
        try:
            proc_pid = int(pid_raw) if pid_raw is not None else 0
        except (TypeError, ValueError):
            proc_pid = 0
        updated_raw = data.get("updated_at", 0)
        try:
            updated_at = int(updated_raw) if updated_raw is not None else 0
        except (TypeError, ValueError):
            updated_at = 0
        model_id = str(data.get("model_id") or "")
        model_display = str(data.get("model_display") or "")
        model_short = str(data.get("model_short") or "")
        chip = str(data.get("chip") or "") or format_chip(harness, model_short)
        raw_tone = data.get("tone")
        tone = canonical_tone_code(str(raw_tone)) if raw_tone is not None else ""
        if not tone:
            tone = resolve_agent_tone(harness, model_id, model_display)
        return cls(
            harness=harness,
            harness_key=str(data.get("harness_key") or "") or harness_key(harness),
            harness_label=str(data.get("harness_label") or "") or harness_label(harness),
            owner=str(data.get("owner") or ""),
            chip=chip,
            model_id=model_id,
            model_display=model_display,
            model_short=model_short,
            effort=normalize_effort(str(data.get("effort") or "")),
            source=str(data.get("source") or ""),
            session_id=str(data.get("session_id") or ""),
            pane_id=str(pane.get("id") or ""),
            pane_tty=str(pane.get("tty") or ""),
            socket_path=str(pane.get("socket") or ""),
            server_pid=str(pane.get("server_pid") or ""),
            process_pid=proc_pid,
            process_started_at=str(proc.get("started_at") or ""),
            updated_at=updated_at,
            tone=tone,
        )

    def matches_pane(
        self,
        *,
        pane_id: str,
        current_command: str,
        socket_path: str = "",
        server_pid: str = "",
        pane_tty: str = "",
        process_pid: int | None = None,
        process_started_at: str | None = None,
    ) -> bool:
        if not self.owner or self.owner != current_command:
            return False
        if not command_compatible_with_harness(self.harness, current_command):
            return False
        if self.pane_id and pane_id and self.pane_id != pane_id:
            return False
        if self.socket_path and socket_path and self.socket_path != socket_path:
            return False
        if self.server_pid and server_pid and self.server_pid != server_pid:
            return False
        if self.pane_tty and pane_tty and self.pane_tty != pane_tty:
            return False
        if process_pid is not None and self.process_pid and self.process_pid != process_pid:
            return False
        if (
            process_started_at is not None
            and self.process_started_at
            and self.process_started_at != process_started_at
        ):
            return False
        return True


def build_pane_identity(
    *,
    harness: str,
    owner: str,
    model_id: str = "",
    display_name: str = "",
    effort: str = "",
    source: str = "",
    session_id: str = "",
    pane_id: str = "",
    pane_tty: str = "",
    socket_path: str = "",
    server_pid: str = "",
    process_pid: int = 0,
    process_started_at: str = "",
    now_ms: int | None = None,
) -> PaneIdentity | None:
    canon = canonical_harness(harness)
    if not canon or not owner:
        return None
    short_name, friendly_disp = format_model_names(canon, model_id, display_name)
    norm_effort = normalize_effort(effort)
    chip = format_chip(canon, short_name)
    tone = resolve_agent_tone(canon, model_id, display_name)
    ts = int(time.time() * 1000) if now_ms is None else now_ms
    return PaneIdentity(
        harness=canon,
        harness_key=harness_key(canon),
        harness_label=harness_label(canon),
        owner=owner,
        chip=chip,
        model_id=(model_id or "").strip(),
        model_display=friendly_disp,
        model_short=short_name,
        effort=norm_effort,
        source=(source or "").strip(),
        session_id=(session_id or "").strip(),
        pane_id=(pane_id or "").strip(),
        pane_tty=(pane_tty or "").strip(),
        socket_path=(socket_path or "").strip(),
        server_pid=(server_pid or "").strip(),
        process_pid=process_pid,
        process_started_at=(process_started_at or "").strip(),
        updated_at=ts,
        tone=tone,
    )


# ---------------------------------------------------------------------------
# Fast mtime-cached tail extractors for all 8 harnesses
# ---------------------------------------------------------------------------


def _iter_lines_reverse(
    path: Path,
    *,
    chunk_size: int = 131072,
    max_bytes: int = 4 * 1024 * 1024,
) -> Iterator[str]:
    """Yield lines from EOF backward in bounded chunks so long sessions find the latest event."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            read_total = 0
            carry = b""
            while pos > 0 and read_total < max_bytes:
                step = min(chunk_size, pos, max_bytes - read_total)
                pos -= step
                fh.seek(pos)
                data = fh.read(step) + carry
                read_total += step
                lines = data.splitlines()
                if pos > 0 and lines:
                    carry = lines[0]
                    lines = lines[1:]
                else:
                    carry = b""
                for raw in reversed(lines):
                    yield raw.decode("utf-8", errors="replace")
            if carry:
                yield carry.decode("utf-8", errors="replace")
    except OSError:
        return


def _read_head_lines(path: Path, max_bytes: int = 131072) -> list[str]:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(max_bytes)
    except OSError:
        return []
    return chunk.decode("utf-8", errors="replace").splitlines()


def _read_tail_lines(path: Path, max_bytes: int = 262144) -> list[str]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            chunk = fh.read()
    except OSError:
        return []
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def _cached_file_extract(
    kind: str,
    path: Path,
    parser,
) -> tuple[str, str, str]:
    try:
        st = path.stat()
    except OSError:
        return "", "", ""
    key = (kind, str(path))
    cached = _FILE_PARSE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    result = parser(path)
    if len(_FILE_PARSE_CACHE) >= _FILE_PARSE_CACHE_MAX:
        _FILE_PARSE_CACHE.clear()
    _FILE_PARSE_CACHE[key] = (st.st_mtime_ns, st.st_size, result)
    return result


def _load_claude_routing_labels(home: Path) -> dict[str, str]:
    path = home / ".claude" / "model-routing.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    models = data.get("models")
    if not isinstance(models, dict):
        return {}
    out: dict[str, str] = {}
    for mid, row in models.items():
        if isinstance(mid, str) and isinstance(row, dict):
            label = row.get("label")
            if isinstance(label, str) and label.strip():
                out[mid] = label.strip()
    return out


def extract_agy_identity(runtime_record: Mapping[str, Any] | None) -> tuple[str, str, str, str]:
    """Return `(model_id, display_name, effort, source)` from agy runtime JSON."""
    if not isinstance(runtime_record, Mapping):
        return "", "", "", ""
    model = runtime_record.get("model")
    if not isinstance(model, Mapping):
        return "", "", "", ""
    mid = str(model.get("id") or "").strip()
    disp = str(model.get("display_name") or "").strip()
    effort = normalize_effort(model.get("effort"))
    if not mid and not disp:
        return "", "", effort, ""
    return mid, disp, effort, "agy_statusline"


def extract_claude_statusline_payload(
    payload: Mapping[str, Any] | None,
    *,
    home: Path | None = None,
) -> tuple[str, str, str, str]:
    """Extract `(model_id, display_name, effort, source)` from Claude statusLine JSON."""
    if not isinstance(payload, Mapping):
        return "", "", "", ""
    raw_model = payload.get("model")
    mid = ""
    disp = ""
    if isinstance(raw_model, Mapping):
        mid = str(raw_model.get("id") or "").strip()
        disp = str(raw_model.get("display_name") or "").strip()
    elif isinstance(raw_model, str):
        mid = raw_model.strip()

    effort = ""
    raw_effort = payload.get("effort")
    if isinstance(raw_effort, Mapping):
        effort = normalize_effort(raw_effort.get("level"))
    elif isinstance(raw_effort, str):
        effort = normalize_effort(raw_effort)
    if not effort:
        thinking = payload.get("thinking")
        if isinstance(thinking, Mapping) and thinking.get("enabled") is True:
            effort = "think"

    if mid and not disp and home is not None:
        disp = _load_claude_routing_labels(home).get(mid, "")
    if not mid and not disp:
        return "", "", effort, ""
    return mid, disp, effort, "claude_statusline"


def _parse_claude_transcript(path: Path) -> tuple[str, str, str]:
    model_id = ""
    effort = ""
    for line in reversed(_read_tail_lines(path, max_bytes=262144)):
        if not line or ("model" not in line and "effort" not in line):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if not model_id and obj.get("type") == "assistant":
            msg = obj.get("message")
            cand = obj.get("requestedModel") or (
                msg.get("model") if isinstance(msg, dict) else None
            )
            if isinstance(cand, str) and cand.strip() and cand.strip() not in {"<synthetic>", "unknown"}:
                model_id = cand.strip()
        if not effort and obj.get("type") == "user":
            content = (obj.get("message") or {}).get("content") if isinstance(obj.get("message"), dict) else ""
            if isinstance(content, str) and "<command-name>/effort</command-name>" in content:
                m = re.search(r"<command-args>\s*([a-zA-Z0-9_-]+)\s*</command-args>", content)
                if m:
                    effort = normalize_effort(m.group(1))
        if model_id and effort:
            break
    return model_id, "", effort


def extract_claude_argv(argv_text: str) -> tuple[str, str]:
    """Parse `--model` / `--effort` / `--settings` JSON from a live Claude process command line."""
    if not argv_text:
        return "", ""
    model = ""
    effort = ""
    m = re.search(r"(?:^|\s)--model(?:=|\s+)([^\s\"']+)", argv_text)
    if m:
        model = m.group(1).strip()
    e = re.search(r"(?:^|\s)--effort(?:=|\s+)([^\s\"']+)", argv_text)
    if e:
        effort = normalize_effort(e.group(1))
    if not model and "--settings " in argv_text:
        idx = argv_text.find("--settings ")
        tail = argv_text[idx + len("--settings "):].strip()
        if tail.startswith("{"):
            try:
                parsed = json.loads(tail)
                if isinstance(parsed, dict):
                    cand = parsed.get("model") or (parsed.get("env") or {}).get("ANTHROPIC_MODEL")
                    if isinstance(cand, str) and cand.strip():
                        model = cand.strip()
            except ValueError:
                pass
    return model, effort


def extract_claude_identity(
    *,
    payload: Mapping[str, Any] | None = None,
    transcript_path: str = "",
    process_args: str = "",
    home: Path | None = None,
) -> tuple[str, str, str, str]:
    if isinstance(payload, Mapping) and ("model" in payload or "effort" in payload):
        mid, disp, eff, src = extract_claude_statusline_payload(payload, home=home)
        if mid or disp:
            return mid, disp, eff, src

    labels = _load_claude_routing_labels(home) if home is not None else {}
    argv_model, argv_effort = extract_claude_argv(process_args)

    t_model = ""
    t_effort = ""
    t_path_str = transcript_path
    if not t_path_str and isinstance(payload, Mapping):
        raw_tp = payload.get("transcript_path")
        if isinstance(raw_tp, str):
            t_path_str = raw_tp
    if t_path_str:
        tp = Path(t_path_str).expanduser()
        if tp.is_file():
            t_model, _, t_effort = _cached_file_extract("claude_transcript", tp, _parse_claude_transcript)

    if t_model:
        return t_model, labels.get(t_model, ""), t_effort or argv_effort, "claude_transcript"
    if argv_model:
        return argv_model, labels.get(argv_model, ""), argv_effort, "claude_argv"
    return "", "", t_effort or argv_effort, ""


def _parse_codex_rollout(path: Path) -> tuple[str, str, str]:
    model_id = ""
    effort = ""
    for line in _iter_lines_reverse(path):
        if "thread_settings_applied" not in line and '"turn_context"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type")
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            continue
        if etype == "event_msg" and pl.get("type") == "thread_settings_applied":
            ts = pl.get("thread_settings")
            if isinstance(ts, dict):
                if not model_id and isinstance(ts.get("model"), str) and ts["model"].strip():
                    model_id = ts["model"].strip()
                if not effort and isinstance(ts.get("reasoning_effort"), str):
                    effort = normalize_effort(ts["reasoning_effort"])
        elif etype == "turn_context":
            if not model_id and isinstance(pl.get("model"), str) and pl["model"].strip():
                model_id = pl["model"].strip()
            if not effort:
                effort = normalize_effort(pl.get("effort") or pl.get("reasoning_effort"))
        if model_id and effort:
            break
    return model_id, "", effort


def extract_codex_argv(argv_text: str) -> tuple[str, str]:
    if not argv_text:
        return "", ""
    model = ""
    effort = ""
    m = re.search(r"(?:^|\s)(?:-m|--model)(?:=|\s+)([^\s\"']+)", argv_text)
    if m:
        model = m.group(1).strip()
    e = re.search(r"model_reasoning_effort\s*=\s*['\"]?([a-zA-Z0-9_-]+)['\"]?", argv_text)
    if e:
        effort = normalize_effort(e.group(1))
    return model, effort


def _parse_codex_config_toml(path: Path) -> tuple[str, str, str]:
    model = ""
    effort = ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", "", ""
    in_root = True
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_root = False
            continue
        if not in_root:
            continue
        if not model:
            m = re.match(r'^model\s*=\s*"([^"]+)"', stripped)
            if m:
                model = m.group(1).strip()
        if not effort:
            e = re.match(r'^model_reasoning_effort\s*=\s*"([^"]+)"', stripped)
            if e:
                effort = normalize_effort(e.group(1))
        if model and effort:
            break
    return model, "", effort


def extract_codex_identity(
    *,
    payload: Mapping[str, Any] | None = None,
    rollout_path: str = "",
    process_args: str = "",
    codex_home: str = "",
) -> tuple[str, str, str, str]:
    r_path = rollout_path
    if not r_path and isinstance(payload, Mapping):
        raw_tp = payload.get("transcript_path")
        if isinstance(raw_tp, str):
            r_path = raw_tp

    if r_path:
        rp = Path(r_path).expanduser()
        if rp.is_file():
            mid, _, eff = _cached_file_extract("codex_rollout", rp, _parse_codex_rollout)
            if mid:
                return mid, "", eff, "codex_rollout"

    if isinstance(payload, Mapping):
        p_model = str(payload.get("model") or "").strip()
        p_eff = normalize_effort(payload.get("effort") or payload.get("reasoning_effort"))
        if p_model:
            return p_model, "", p_eff, "codex_hook"

    argv_model, argv_effort = extract_codex_argv(process_args)
    if argv_model:
        return argv_model, "", argv_effort, "codex_argv"

    if codex_home:
        cfg = Path(codex_home).expanduser() / "config.toml"
        if cfg.is_file():
            c_model, _, c_eff = _cached_file_extract("codex_config", cfg, _parse_codex_config_toml)
            if c_model:
                return c_model, "", argv_effort or c_eff, "codex_config"
    return "", "", argv_effort, ""


def _parse_grok_summary(path: Path) -> tuple[str, str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", "", ""
    if not isinstance(data, dict):
        return "", "", ""
    mid = str(data.get("current_model_id") or data.get("model") or "").strip()
    eff = normalize_effort(data.get("reasoning_effort") or data.get("effort"))
    return mid, "", eff


def extract_grok_argv(argv_text: str) -> tuple[str, str]:
    if not argv_text:
        return "", ""
    model = ""
    effort = ""
    m = re.search(r"(?:^|\s)(?:-m|--model)(?:=|\s+)([^\s\"']+)", argv_text)
    if m:
        model = m.group(1).strip()
    e = re.search(r"(?:^|\s)(?:--reasoning-effort|--effort)(?:=|\s+)([^\s\"']+)", argv_text)
    if e:
        effort = normalize_effort(e.group(1))
    return model, effort


def extract_grok_identity(
    *,
    summary_path: str = "",
    process_args: str = "",
) -> tuple[str, str, str, str]:
    argv_model, argv_effort = extract_grok_argv(process_args)
    if summary_path:
        sp = Path(summary_path).expanduser()
        if sp.is_file():
            mid, _, eff = _cached_file_extract("grok_summary", sp, _parse_grok_summary)
            if mid:
                return mid, "", eff or argv_effort, "grok_summary"
    if argv_model:
        return argv_model, "", argv_effort, "grok_argv"
    return "", "", argv_effort, ""


def _parse_pi_session(path: Path) -> tuple[str, str, str]:
    model_id = ""
    effort = ""
    for line in _iter_lines_reverse(path):
        if "model_change" not in line and "thinking_level_change" not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type")
        if not model_id and etype == "model_change":
            cand = obj.get("modelId") or obj.get("model")
            if isinstance(cand, str) and cand.strip():
                model_id = cand.strip()
        elif not effort and etype == "thinking_level_change":
            effort = normalize_effort(obj.get("thinkingLevel"))
        if model_id and effort:
            return model_id, "", effort
    return model_id, "", effort


def extract_pi_identity(
    *,
    session_path: str = "",
    process_args: str = "",
) -> tuple[str, str, str, str]:
    if session_path:
        sp = Path(session_path).expanduser()
        if sp.is_file():
            mid, _, eff = _cached_file_extract("pi_session", sp, _parse_pi_session)
            if mid:
                return mid, "", eff, "pi_session"
    if process_args:
        m = re.search(r"(?:^|\s)(?:-m|--model)(?:=|\s+)([^\s\"']+)", process_args)
        e = re.search(r"(?:^|\s)--thinking(?:=|\s+)([^\s\"']+)", process_args)
        mid = m.group(1).strip() if m else ""
        eff = normalize_effort(e.group(1)) if e else ""
        if mid:
            return mid, "", eff, "pi_argv"
    return "", "", "", ""


def _parse_kimi_wire(path: Path) -> tuple[str, str, str]:
    model_id = ""
    effort = ""
    for line in _iter_lines_reverse(path):
        if "config.update" not in line and "profile.bind" not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type")
        if etype in {"config.update", "profile.bind"}:
            if not model_id:
                cand = (
                    obj.get("modelAlias")
                    or obj.get("model")
                    or ((obj.get("config") or {}).get("model") if isinstance(obj.get("config"), dict) else None)
                )
                if isinstance(cand, str) and cand.strip():
                    model_id = cand.strip()
            if not effort:
                eff_cand = (
                    obj.get("thinkingEffort")
                    or obj.get("effort")
                    or ((obj.get("config") or {}).get("thinkingEffort") if isinstance(obj.get("config"), dict) else None)
                )
                effort = normalize_effort(eff_cand)
        if model_id and effort:
            return model_id, "", effort
    return model_id, "", effort


def extract_kimi_identity(
    *,
    payload: Mapping[str, Any] | None = None,
    wire_path: str = "",
) -> tuple[str, str, str, str]:
    if isinstance(payload, Mapping):
        mid = str(payload.get("modelAlias") or payload.get("model") or "").strip()
        eff = normalize_effort(payload.get("thinkingEffort") or payload.get("effort"))
        if mid:
            return mid, "", eff, "kimi_hook"
    if wire_path:
        wp = Path(wire_path).expanduser()
        if wp.is_file():
            mid, _, eff = _cached_file_extract("kimi_wire", wp, _parse_kimi_wire)
            if mid:
                return mid, "", eff, "kimi_wire"
    return "", "", "", ""


def _parse_dsh_session_zstd(path: Path, *, include_provider: bool = False) -> tuple[str, str, str]:
    try:
        proc = subprocess.run(
            ["zstd", "-dc", str(path)],
            capture_output=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "", "", ""
    if proc.returncode != 0 or not proc.stdout:
        return "", "", ""
    provider = ""
    model_id = ""
    effort = ""
    for line in reversed(proc.stdout.decode("utf-8", errors="replace").splitlines()):
        if '"request/header"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        data = obj.get("data") if isinstance(obj, dict) else None
        header = data.get("header") if isinstance(data, dict) else None
        cfg = header.get("config") if isinstance(header, dict) else None
        if isinstance(cfg, dict):
            if include_provider and isinstance(cfg.get("provider"), str):
                provider = cfg["provider"].strip()
            cand = cfg.get("model")
            if isinstance(cand, str) and cand.strip():
                model_id = cand.strip()
            effort = normalize_effort(cfg.get("reasoningEffort") or cfg.get("effort"))
            if model_id:
                break
    return model_id, provider, effort


def extract_dsh_identity(
    *,
    runtime_record: Mapping[str, Any] | None = None,
    session_path: str = "",
    session_id: str = "",
) -> tuple[str, str, str, str]:
    if isinstance(runtime_record, Mapping):
        # Check top-level or roots[] model/effort pushed by aipane-activity.mjs
        mid = str(runtime_record.get("model") or "").strip()
        eff = normalize_effort(runtime_record.get("effort") or runtime_record.get("reasoning_effort"))
        if not mid and isinstance(runtime_record.get("roots"), list):
            roots = [r for r in runtime_record["roots"] if isinstance(r, Mapping)]
            # Prefer the root matching the TUI's active foreground session_id
            if session_id:
                for root in roots:
                    if str(root.get("id") or "") == session_id and root.get("model"):
                        mid = str(root.get("model") or "").strip()
                        eff = normalize_effort(root.get("effort") or root.get("reasoning_effort"))
                        break
            if not mid and not session_id:
                for root in roots:
                    if root.get("model"):
                        mid = str(root.get("model") or "").strip()
                        eff = eff or normalize_effort(root.get("effort") or root.get("reasoning_effort"))
                        break
        if mid:
            return mid, "", eff, "dsh_runtime"
    if session_path:
        sp = Path(session_path).expanduser()
        if sp.is_file():
            mid, _, eff = _cached_file_extract("dsh_session", sp, _parse_dsh_session_zstd)
            if mid:
                return mid, "", eff, "dsh_session"
    return "", "", "", ""


def _mcode_last_used_model(conn: sqlite3.Connection, session_id: str) -> str:
    try:
        row = conn.execute(
            "SELECT model FROM local_runtime_token_usage WHERE session_id = ? "
            "AND trim(model) <> '' ORDER BY ts DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return row[0].strip() if row and isinstance(row[0], str) else ""


def extract_mcode_identity(
    *,
    extra_data_json: str = "",
    db_path: Path | None = None,
    session_id: str = "",
    prefer_usage: bool = False,
) -> tuple[str, str, str, str]:
    if extra_data_json:
        try:
            extra = json.loads(extra_data_json)
        except ValueError:
            extra = None
        if isinstance(extra, dict):
            mid = str(extra.get("effectiveModel") or extra.get("model") or "").strip()
            eff = normalize_effort(
                extra.get("reasoningEffort") or extra.get("thinkingEffort") or extra.get("effort")
            )
            if mid:
                return mid, "", eff, "mcode_sqlite"
    if db_path is not None and session_id and db_path.is_file():
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
                # One-off --model overrides appear in token usage even when
                # the saved session still points to the native default.
                if prefer_usage and (used := _mcode_last_used_model(conn, session_id)):
                    return used, "", "", "mcode_token_usage"
                row = conn.execute(
                    "SELECT extra_data_json FROM local_runtime_sessions WHERE session_id = ? LIMIT 1",
                    (session_id,),
                ).fetchone()
                if row and isinstance(row[0], str) and row[0]:
                    mid, disp, eff, src = extract_mcode_identity(extra_data_json=row[0])
                    if mid:
                        return mid, disp, eff, src
                if not prefer_usage and (used := _mcode_last_used_model(conn, session_id)):
                    return used, "", "", "mcode_token_usage"
        except (sqlite3.Error, OSError):
            pass
    return "", "", "", ""


# ---------------------------------------------------------------------------
# Write-side window collision disambiguation
# ---------------------------------------------------------------------------


def _join_chip_suffix(base_short: str, suffix: str, limit: int = 9) -> str:
    clean_suf = _clean_ascii_short(suffix, max(1, min(4, limit - 3)))
    if not clean_suf:
        return _clean_ascii_short(base_short, limit)
    base_max = max(2, limit - len(clean_suf) - 1)
    base = _clean_ascii_short(base_short, base_max)
    return _clean_ascii_short(f"{base}-{clean_suf}" if base else clean_suf, limit)


def _provider_short_tag(prefixes: tuple[str, ...]) -> str:
    if not prefixes:
        return ""
    primary = prefixes[0]
    return _PROVIDER_SHORT_TAGS.get(primary, _clean_ascii_short(primary, 3))


def disambiguate_chips(
    identities: Mapping[str, PaneIdentity],
    pane_windows: Mapping[str, str],
) -> dict[str, PaneIdentity]:
    """Ensure two panes in the same window with DIFFERENT model_ids never share one chip."""
    by_win_chip: dict[tuple[str, str], list[str]] = {}
    win_other_chips: dict[str, dict[str, set[str]]] = {}
    for pid, ident in identities.items():
        if not ident.model_id or not ident.model_short:
            continue
        win = pane_windows.get(pid, "")
        by_win_chip.setdefault((win, ident.chip), []).append(pid)
        win_other_chips.setdefault(win, {}).setdefault(ident.chip, set()).add(ident.model_id.lower())

    result = dict(identities)
    for (win, orig_chip), pids in by_win_chip.items():
        distinct_models = {result[p].model_id.lower() for p in pids}
        if len(distinct_models) <= 1:
            continue

        prefixes_by_p: dict[str, tuple[str, ...]] = {}
        cleaned_ids: dict[str, str] = {}
        for p in pids:
            pfx, stripped = _split_provider_prefix(result[p].model_id)
            prefixes_by_p[p] = pfx
            cleaned_ids[p] = _DATE_SUFFIX_RE.sub("", stripped).lower()

        proposed: dict[str, str] = {p: _clean_ascii_short(result[p].model_short, 9) for p in pids}

        # Phase 1: Disambiguate distinct underlying model bodies via differing tokens.
        if len(set(cleaned_ids.values())) > 1:
            tokens_by_p = {
                p: [t for t in re.split(r"[^a-z0-9.]+", cid) if t]
                for p, cid in cleaned_ids.items()
            }
            common_tokens = set.intersection(*(set(ts) for ts in tokens_by_p.values())) if tokens_by_p else set()
            for p in pids:
                uniq = [t for t in tokens_by_p[p] if t not in common_tokens]
                if uniq:
                    suffix = _clean_ascii_short("".join(uniq[-2:]), 4)
                    if suffix:
                        proposed[p] = _join_chip_suffix(result[p].model_short, suffix, limit=9)
            # If two panes with DIFFERENT cleaned_ids still share a proposed short
            # (e.g. both had empty `uniq` or identical truncated suffixes), fall back
            # to trailing characters of each cleaned_id.
            by_short: dict[str, list[str]] = {}
            for p in pids:
                by_short.setdefault(proposed[p], []).append(p)
            for _sh, sub in by_short.items():
                if len({cleaned_ids[p] for p in sub}) > 1:
                    for p in sub:
                        suffix = _clean_ascii_short(cleaned_ids[p][-4:], 4)
                        if suffix:
                            proposed[p] = _join_chip_suffix(result[p].model_short, suffix, limit=9)

        # Phase 2: Disambiguate panes that differ only by provider/channel prefix.
        # Keep the bare/native model on its clean base chip and append a concise
        # channel tag (e.g. `-mm`, `-or`, `-mcn`) to prefixed siblings.
        by_short = {}
        for p in pids:
            by_short.setdefault(proposed[p], []).append(p)
        for _sh, sub in by_short.items():
            if len({result[p].model_id.lower() for p in sub}) <= 1:
                continue
            distinct_pfx = {prefixes_by_p[p] for p in sub}
            if len(distinct_pfx) <= 1:
                continue
            non_empty_pfx = sorted(pfx for pfx in distinct_pfx if pfx)
            tag_by_pfx = {pfx: _provider_short_tag(pfx) for pfx in non_empty_pfx}
            # Resolve nested/alias prefix tag collisions (e.g. `openrouter/` vs `openrouter/anthropic/`)
            tag_counts: dict[str, int] = {}
            for tag in tag_by_pfx.values():
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
            for pfx in non_empty_pfx:
                if tag_counts[tag_by_pfx[pfx]] > 1 and len(pfx) > 1:
                    alt_tag = _clean_ascii_short(
                        _provider_short_tag((pfx[0],))[:2] + _provider_short_tag((pfx[-1],))[:2],
                        4,
                    )
                    if alt_tag:
                        tag_by_pfx[pfx] = alt_tag
            for p in sub:
                pfx = prefixes_by_p[p]
                if not pfx:
                    continue
                tag = tag_by_pfx.get(pfx, "")
                if tag:
                    proposed[p] = _join_chip_suffix(proposed[p], tag, limit=9)

        # Phase 3: Deterministic safety net for any remaining collisions (e.g. models
        # differing only in date suffix, cross-subgroup truncation collisions, or a
        # chip already used by another model in the same window).
        external_chips = {
            chip
            for chip, models in win_other_chips.get(win, {}).items()
            if chip != orig_chip and not models.issubset(distinct_models)
        }
        raw_tokens_by_p = {
            p: [t for t in re.split(r"[^a-z0-9.]+", result[p].model_id.lower()) if t]
            for p in pids
        }
        by_chip_final: dict[str, list[str]] = {}
        for p in pids:
            by_chip_final.setdefault(format_chip(result[p].harness, proposed[p]), []).append(p)
        for chip_val, sub in by_chip_final.items():
            sub_models = sorted({result[p].model_id.lower() for p in sub})
            if len(sub_models) <= 1 and chip_val not in external_chips:
                continue
            common_raw = set.intersection(*(set(raw_tokens_by_p[p]) for p in sub)) if sub else set()
            for p in sub:
                uniq_raw = [t for t in raw_tokens_by_p[p] if t not in common_raw]
                if uniq_raw:
                    suffix = _clean_ascii_short("".join(uniq_raw[-2:]), 4)
                    if suffix:
                        cand = _join_chip_suffix(result[p].model_short, suffix, limit=9)
                        if format_chip(result[p].harness, cand) not in external_chips:
                            proposed[p] = cand

        # Re-check after raw-token pass; assign deterministic numeric tie-breakers if still colliding.
        by_chip_final = {}
        for p in pids:
            by_chip_final.setdefault(format_chip(result[p].harness, proposed[p]), []).append(p)
        claimed_chips = set(external_chips) | set(by_chip_final.keys())
        for chip_val, sub in by_chip_final.items():
            sub_models = sorted({result[p].model_id.lower() for p in sub})
            if len(sub_models) <= 1 and chip_val not in external_chips:
                continue
            for idx, mid_low in enumerate(sub_models, 1):
                if idx == 1 and chip_val not in external_chips:
                    continue
                target_pids = [p for p in sub if result[p].model_id.lower() == mid_low]
                base_p = target_pids[0]
                n = idx
                while True:
                    cand_short = _join_chip_suffix(proposed[base_p], str(n), limit=9)
                    cand_chip = format_chip(result[base_p].harness, cand_short)
                    if cand_chip not in claimed_chips:
                        claimed_chips.add(cand_chip)
                        for p in target_pids:
                            proposed[p] = cand_short
                        break
                    n += 1

        for p in pids:
            ident = result[p]
            alt_short = proposed[p]
            if alt_short and alt_short != ident.model_short:
                new_chip = format_chip(ident.harness, alt_short)
                result[p] = PaneIdentity(
                    harness=ident.harness,
                    harness_key=ident.harness_key,
                    harness_label=ident.harness_label,
                    owner=ident.owner,
                    chip=new_chip,
                    model_id=ident.model_id,
                    model_display=ident.model_display,
                    model_short=alt_short,
                    effort=ident.effort,
                    source=ident.source,
                    session_id=ident.session_id,
                    pane_id=ident.pane_id,
                    pane_tty=ident.pane_tty,
                    socket_path=ident.socket_path,
                    server_pid=ident.server_pid,
                    process_pid=ident.process_pid,
                    process_started_at=ident.process_started_at,
                    updated_at=ident.updated_at,
                    tone=ident.tone,
                )
            win_other_chips.setdefault(win, {}).setdefault(result[p].chip, set()).add(result[p].model_id.lower())
    return result


# ---------------------------------------------------------------------------
# Locking & Mode-2026-safe tmux projection writer
# ---------------------------------------------------------------------------


def _tmux_command(environment: Mapping[str, str] | None = None, socket_name: str | None = None) -> list[str]:
    env = environment if environment is not None else os.environ
    cmd = ["tmux"]
    if socket_name:
        cmd.extend(["-L", socket_name])
    else:
        tmux_env = env.get("TMUX", "")
        if tmux_env:
            sock = tmux_env.split(",", 1)[0]
            if sock:
                cmd.extend(["-S", sock])
    return cmd


@contextmanager
def _pane_identity_lock(
    lock_identity: str,
    pane_id: str,
    environment: Mapping[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> Iterator[bool]:
    env = environment if environment is not None else os.environ
    base = Path(env.get("XDG_STATE_HOME") or (Path(env.get("HOME", str(Path.home()))) / ".local/state"))
    lock_dir = base / "aipane" / "identity-locks"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest = hashlib.sha256(f"{lock_identity}:{pane_id}".encode("utf-8")).hexdigest()[:16]
        lock_path = lock_dir / f"{digest}.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield True
        return
    acquired = False
    try:
        if timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            acquired = True
        else:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.02, remaining))
        yield acquired
    finally:
        try:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


_REFRESH_CLIENTS_FORMAT = "#{L:refresh-client -S -t #{q:client_name};}"
_REFRESH_CLIENTS_CMD = shlex.join(("run-shell", "-C", _REFRESH_CLIENTS_FORMAT))


def _refresh_tmux_clients(
    environment: Mapping[str, str] | None = None,
    socket_name: str | None = None,
) -> None:
    """Best-effort status/border refresh; never raises or alters option write results."""
    try:
        subprocess.run(
            [*_tmux_command(environment, socket_name), "run-shell", "-C", _REFRESH_CLIENTS_FORMAT],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _read_tmux_pane_identity_state(
    pane_id: str,
    *,
    environment: Mapping[str, str] | None = None,
    socket_name: str | None = None,
) -> dict[str, str] | None:
    fmt = ACTIVITY_FIELD_SEPARATOR.join(
        (
            "#{pane_id}",
            "#{pane_current_command}",
            "#{pane_tty}",
            "#{socket_path}",
            "#{pid}",
            "#{pane_pid}",
            "#{pane_dead}",
            f"#{{{PANE_IDENTITY_OWNER_OPTION}}}",
            f"#{{{PANE_IDENTITY_CHIP_OPTION}}}",
            f"#{{{PANE_IDENTITY_TONE_OPTION}}}",
            f"#{{{PANE_IDENTITY_RECORD_OPTION}}}",
        )
    )
    cmd = [*_tmux_command(environment, socket_name), "display-message", "-p", "-t", pane_id, fmt]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    line = proc.stdout.rstrip("\n")
    fields = line.split(ACTIVITY_FIELD_SEPARATOR)
    if len(fields) == 11 and fields[0] == pane_id:
        ident_owner = fields[7]
        ident_chip = fields[8]
        ident_tone = fields[9]
        ident_record = fields[10]
    elif len(fields) == 10 and fields[0] == pane_id:
        ident_owner = fields[7]
        ident_chip = fields[8]
        ident_tone = ""
        ident_record = fields[9]
    else:
        return None
    return {
        "pane_id": fields[0],
        "current_command": fields[1],
        "pane_tty": fields[2],
        "socket_path": fields[3],
        "server_pid": fields[4],
        "pane_pid": fields[5],
        "pane_dead": fields[6],
        "ident_owner": ident_owner,
        "ident_chip": ident_chip,
        "ident_tone": ident_tone,
        "ident_record": ident_record,
    }


def _foreground_process_identity(pane_tty: str, pane_pid: str) -> tuple[int, str]:
    """Best-effort `(pid, started_at)` for ownership verification."""
    short_tty = pane_tty.removeprefix("/dev/") if pane_tty else ""
    if not short_tty:
        return (int(pane_pid) if pane_pid.isdigit() else 0), ""
    try:
        proc = subprocess.run(
            ["ps", "-t", short_tty, "-o", "pid=,stat=,lstart="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return (int(pane_pid) if pane_pid.isdigit() else 0), ""
    if proc.returncode != 0:
        return (int(pane_pid) if pane_pid.isdigit() else 0), ""
    best: tuple[int, str] | None = None
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid_i = int(parts[0])
        stat = parts[1]
        lstart = " ".join(parts[2].split())
        if "+" in stat:
            best = (pid_i, lstart)
            break
        if best is None:
            best = (pid_i, lstart)
    if best is not None:
        return best
    return (int(pane_pid) if pane_pid.isdigit() else 0), ""


_AUTHORITATIVE_EFFORT_SOURCES = frozenset(
    {"agy_statusline", "claude_statusline", "grok_summary", "codex_rollout", "pi_session", "kimi_wire"}
)


def publish_pane_identity(
    pane_id: str,
    *,
    harness: str,
    model_id: str = "",
    display_name: str = "",
    effort: str = "",
    source: str = "",
    session_id: str = "",
    environment: Mapping[str, str] | None = None,
    socket_name: str | None = None,
    refresh: bool = True,
    lock_timeout: float | None = None,
) -> bool:
    """Validate ownership and publish pane identity only when semantic state changed.

    Returns True iff tmux pane options were actually modified.
    """
    canon = canonical_harness(harness)
    if not pane_id or not canon:
        return False
    env = environment if environment is not None else os.environ
    pre = _read_tmux_pane_identity_state(pane_id, environment=env, socket_name=socket_name)
    if pre is None or pre["pane_dead"] == "1":
        return False
    if not command_compatible_with_harness(canon, pre["current_command"]):
        return False

    wrote = False
    visible_changed = False
    lock_key = f"{pre['socket_path']}:{pre['server_pid']}"
    with _pane_identity_lock(lock_key, pane_id, env, timeout=lock_timeout) as acquired:
        if not acquired:
            return False
        state = _read_tmux_pane_identity_state(pane_id, environment=env, socket_name=socket_name)
        if state is None or state["pane_dead"] == "1":
            return False
        if not command_compatible_with_harness(canon, state["current_command"]):
            return False

        existing = PaneIdentity.from_record_json(state["ident_record"])
        proc_pid, proc_started = _foreground_process_identity(state["pane_tty"], state["pane_pid"])

        # Preserve confirmed model/effort from same live process if caller only has partial update
        eff_model_id = model_id
        eff_disp = display_name
        eff_effort = effort
        eff_source = source
        eff_sid = session_id
        same_live_existing = (
            existing is not None
            and existing.harness == canon
            and (not eff_sid or not existing.session_id or existing.session_id == eff_sid)
            and existing.matches_pane(
                pane_id=pane_id,
                current_command=state["current_command"],
                socket_path=state["socket_path"],
                server_pid=state["server_pid"],
                pane_tty=state["pane_tty"],
                process_pid=proc_pid or None,
                process_started_at=proc_started or None,
            )
        )
        if same_live_existing and existing is not None:
            if not eff_model_id and existing.model_id:
                eff_model_id = existing.model_id
                eff_disp = eff_disp or existing.model_display
                eff_source = eff_source or existing.source
            if (
                not eff_effort
                and existing.effort
                and eff_source not in _AUTHORITATIVE_EFFORT_SOURCES
                and (not eff_model_id or eff_model_id == existing.model_id)
            ):
                eff_effort = existing.effort
            if not eff_sid and existing.session_id:
                eff_sid = existing.session_id

        desired = build_pane_identity(
            harness=canon,
            owner=state["current_command"],
            model_id=eff_model_id,
            display_name=eff_disp,
            effort=eff_effort,
            source=eff_source,
            session_id=eff_sid,
            pane_id=pane_id,
            pane_tty=state["pane_tty"],
            socket_path=state["socket_path"],
            server_pid=state["server_pid"],
            process_pid=proc_pid,
            process_started_at=proc_started,
        )
        if desired is None:
            return False

        # Preserve previously resolved brand tone when reusing the same opaque model_id
        if (
            same_live_existing
            and existing is not None
            and existing.model_id
            and existing.model_id == desired.model_id
            and desired.tone == NEUTRAL_TONE
            and existing.tone in TONE_CODES
        ):
            desired = PaneIdentity(**{**desired.__dict__, "tone": existing.tone})

        # Strict Mode 2026 diff-before-write guard: never write unchanged options!
        if (
            existing is not None
            and state["ident_owner"] == desired.owner
            and state["ident_chip"] == desired.chip
            and state["ident_tone"] == desired.tone
            and existing.semantic_key() == desired.semantic_key()
        ):
            return False

        cmds: list[str] = []
        if state["ident_owner"] != desired.owner:
            cmds.append(shlex.join(("set-option", "-pq", "-t", pane_id, PANE_IDENTITY_OWNER_OPTION, desired.owner)))
            visible_changed = True
        if state["ident_chip"] != desired.chip:
            cmds.append(shlex.join(("set-option", "-pq", "-t", pane_id, PANE_IDENTITY_CHIP_OPTION, desired.chip)))
            visible_changed = True
        if state["ident_tone"] != desired.tone:
            cmds.append(shlex.join(("set-option", "-pq", "-t", pane_id, PANE_IDENTITY_TONE_OPTION, desired.tone)))
            visible_changed = True
        cmds.append(
            shlex.join(("set-option", "-pq", "-t", pane_id, PANE_IDENTITY_RECORD_OPTION, desired.to_record_json()))
        )
        try:
            proc = subprocess.run(
                [*_tmux_command(env, socket_name), "source-file", "-"],
                input="\n".join(cmds) + "\n",
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            wrote = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    if wrote and visible_changed and refresh:
        _refresh_tmux_clients(env, socket_name)
    return wrote


def clear_pane_identity(
    pane_id: str,
    *,
    environment: Mapping[str, str] | None = None,
    socket_name: str | None = None,
    refresh: bool = True,
) -> bool:
    """Clear identity options on `pane_id` only if any are currently set."""
    if not pane_id:
        return False
    env = environment if environment is not None else os.environ
    state = _read_tmux_pane_identity_state(pane_id, environment=env, socket_name=socket_name)
    if state is None:
        return False
    if not (state["ident_owner"] or state["ident_chip"] or state["ident_tone"] or state["ident_record"]):
        return False
    visible_changed = bool(state["ident_owner"] or state["ident_chip"] or state["ident_tone"])
    cmds = [
        shlex.join(("set-option", "-pq", "-u", "-t", pane_id, opt))
        for opt in IDENTITY_OPTIONS
    ]
    try:
        proc = subprocess.run(
            [*_tmux_command(env, socket_name), "source-file", "-"],
            input="\n".join(cmds) + "\n",
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        wrote = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    if wrote and visible_changed and refresh:
        _refresh_tmux_clients(env, socket_name)
    return wrote
