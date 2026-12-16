"""Read-only, path-preserving inventory for the two aipane skill workflows."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

try:
    import yaml
except ModuleNotFoundError:
    raise SystemExit("缺少 PyYAML 6，请在运行脚本的 Python 环境中安装 PyYAML") from None


LABELS = {
    "c": "Claude Code",
    "x": "Codex",
    "d": "dsh-TUI",
    "g": "Grok",
    "p": "Pi",
    "k": "Kimi Code",
    "a": "Antigravity",
    "m": "MiniMax Code",
}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# Recursive search below an existing SKILL.md is different from discovering a
# skill in an otherwise empty grouping directory.
NESTED = {"x", "g"}
SKIP = {".git", "__pycache__", "node_modules", ".venv"}


def live_agents() -> dict[str, str]:
    """Only the help command runs. Never evaluate the launch strings."""
    command = ["ai", "--help"] if shutil.which("ai") else ["zsh", "-ic", "ai --help"]
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False
    )
    header = re.search(r"^Tools:[ \t]*\n", result.stdout, re.MULTILINE)
    if result.returncode or not header:
        raise ValueError("无法读取 ai --help 的 Tools 段")
    agents = {}
    for line in result.stdout[header.end() :].splitlines():
        if not line.strip() or not line[0].isspace():
            break
        match = re.fullmatch(r"\s+([a-z0-9])\s+(.+?)\s+\((.+)\)\s*", line)
        if not match or match[1] in agents:
            raise ValueError("ai --help 中的工具定义异常，请核对 Tools 段")
        key, label, launch = match.groups()
        if LABELS.get(key) != label:
            raise ValueError(f"未适配的 agent {key}，请核对发现规则")
        if re.search(
            r"(?:^|\s)--(?:no-skills|skills?-dir|disable-slash-commands|bare|agent-dir)(?:=|\s|$)", launch
        ):
            raise ValueError(f"{key} 启动参数改变了技能范围，请单独核对")
        agents[key] = label
    if not agents:
        raise ValueError("ai --help 未列出 agent")
    return agents


def read_config(path: Path) -> dict:
    try:
        data = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        if path.suffix == ".toml":
            value = tomllib.loads(data)
        elif path.suffix in {".yaml", ".yml"}:
            value = yaml.safe_load(data) or {}
        else:
            value = json.loads(data)
    except (ValueError, yaml.YAMLError):
        raise ValueError(f"配置无法解析 {path.name}") from None
    if not isinstance(value, dict):
        raise TypeError(f"配置格式异常 {path.name}")
    return value


def metadata(raw: bytes) -> dict:
    """Read frontmatter only. Never run scripts or interpret instructions."""
    if len(raw) > 2_000_000:
        raise ValueError("SKILL.md 过大，无法核对")
    head = re.match(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", raw.decode("utf-8-sig"), re.MULTILINE | re.DOTALL)
    if not head:
        raise ValueError("缺少 YAML frontmatter")
    try:
        data = yaml.safe_load(head[1])
    except yaml.YAMLError:
        raise ValueError("YAML frontmatter 无效") from None
    if not isinstance(data, dict) or any(
        not isinstance(data.get(k), str) or not data[k].strip() for k in ("name", "description")
    ):
        raise ValueError("缺少 name 或 description")
    return data


@dataclass(frozen=True)
class Entry:
    name: str
    path: Path  # logical folder, before following links
    digest: str
    manual: bool
    implicit_off: bool
    hidden_command: bool
    parent: str | None = None  # nearest containing skill, never a separate install


@dataclass
class View:
    label: str
    root: Path
    roots: list[Path]
    disabled: set[str] = field(default_factory=set)
    blocked: set[Path] = field(default_factory=set)
    codex_rules: list[tuple[str | Path, bool]] = field(default_factory=list)
    plugins: dict[str, Path] = field(default_factory=dict)
    plugin_entries: dict[str, dict] = field(default_factory=dict)
    claude_compat: bool = True
    plugin_candidates: list[dict] = field(default_factory=list)
    builtin: list[Path] = field(default_factory=list)
    active: dict[str, Entry] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)
    unsupported: dict[str, str] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    qualified: dict[str, str] = field(default_factory=dict)
    invocable_as: dict[str, str] = field(default_factory=dict)
    bundled: list[str] = field(default_factory=list)

    def reason(self, name: str, folder: Path) -> str | None:
        file = folder / "SKILL.md"
        if self.codex_rules:
            # A later name selector can override a path selector and vice versa.
            real = file.resolve()
            for selector, enabled in reversed(self.codex_rules):
                if selector == name:
                    return None if enabled else "disabled-name"
                if selector == real:
                    return None if enabled else "disabled-path"
        if name in self.disabled:
            return "disabled-name"
        if file in self.blocked or file.resolve() in self.blocked:
            return "disabled-path"
        if any(p in self.blocked for p in (*file.parents, *file.resolve().parents)):
            return "ignored-directory"
        return None


def expand(value: str, base: Path) -> Path:
    return Path(os.path.abspath(base / Path(value).expanduser()))


def minimax_cache(base: Path) -> list[dict]:
    """Cache entries are not evidence that the plugin is enabled."""
    items = []
    for manifest in sorted((base / "v2/plugin-cache").glob("*/*/.minimax-plugin/plugin.json")):
        data = read_config(manifest)
        plugin, market = data.get("name"), manifest.parents[2].name
        if not isinstance(plugin, str) or not NAME.fullmatch(plugin):
            continue
        names = []
        for file in data.get("skills", []):
            if isinstance(file, str) and re.fullmatch(r"skills/[a-z0-9-]+/SKILL\.md", file):
                names.append(f"{plugin}:{Path(file).parent.name}")
        if names:
            items.append({"id": f"{plugin}@{market}", "version": data.get("version"), "commands": names})
    return items


def claude_plugins(base: Path, overrides: dict | None = None) -> dict[str, Path]:
    """Grok also sees the Claude plugin registry, independently of its skills compatibility switch."""
    enabled = read_config(base / "settings.json").get("enabledPlugins", {})
    plugins = read_config(base / "plugins/installed_plugins.json").get("plugins", {})
    policy = overrides or {}
    result = {}
    for key, installs in plugins.items():
        selectors = {key, key.split("@")[0]}
        if selectors.intersection(policy.get("disabled", [])):
            continue
        if enabled.get(key) is not True and not selectors.intersection(policy.get("enabled", [])):
            continue
        for install in installs:
            if install.get("scope") == "user" and install.get("installPath"):
                result[key] = Path(install["installPath"]) / "skills"
    return result


def agent_views(agents: dict[str, str], home: Path, workspace: Path | None = None) -> dict[str, View]:
    hub = home / ".agents/skills"
    claude = expand(os.getenv("CLAUDE_CONFIG_DIR") or ".claude", home)
    codex = expand(os.getenv("CODEX_HOME") or ".codex", home)
    pi = expand(os.getenv("PI_CODING_AGENT_DIR") or ".pi/agent", home)
    kimi = expand(os.getenv("KIMI_CODE_HOME") or ".kimi-code", home)
    grok = expand(os.getenv("GROK_HOME") or ".grok", home)
    dsh = expand(os.getenv("DSH_HOME") or ".dsh", home)
    mm = home / ".minimax"
    gem = home / ".gemini"
    bases = {"c": claude, "x": codex, "d": dsh, "g": grok, "p": pi, "k": kimi, "a": gem / "config", "m": mm}
    views = {}
    for code, label in agents.items():
        own = bases[code] / "skills"
        view = View(label, own, [own, hub])
        views[code] = view
        if code == "c":
            view.roots = [own]
            view.plugins = claude_plugins(claude)
        if code == "x":
            view.builtin = [own / ".system"]
            for row in read_config(codex / "config.toml").get("skills", {}).get("config", []):
                name, path, enabled = row.get("name"), row.get("path"), row.get("enabled")
                if not isinstance(enabled, bool):
                    raise TypeError("Codex 技能规则缺少有效的 enabled")
                if (path is not None and not isinstance(path, str)) or (
                    name is not None and not isinstance(name, str)
                ):
                    raise TypeError("Codex 技能规则的选择器必须是字符串")
                if path is not None and name is None:
                    view.codex_rules.append((expand(path, home).resolve(), enabled))
                elif name is not None and path is None and name.strip():
                    view.codex_rules.append((name.strip(), enabled))
        if code == "d":
            if os.getenv("DSH_BUNDLED_SKILL_DIR"):
                view.builtin.append(expand(os.environ["DSH_BUNDLED_SKILL_DIR"], home))
            elif executable := shutil.which("dsh-tui"):
                view.builtin.append(Path(executable).resolve().parent.parent / "guide")
            if executable := shutil.which("dsh"):
                view.builtin.append(
                    Path(executable).resolve().parent.parent.parent / "dsh-agent-preset/skills"
                )
        if code == "g":
            config = read_config(grok / "config.toml")
            view.plugins = claude_plugins(home / ".claude", config.get("plugins", {}))
            view.claude_compat = config.get("compat", {}).get("claude", {}).get("skills", True)
            rules = config.get("skills", {})
            view.disabled.update(rules.get("disabled", []))
            view.blocked.update(expand(p, home) for p in rules.get("ignore", []))
            view.roots.extend(expand(p, home) for p in rules.get("paths", []))
            for vendor in ("claude", "cursor"):
                if config.get("compat", {}).get(vendor, {}).get("skills", True):
                    view.roots.append(home / f".{vendor}/skills")
            view.builtin = [grok / "bundled/skills"]
        if code == "p":
            settings = read_config(pi / "settings.json")
            for item in settings.get("skills", []):
                if not isinstance(item, str) or item.startswith(("!", "+", "-")) or "*" in item:
                    raise ValueError("Pi 使用自定义过滤规则，请核对生效的 skills 范围")
                view.roots.append(expand(item, pi))
            for item in read_config(pi / "skill-control.json").get("blockedPaths", []):
                path = expand(item, pi)
                view.blocked.update((path, path.resolve()))
        if code == "a":
            # At HOME the hub is a workspace root. Below it, ai a adds HOME via --add-dir.
            if (workspace or Path.cwd()).resolve().is_relative_to(home.resolve()) and hub.is_dir():
                view.roots = [hub, own]
            view.roots += [gem / "antigravity-cli/skills", gem / "skills"]
            view.builtin = [gem / "antigravity-cli/builtin/skills"]
        if code == "m":
            ext = read_config(mm / "config.yaml").get("skills", {}).get("external", {})
            sources = {
                "user-cc": (40, home / ".claude/skills"),
                "user-codex": (35, home / ".codex/skills"),
                "user-agents": (30, hub),
            }
            view.roots = [mm / "agents/mavis/skills", own]
            if ext.get("enabled", True):
                extra = []
                for name, (priority, directory) in sources.items():
                    item = ext.get("sources", {}).get(name, {})
                    if item.get("enabled", True):
                        extra.append((item.get("priority", priority), directory))
                view.roots += [p for _, p in sorted(extra, reverse=True)]
            view.builtin = [mm / ".builtin-skills"]
            view.plugin_candidates = minimax_cache(mm)
            if executable := shutil.which("mcode"):
                view.builtin.append(Path(executable).resolve().parent / "assets/agents/mavis/skills")
        view.roots = list(dict.fromkeys(view.roots))
    return views


class Catalog:
    """Model discovery, keeping plugin, system and project scopes separate."""

    def __init__(self, home: Path, agents: dict[str, str], workspace: Path | None = None):
        self.home = home
        self.hub = home / ".agents/skills"
        self.views = agent_views(agents, home, workspace)
        self.notes: list[dict] = []
        self.nonstandard: set[Path] = set()
        self.roots: dict[Path, list[Entry]] = {}
        self.project: list[dict] = []
        self.portable: dict[str, list[Entry]] = {}
        self.read = lru_cache(maxsize=None)(self._read)
        self.scan(self.hub)
        for code, view in self.views.items():
            for root in view.roots:
                self.scan(root)
                for entry in self.roots[root]:
                    # Nonrecursive hosts do not offer the child of a bundle.
                    if entry.parent and code not in NESTED:
                        continue
                    if entry.path.parent != root and code in {"a", "d", "c", "m"}:
                        continue
                    if code in {"x", "m"} and (entry.path / "SKILL.md").is_symlink():
                        view.unsupported[entry.name] = "unsupported-file-symlink"
                        continue
                    display = self.codex_name(entry) if code == "x" else entry.name
                    reason = view.reason(display, entry.path)
                    if reason:
                        view.excluded[entry.name] = reason
                        continue
                    items = self.portable.setdefault(entry.name, [])
                    if entry not in items:
                        items.append(entry)
                    view.active.setdefault(entry.name, entry)
                    if display != entry.name and view.active[entry.name] == entry:
                        view.qualified[entry.name] = display
            for key, root in view.plugins.items():
                self.scan(root, nested=False)
                for entry in self.roots[root]:
                    name = entry.name
                    alias = key.split("@")[0] + ":" + name
                    collision = name in view.active
                    disabled = not view.claude_compat or bool(view.reason(name, entry.path))
                    view.plugin_entries[alias] = {
                        "plugin": key,
                        "path": self.short(entry.path),
                        "disabled": disabled,
                        "collision": collision,
                    }
                    if code == "g" and collision and name not in view.aliases:
                        view.invocable_as[name] = "user:" + name
                    if disabled:
                        continue
                    if collision:
                        self.note(entry.path, "插件与用户目录同名", alias)
                    else:
                        view.active[name] = entry
                        view.aliases[name] = alias
            for root in view.builtin:
                self.scan(root, nested=False)
                for entry in self.roots[root]:
                    if not view.reason(entry.name, entry.path) and entry.name not in view.active:
                        view.bundled.append(entry.name)
        if workspace:
            self.read_project(workspace)

    def short(self, path: Path) -> str:
        return "~/" + str(path.relative_to(self.home)) if path.is_relative_to(self.home) else str(path)

    def note(self, path: Path, reason: str, name: str = "") -> None:
        self.notes.append({"path": self.short(path), "reason": reason, "name": name})

    @staticmethod
    def codex_name(entry: Entry) -> str:
        # Codex can qualify a user skill from an enclosing plugin manifest
        # even when the launch command disables plugin installation.
        real = entry.path.resolve()
        if real.parent.name == "skills":
            for prefix in (".codex-plugin", ".claude-plugin", ".cursor-plugin", ""):
                manifest = real.parent.parent / prefix / "plugin.json"
                if manifest.is_file():
                    namespace = read_config(manifest).get("name")
                    if isinstance(namespace, str) and namespace:
                        return namespace + ":" + entry.name
        return entry.name

    @staticmethod
    def _read(file: Path) -> tuple[dict, str, bool]:
        raw = file.read_bytes()
        data = metadata(raw)
        policy = read_config(file.parent / "agents/openai.yaml").get("policy") or {}
        return data, hashlib.sha256(raw).hexdigest(), policy.get("allow_implicit_invocation") is False

    def entry(self, folder: Path, parent: str | None = None) -> Entry:
        file = folder / "SKILL.md"
        data, digest, implicit = self.read(file.resolve(strict=True))
        return Entry(
            data["name"],
            folder,
            digest,
            data.get("disable-model-invocation") is True,
            implicit,
            data.get("user-invocable") is False or data.get("disable-slash-command") is True,
            parent,
        )

    def scan(self, root: Path, nested: bool = True) -> None:
        if root in self.roots:
            return
        found = self.roots[root] = []
        if not root.exists():
            if root.is_symlink():
                self.note(root, "技能根目录软链断开")
            return
        if not root.is_dir():
            self.note(root, "非目录入口，需宿主核对")
            return

        def visit(folder: Path, parent: str | None, seen: set[Path], depth: int) -> None:
            if depth > 10 or folder.resolve() in seen:
                self.note(folder, "递归深度或循环限制")
                return
            children = sorted(folder.iterdir())
            for child in children:
                if child.name.lower() == "skill.md" and child.name != "SKILL.md" and child.is_file():
                    # A case-insensitive filesystem can fool a recursive host.
                    real = child.resolve()
                    if real not in self.nonstandard:
                        self.nonstandard.add(real)
                        self.note(child, "文件名大小写不符，个别宿主可能误认作技能")
            if depth and any(f.name == "SKILL.md" and f.is_file() for f in children):
                try:
                    entry = self.entry(folder, parent)
                except (ValueError, OSError) as exc:
                    self.note(folder, str(exc) if type(exc) is ValueError else type(exc).__name__)
                    return
                found.append(entry)
                parent = entry.name
                if not nested:
                    return
            for child in children:
                if child.name.startswith(".") or child.name in SKIP:
                    continue
                if child.is_symlink() and not child.exists():
                    self.note(child, "断链或循环")
                elif child.is_dir() and (depth == 0 or nested):
                    if depth and child.is_symlink():
                        continue
                    visit(child, parent, seen | {folder.resolve()}, depth + 1)
                elif not depth and child.suffix == ".md":
                    self.note(child, "宿主专有的单文件入口，未列入可移植技能")
            if (
                depth == 1
                and nested
                and not parent
                and not folder.name.startswith("_")
                and not any(e.path.is_relative_to(folder) for e in found)
            ):
                self.note(folder, "没有有效 SKILL.md")

        visit(root, None, set(), 0)

    def read_project(self, cwd: Path) -> None:
        if not cwd.is_dir():
            raise ValueError("工作区不存在")
        scopes = {
            ".agents": "xdgpkam",
            ".claude": "cm",
            ".dsh": "d",
            ".pi": "p",
            ".grok": "g",
            ".kimi-code": "k",
            ".minimax": "m",
        }
        for base in (cwd.resolve(), *cwd.resolve().parents):
            if base == self.home:
                break
            for directory, codes in scopes.items():
                root = base / directory / "skills"
                if not root.exists():
                    continue
                self.scan(root)
                for entry in self.roots[root]:
                    self.project.append(
                        {
                            "name": entry.name,
                            "path": self.short(entry.path),
                            "candidate_agents": [c for c in codes if c in self.views],
                            "same_name": entry.name in self.portable,
                        }
                    )
            if (base / ".git").exists():
                break

    def report(self) -> dict:
        names = sorted(self.portable)
        rows = {}
        for name in names:
            entries = self.portable[name]
            visible = {}
            definitions = set()
            for code, view in self.views.items():
                hit = view.active.get(name)
                if not hit:
                    continue
                definitions.add(hit.digest)
                visible[code] = {
                    "path": self.short(hit.path),
                    "command": view.aliases.get(name, view.qualified.get(name, name)),
                    "sha256": hit.digest,
                    "manual": hit.implicit_off if code == "x" else code != "m" and hit.manual,
                    "hidden_command": code != "m" and hit.hidden_command,
                }
                if name in view.invocable_as:
                    visible[code]["invocable_as"] = view.invocable_as[name]
            rows[name] = {
                "parent": next((e.parent for e in entries if e.parent), None),
                "visible": visible,
                "missing": [k for k, v in self.views.items() if k not in visible and name not in v.excluded],
                "disabled": [k for k, v in self.views.items() if name in v.excluded and k not in visible],
                "different_text": len(definitions | {e.digest for e in entries}) > 1,
                "different_effective_text": len(definitions) > 1,
                "sources": sorted({self.short(e.path.resolve()) for e in entries}),
            }
        return {
            "basis": "configured filesystem candidates, not a live model prompt",
            "summary": {
                "union": len(rows),
                "common": sum(len(r["visible"]) == len(self.views) for r in rows.values()),
                "different_text": sum(r["different_text"] for r in rows.values()),
                "different_effective_text": sum(r["different_effective_text"] for r in rows.values()),
            },
            "agents": {
                k: {
                    "label": v.label,
                    "roots": [self.short(p) for p in v.roots],
                    "covered": len(set(names) & set(v.active)),
                    "disabled": v.excluded,
                    "unsupported": v.unsupported,
                    "plugins": v.aliases,
                    "plugin_entries": v.plugin_entries,
                    "qualified": v.qualified,
                    "plugin_cache": v.plugin_candidates,
                    "builtin_candidates": sorted(set(v.bundled)),
                }
                for k, v in self.views.items()
            },
            "skills": rows,
            "project_candidates": self.project,
            "notes": self.notes,
        }
