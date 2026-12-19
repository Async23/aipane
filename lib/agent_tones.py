"""Agent brand tone classification and OKLab breathing ramp derivation.

Zero heavy dependencies: uses Python stdlib (`functools`, `math`, `re`) only.
Must never import `sqlite3`, `subprocess`, `agent_identity`, or `agent_activity`
so statusline rendering stays fast and detector-free.
"""

from __future__ import annotations

from functools import lru_cache
import math
import re
from typing import Mapping

TONE_CODES: tuple[str, ...] = ("c", "x", "a", "g", "k", "q", "m", "d")
NEUTRAL_TONE: str = "n"
VALID_TONES: frozenset[str] = frozenset((*TONE_CODES, NEUTRAL_TONE))

TONE_NAMES: dict[str, str] = {
    "c": "claude",
    "x": "openai",
    "a": "gemini",
    "g": "grok",
    "k": "kimi",
    "q": "qwen",
    "m": "minimax",
    "d": "deepseek",
    "n": "neutral",
}

_TONE_ALIASES: dict[str, str] = {
    **{code: code for code in VALID_TONES},
    **{name: code for code, name in TONE_NAMES.items()},
}

THEME_BACKGROUNDS: dict[str, str] = {
    "light": "FAF4ED",
    "dark": "1F1F28",
}

# Default (light_hex, dark_hex) anchors without leading '#'
DEFAULT_TONE_ANCHORS: dict[str, tuple[str, str]] = {
    "c": ("9E561B", "E89A60"),
    "g": ("846B12", "DFC163"),
    "x": ("2D7743", "7AC986"),
    "k": ("0E777A", "59CCC8"),
    "a": ("1A6BA8", "65B4F0"),
    "d": ("4B59A8", "8E9BF0"),
    "q": ("7450A8", "B995F0"),
    "m": ("99488C", "DE8BCE"),
}

_HEX6_RE = re.compile(r"^[0-9A-Fa-f]{6}$")

_EMPTY_MODELS = frozenset({"", "unknown", "<synthetic>", "default", "auto"})

# Known router/proxy and official brand path prefixes (slash or router-dash delimited).
# Unknown organization prefixes (e.g. `LLM360/`, `IFM/`) are intentionally preserved
# so third-party models sharing short names like `K2` are never misclassified.
# Shared as the single source of truth with `lib/agent_identity.py`.
PROVIDER_PREFIXES: tuple[str, ...] = (
    "openrouter/",
    "gcp/",
    "vertex/",
    "bedrock/",
    "aiproxy/",
    "anthropic/",
    "openai/",
    "google/",
    "xai/",
    "minimax-mplan/",
    "minimax-cn/",
    "minimax/",
    "minimaxai/",
    "mplan/",
    "kimi-code/",
    "moonshot/",
    "moonshotai/",
    "deepseek-official/",
    "deepseek-api/",
    "deepseek/",
    "deepseek-ai/",
    "qwen/",
    "alibaba/",
    "dashscope/",
    "bailian-token-plan/",
    "bailian/",
    "zhipu/",
    "zhipuai/",
    "zai/",
    "thudm/",
    "xiaomi/",
    "ollama/",
    "cursor-bridge/",
    "cx/",
    "cu/",
    "router-codex-",
    "router-cursor-",
    "router-",
)
_PROVIDER_PREFIXES = PROVIDER_PREFIXES

# AWS Bedrock model ID prefixes: optional cross-region prefix + explicit publisher namespace
_BEDROCK_PREFIX_RE = re.compile(
    r"^(?:(?:us|eu|ap|au|ca|jp|global)\.)?(anthropic|openai|google|deepseek|qwen|moonshot|minimax|xai)\.",
    re.IGNORECASE,
)

_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$")
_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|med|high|xhigh|max|ultra|minimal|min|think|auto|off)$")
_ORCH_PAREN_TIER_RE = re.compile(
    r"^orchestrator\s*\(\s*(neon|argon|carbon|hydrogen|helium)\s*\)"
    r"(?:\s*\(\s*(?:low|medium|med|high|xhigh|max|ultra|minimal|min|think|auto|off)\s*\))*$",
    re.IGNORECASE,
)

# Model-family classifiers (order matters only for non-overlapping rules)
_MODEL_TONE_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "a",
        (
            re.compile(r"^gemini(?:$|[-\d.])"),
            re.compile(r"^(?:\d+(?:\.\d+)?-)?(?:neon|argon|carbon|hydrogen|helium)(?:$|[-\d.])"),
            re.compile(r"^orchestrator-(?:neon|argon|carbon|hydrogen|helium)$"),
        ),
    ),
    (
        "x",
        (
            re.compile(r"^gpt(?:$|[-\d.])"),
            re.compile(r"^o[134](?:$|[.\-])"),
            re.compile(r"^codex(?:$|[-\d.])"),
            re.compile(r"^(?:\d+(?:\.\d+)?-)?(?:astra|sol|luna|terra)(?:$|[-\d.])"),
        ),
    ),
    (
        "q",
        (
            re.compile(r"^(?:qwen|qwq)"),
        ),
    ),
    (
        "k",
        (
            re.compile(r"^(?:kimi|moonshot)"),
            re.compile(r"^k[23](?:\.\d+)?(?:hs|(?:-(?:pro|hs|highspeed|turbo|thinking|preview|instruct|\d{4}))*)$"),
        ),
    ),
    (
        "g",
        (
            re.compile(r"^grok(?:$|[-\d.])"),
        ),
    ),
    (
        "c",
        (
            re.compile(r"^(?:claude|opus|sonnet|haiku|fable)(?:$|[-\d.])"),
        ),
    ),
    (
        "d",
        (
            re.compile(r"^(?:deepseek|ds-)"),
        ),
    ),
    (
        "m",
        (
            re.compile(r"^minimax(?:$|[-\d.]|m\d)"),
            re.compile(r"^abab(?:$|[-\d.])"),
            re.compile(r"^m[234](?:\.\d+)?(?:hs|(?:-(?:pro|hs|highspeed|her|lightning|preview|turbo|chat|text))*)$"),
        ),
    ),
    (
        NEUTRAL_TONE,
        (
            re.compile(r"^(?:glm|mimo)(?:$|[-\d.]|v\d)"),
        ),
    ),
)

# Harness-specific native shorthand model aliases (without the brand prefix),
# used only on the corresponding single-brand native CLI so explicit out-of-table
# models like `llama3.3:70b` or `mistral-large` still classify as neutral `n`.
_HARNESS_NATIVE_SHORT_RULES: dict[str, tuple[re.Pattern[str], ...]] = {
    "a": (
        re.compile(r"^(?:hydro|(?:\d+(?:\.\d+)?-)?(?:pro|flash|ultra|flash-lite)(?:-\d+(?:\.\d+)?)?)$"),
        re.compile(r"^orchestrator(?:-(?:neon|argon|carbon|hydrogen|helium))?$"),
    ),
    "x": (
        re.compile(r"^\d+(?:\.\d+)?(?:[mn]|-(?:mini|nano|turbo|codex|pro|spark|instant))*$"),
    ),
    "g": (
        re.compile(
            r"^(?:\d+(?:\.\d+)?(?:f|-(?:fast|mini|build|pro|heavy|code|beta|reasoning|thinking))*|code-fast(?:-\d+)?|beta)$"
        ),
    ),
    "k": (
        re.compile(r"^(?:kimi-)?(?:for-)?coding$"),
    ),
    "m": (
        re.compile(r"^m\d+(?:\.\d+)?(?:hs|(?:-(?:pro|hs|highspeed|her|lightning|preview|turbo|chat|text))*)$"),
    ),
    "d": (
        re.compile(r"^(?:flash|chat|reasoner|coder|r[12]|v\d+(?:\.\d+)?)(?:$|[-\d.]|pro$|flash$)"),
    ),
}

# Single-brand native CLI fallbacks ONLY when model is missing or a placeholder.
# Multi-model routers (`claude`/`c`, `pi`/`p`) always fall back to `n`.
_HARNESS_FALLBACK_TONES: dict[str, str] = {
    "antigravity": "a",
    "a": "a",
    "agy": "a",
    "codex": "x",
    "x": "x",
    "grok": "g",
    "g": "g",
    "kimi": "k",
    "k": "k",
    "kimi-code": "k",
    "mcode": "m",
    "m": "m",
    "minimax": "m",
    "minimax-code": "m",
    "dsh": "d",
    "d": "d",
    "dsh-tui": "d",
}


def canonical_tone_code(raw: str) -> str:
    """Return canonical single-char tone code (`c/x/a/g/k/q/m/d/n`) or `""`."""
    if not isinstance(raw, str):
        return ""
    return _TONE_ALIASES.get(raw.strip().lower(), "")


def tone_name(raw: str) -> str:
    """Return brand name for a tone code/alias, or `""` if invalid."""
    code = canonical_tone_code(raw)
    return TONE_NAMES.get(code, "")


def normalize_hex_color(raw: str) -> str:
    """Normalize a 6-digit hex color (with or without leading `#`) to uppercase, or `""`."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:]
    if _HEX6_RE.fullmatch(cleaned):
        return cleaned.upper()
    return ""


_SPEC_ENTRY_SPLIT_RE = re.compile(r",(?=\s*[A-Za-z][A-Za-z0-9_-]*\s*:)")


def _strip_provider_prefix(raw: str) -> tuple[str, str]:
    """Strip known router/proxy and Bedrock prefixes, returning `(stripped, bedrock_publisher)`."""
    text = raw.strip()
    bedrock_pub = ""
    changed = True
    while changed:
        changed = False
        low = text.lower()
        for prefix in _PROVIDER_PREFIXES:
            if low.startswith(prefix):
                text = text[len(prefix):].strip()
                changed = True
                break
        if changed:
            continue
        bm = _BEDROCK_PREFIX_RE.match(text)
        if bm:
            bedrock_pub = bm.group(1).lower()
            text = text[bm.end():].strip()
            changed = True
    return text.strip(), bedrock_pub


def _normalize_model_token(raw: str) -> tuple[str, str]:
    if not isinstance(raw, str):
        return "", ""
    text = raw.strip()
    if not text or text.lower() in _EMPTY_MODELS:
        return "", ""
    # Strip display-only provider suffixes (" · OpenRouter") and bracketed/parenthesized tags ("(XHigh)", "[1m]"),
    # preserving Gemini Orchestrator tier in parentheses (e.g. "Orchestrator (Neon)") before generic stripping.
    text = text.split("·", 1)[0].strip()
    text = re.sub(r"\s*\[[^\]]*\]\s*", " ", text).strip()
    pre_paren, pre_bedrock = _strip_provider_prefix(text)
    om = _ORCH_PAREN_TIER_RE.match(pre_paren)
    if om:
        return f"orchestrator-{om.group(1).lower()}", pre_bedrock
    text = re.sub(r"\s*\([^)]*\)\s*", " ", text).strip()
    if not text or text.lower() in _EMPTY_MODELS:
        return "", ""
    text, bedrock_pub = _strip_provider_prefix(text)
    if ":" in text:
        head, _, _ = text.partition(":")
        if head.strip():
            text = head.strip()
    norm = re.sub(r"[\s_]+", "-", text.lower()).strip("-")
    if not norm or norm in _EMPTY_MODELS:
        return "", ""
    # Strip trailing date and effort tags repeatedly
    while True:
        updated = _DATE_SUFFIX_RE.sub("", norm)
        updated = _EFFORT_SUFFIX_RE.sub("", updated)
        if updated == norm or not updated:
            break
        norm = updated
    return norm, bedrock_pub


def _classify_normalized_token(norm: str, bedrock_pub: str = "") -> str | None:
    # An unstripped `/` indicates an unknown provider/organization namespace (e.g.
    # `LLM360/K2-Think-V2` or `minimax-us/deepseek-flash`): never match brand rules
    # against the namespace prefix itself.
    if not norm or "/" in norm:
        return None
    for code, patterns in _MODEL_TONE_RULES:
        for pat in patterns:
            if pat.match(norm):
                return code
    if bedrock_pub == "deepseek" and re.match(r"^(?:r[12]|v\d+)(?:$|[-\d.])", norm):
        return "d"
    return None


def resolve_agent_tone(harness: str, model_id: str = "", display_name: str = "") -> str:
    """Resolve canonical agent brand tone code (`c/x/a/g/k/q/m/d/n`).

    Three-way classification:
    1. Missing/placeholder model (`""`/`unknown`/`<synthetic>`/`default`/`auto`):
       single-brand native CLIs fall back to their native brand, while multi-model
       routers (`claude`, `pi`) return `n`.
    2. Recognized brand model family (global rules) or single-brand CLI native
       shorthand (e.g. `dsh/flash`, `grok/4.7`): returns that brand tone.
       Explicit non-brand models (`glm*`, `mimo*`) return `n`.
    3. Explicit out-of-table model (e.g. `llama3.3:70b`, `mistral-large`):
       returns `n` regardless of harness.
    """
    norm_harness = harness.strip().lower() if isinstance(harness, str) else ""
    canonical_fallback = _HARNESS_FALLBACK_TONES.get(norm_harness, NEUTRAL_TONE)

    norm_id, pub_id = _normalize_model_token(model_id)
    norm_disp, pub_disp = _normalize_model_token(display_name)

    if not norm_id and not norm_disp:
        return canonical_fallback

    if norm_id:
        hit = _classify_normalized_token(norm_id, pub_id)
        if hit is not None:
            return hit
    if norm_disp:
        hit = _classify_normalized_token(norm_disp, pub_disp)
        if hit is not None:
            return hit

    if canonical_fallback != NEUTRAL_TONE:
        native_patterns = _HARNESS_NATIVE_SHORT_RULES.get(canonical_fallback, ())
        for tok in (norm_id, norm_disp):
            if tok and any(pat.match(tok) for pat in native_patterns):
                return canonical_fallback

    return NEUTRAL_TONE


def parse_tone_anchors_spec(raw: str) -> dict[str, tuple[str, str]]:
    """Parse `c:9E561B/E89A60,q:7450A8/B995F0,...` over `DEFAULT_TONE_ANCHORS`.

    Ignores empty items, unknown tone codes, and malformed hex values (falling
    back each invalid side independently to defaults). Accepts hex colors with
    or without a leading `#`.
    """
    anchors: dict[str, tuple[str, str]] = dict(DEFAULT_TONE_ANCHORS)
    if not isinstance(raw, str) or not raw.strip():
        return anchors
    for entry in _SPEC_ENTRY_SPLIT_RE.split(raw):
        item = entry.strip().rstrip(",").strip()
        if not item:
            continue
        code_raw, sep, pair_raw = item.partition(":")
        if not sep:
            continue
        code = canonical_tone_code(code_raw)
        if code not in anchors:
            continue
        light_raw, sep2, dark_raw = pair_raw.partition("/")
        if not sep2:
            continue
        cur_light, cur_dark = anchors[code]
        light_hex = normalize_hex_color(light_raw) or cur_light
        dark_hex = normalize_hex_color(dark_raw) or cur_dark
        anchors[code] = (light_hex, dark_hex)
    return anchors


def tone_anchor_for_scheme(
    tone: str,
    scheme: str,
    anchors: Mapping[str, tuple[str, str]] | None = None,
) -> str:
    """Return the 6-digit uppercase anchor hex for `(tone, scheme)`, or `""` for neutral."""
    code = canonical_tone_code(tone)
    if not code or code == NEUTRAL_TONE:
        return ""
    table = DEFAULT_TONE_ANCHORS if anchors is None else anchors
    pair = table.get(code) or DEFAULT_TONE_ANCHORS.get(code)
    if not pair:
        return ""
    idx = 1 if (scheme or "").strip().lower() == "dark" else 0
    return normalize_hex_color(pair[idx])


def _hex_to_srgb(hex_color: str) -> tuple[float, float, float]:
    clean = normalize_hex_color(hex_color)
    if not clean:
        raise ValueError(f"invalid hex color: {hex_color!r}")
    return (
        int(clean[0:2], 16) / 255.0,
        int(clean[2:4], 16) / 255.0,
        int(clean[4:6], 16) / 255.0,
    )


def _srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(channel: float) -> float:
    if channel <= 0.0:
        return 0.0
    if channel >= 1.0:
        return 1.0
    return 12.92 * channel if channel <= 0.0031308 else 1.055 * (channel ** (1.0 / 2.4)) - 0.055


def _cbrt(value: float) -> float:
    return math.copysign(abs(value) ** (1.0 / 3.0), value)


def hex_to_oklab(hex_color: str) -> tuple[float, float, float]:
    """Convert sRGB hex color to OKLab `(L, a, b)`."""
    r, g, b = (_srgb_to_linear(c) for c in _hex_to_srgb(hex_color))
    l_ = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_ = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_ = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_c = _cbrt(l_)
    m_c = _cbrt(m_)
    s_c = _cbrt(s_)
    L = 0.2104542553 * l_c + 0.7936177850 * m_c - 0.0040720468 * s_c
    a = 1.9779984951 * l_c - 2.4285922050 * m_c + 0.4505937099 * s_c
    b_ = 0.0259040371 * l_c + 0.7827717662 * m_c - 0.8086757660 * s_c
    return (L, a, b_)


def _oklab_to_linear_srgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    l_c = L + 0.3963377774 * a + 0.2158037573 * b
    m_c = L - 0.1055613458 * a - 0.0638541728 * b
    s_c = L - 0.0894841775 * a - 1.2914855480 * b
    l_ = l_c * l_c * l_c
    m_ = m_c * m_c * m_c
    s_ = s_c * s_c * s_c
    r = +4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_
    g = -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_
    b_ = -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_
    return (r, g, b_)


def oklab_to_hex(L: float, a: float, b: float) -> str:
    """Convert OKLab `(L, a, b)` to 6-digit uppercase sRGB hex via constant-hue chroma clipping."""
    clamped_L = max(0.0, min(1.0, L))
    rgb = _oklab_to_linear_srgb(clamped_L, a, b)
    if min(rgb) < -1e-7 or max(rgb) > 1.0 + 1e-7:
        lo, hi = 0.0, 1.0
        for _ in range(32):
            mid = 0.5 * (lo + hi)
            cand = _oklab_to_linear_srgb(clamped_L, a * mid, b * mid)
            if min(cand) >= 0.0 and max(cand) <= 1.0:
                lo = mid
            else:
                hi = mid
        rgb = _oklab_to_linear_srgb(clamped_L, a * lo, b * lo)
    return "".join(f"{int(round(_linear_to_srgb(c) * 255.0)):02X}" for c in rgb)


@lru_cache(maxsize=256)
def derive_oklab_ramp(anchor_hex: str, scheme: str) -> tuple[str, ...]:
    """Derive a 13-step OKLab breathing ramp from theme background to `anchor_hex`.

    Level 12 is always exact `anchor_hex`. When 8-bit quantization or gamut
    clipping causes duplicate stops or a contrast reversal on extreme custom
    anchors (e.g. `#000000` on light or `#0000FF` on dark), selects 12 strictly
    increasing-contrast stops along a finely sampled OKLab curve before the
    peak, gracefully degrading when fewer than 12 distinct levels exist between
    background and anchor.
    """
    scheme_norm = (scheme or "").strip().lower()
    if scheme_norm not in THEME_BACKGROUNDS:
        raise ValueError(f"unsupported scheme: {scheme!r}")
    clean_anchor = normalize_hex_color(anchor_hex)
    if not clean_anchor:
        raise ValueError(f"invalid anchor hex: {anchor_hex!r}")

    bg_hex = THEME_BACKGROUNDS[scheme_norm]
    t0_l = 0.36
    t0_c = 0.42 if scheme_norm == "light" else 0.44

    Ls, as_, bs = hex_to_oklab(bg_hex)
    Lp, ap, bp = hex_to_oklab(clean_anchor)

    def _eval_curve(start_l: float, start_c: float, frac: float) -> str:
        tl = start_l + (1.0 - start_l) * frac
        tc = start_c + (1.0 - start_c) * (frac ** 0.85)
        L = Ls + tl * (Lp - Ls)
        a = as_ + tc * (ap - as_)
        b = bs + tc * (bp - bs)
        return oklab_to_hex(L, a, b)

    # Fast path: canonical 13 stops (preserves exact output for all 8 default anchors)
    steps = [_eval_curve(t0_l, t0_c, i / 12.0) for i in range(12)]
    steps.append(clean_anchor)
    contrasts = [contrast_ratio(stop, bg_hex) for stop in steps]
    if len(set(steps)) == 13 and all(contrasts[i] < contrasts[i + 1] for i in range(12)):
        return tuple(steps)

    peak_cr = contrasts[-1]

    def _sample_monotonic(start_l: float, start_c: float, samples: int = 512) -> list[tuple[float, str]]:
        out: list[tuple[float, str]] = []
        for k in range(samples):
            hx = _eval_curve(start_l, start_c, k / samples)
            if hx == clean_anchor:
                continue
            cr = contrast_ratio(hx, bg_hex)
            if cr >= peak_cr - 1e-12:
                continue
            if not out or cr > out[-1][0] + 1e-12:
                out.append((cr, hx))
        return out

    candidates = _sample_monotonic(t0_l, t0_c, 512)
    if len(candidates) < 12:
        candidates = _sample_monotonic(0.0, 0.0, 512)

    if len(candidates) >= 12:
        m = len(candidates)
        chosen = [candidates[round(i * (m - 1) / 11)][1] for i in range(12)]
        chosen.append(clean_anchor)
        return tuple(chosen)

    if not candidates:
        return (clean_anchor,) * 13

    m = len(candidates)
    chosen = [candidates[min(m - 1, (i * m) // 12)][1] for i in range(12)]
    chosen.append(clean_anchor)
    return tuple(chosen)


def relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.1 relative luminance for an sRGB hex color."""
    r, g, b = (_srgb_to_linear(c) for c in _hex_to_srgb(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(hex_a: str, hex_b: str) -> float:
    """Compute WCAG 2.1 contrast ratio (>= 1.0) between two sRGB hex colors."""
    la = relative_luminance(hex_a)
    lb = relative_luminance(hex_b)
    hi, lo = (la, lb) if la >= lb else (lb, la)
    return (hi + 0.05) / (lo + 0.05)


def oklab_hue_degrees(hex_color: str) -> float:
    """Return OKLab hue angle in degrees `[0, 360)`."""
    _, a, b = hex_to_oklab(hex_color)
    return math.degrees(math.atan2(b, a)) % 360.0


def hue_angular_distance(deg_a: float, deg_b: float) -> float:
    """Return shortest angular distance in degrees `[0, 180]` between two hues."""
    diff = abs(deg_a - deg_b) % 360.0
    return min(diff, 360.0 - diff)
