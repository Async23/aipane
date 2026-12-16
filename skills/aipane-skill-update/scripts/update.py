#!/usr/bin/env python3
"""Reconcile source ownership and update clean Git or verified skills CLI installs."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True
# Resolve a sibling checkout first, then the paired skill in the shared hub.
for base in (Path(__file__).resolve().parents[2], Path.home() / ".agents/skills"):
    sync = base / "aipane-skill-sync/scripts"
    if (sync / "catalog.py").is_file():
        sys.path.insert(0, str(sync))
        break
else:
    sys.exit("缺少配套的 aipane-skill-sync，请将两个技能安装到同一个技能目录")

from catalog import NAME, Catalog, live_agents, read_config
from sources import Blocked, git_root, matching_copies, update_locked, update_repo


@dataclass
class Group:
    kind: str
    source: str
    members: dict[str, Path] = field(default_factory=dict)
    children: dict[str, Path] = field(default_factory=dict)
    version: str | None = None

    def names(self) -> list[str]:
        return sorted(self.members.keys() | self.children.keys())


def installed_minimax(catalog: Catalog, selected: set[str]) -> list[Group]:
    """Only count plugin versions confirmed by the installed manager."""
    view = catalog.views.get("m")
    if not view or not view.plugin_candidates or not shutil.which("mcode"):
        return []
    if selected and not any(selected.intersection(p["commands"]) for p in view.plugin_candidates):
        return []
    try:
        raw = subprocess.run(
            ["mcode", "plugin", "list", "--json"],
            check=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        active = {
            (p["pluginId"], p["version"])
            for p in json.loads(raw.stdout)["installed"]
            if p.get("enabled") is True and p.get("installed") is True
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        catalog.note(view.root, "MiniMax 插件清单不可用，不能从缓存判断是否启用")
        return []
    return [
        Group("plugin", "mcode/" + p["id"], {n: view.root for n in p["commands"]}, version=p["version"])
        for p in view.plugin_candidates
        if (p["id"], p["version"]) in active
    ]


def bailian_installs(catalog: Catalog, mode: str, selected: set[str]) -> list[dict]:
    """Keep registry-only installs out of the portable union, including legacy receipts."""
    base = catalog.home / ".bailian/skills"
    receipts = read_config(base / "skill-lock.json").get("skills", {})
    rows = []
    for key, record in receipts.items():
        name = record.get("canonicalName", key)
        if (
            not NAME.fullmatch(name)
            or record.get("scope", "user") != "user"
            or (selected and name not in selected)
        ):
            continue
        folder = Path(record.get("installedPath") or base / name)
        if not folder.is_absolute() or not (folder / "SKILL.md").is_file():
            continue
        visible = any(e.path.resolve() == folder.resolve() for e in catalog.portable.get(name, ()))
        rows.append(
            {
                "name": name,
                "path": catalog.short(folder),
                "agent": record.get("agent"),
                "source": record.get("sourceType"),
                "visible": visible,
                "status": "unchecked",
            }
        )
    public = {(r["name"], r["path"]): r for r in rows if r["source"] == "oss"}
    if not public or mode == "offline" or not shutil.which("bl"):
        return rows
    try:
        result = subprocess.run(
            [
                "bl",
                "skill",
                "list",
                "--source",
                "oss",
                "--scope",
                "user",
                "--status",
                "installed,outdated",
                "--output",
                "json",
                "--timeout",
                "15",
            ],
            check=True,
            timeout=25,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        for item in json.loads(result.stdout)["skills"]:
            if item.get("scope") != "user" or item.get("source") != "oss" or not item.get("installed_path"):
                continue
            row = public.get((item["name"], catalog.short(Path(item["installed_path"]))))
            if row and item.get("status") in {"installed", "outdated"} and item.get("agent") == row["agent"]:
                row["status"] = item["status"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        catalog.note(base, "百炼公开库清单不可用，保留本地收据")
    return rows


def ownership(catalog: Catalog, receipts: list[dict] | None = None) -> tuple[list[Group], dict]:
    home, hub = catalog.home, catalog.hub
    state = read_config(home / ".agents/.skill-lock.json")
    lock = state.get("skills", {})
    if lock and state.get("version") != 3:
        catalog.note(home / ".agents/.skill-lock.json", "锁版本不支持，保留安装目录")
        lock = {}
    if receipts is None:
        receipts = bailian_installs(catalog, "offline", set())
    bailian = {r["path"]: r["name"] for r in receipts if r["visible"]}
    groups = {}

    def group(kind, source):
        return groups.setdefault((kind, source), Group(kind, source))

    for name in lock:
        if not NAME.fullmatch(name):
            catalog.note(home / ".agents/.skill-lock.json", "忽略名称无效的锁记录")
            continue
        folder = hub / name
        if not (folder / "SKILL.md").is_file():
            catalog.note(folder, "锁记录没有有效安装，跳过", name)
        elif folder.is_symlink():
            catalog.note(folder, "软链实际来源优先，忽略旧锁记录", name)
    children = {
        e.path.resolve(): e.parent for entries in catalog.portable.values() for e in entries if e.parent
    }
    for name, entries in catalog.portable.items():
        for entry in entries:
            folder = entry.path.resolve()
            if folder in children:
                continue
            repo = git_root(folder, home)
            if repo:
                g = group("git", str(repo))
            elif bailian.get(catalog.short(entry.path)) == name or bailian.get(catalog.short(folder)) == name:
                g = group("vendor", "bailian")
            elif name == "dreamina-cli" and folder == home / ".dreamina_cli/dreamina":
                g = group("vendor", "dreamina")
            elif name == "impeccable" and (home / ".impeccable").is_dir():
                g = group("vendor", "impeccable")
                if folder == hub / name and name in lock:
                    catalog.note(folder, "存在宿主专版，保留原安装器及旧锁记录", name)
            elif name == "kdocs" and (folder / "scripts/setup.cjs").exists():
                g = group("vendor", "kdocs-cli")
            elif name == "officecli" and "officecli" in (folder / "SKILL.md").read_text()[:500]:
                g = group("vendor", "officecli")
            elif (
                NAME.fullmatch(name)
                and isinstance(lock.get(name), dict)
                and folder == hub / name
                and not folder.is_symlink()
            ):
                g = group("skills-lock", str(folder))
            else:
                g = group("manual", str(folder))
            if name in g.members and g.members[name] != folder:
                if g.kind != "vendor":
                    catalog.note(folder, "同一来源下有多个同名目录", name)
                else:
                    catalog.note(folder, "由原安装器管理的宿主专版", name)
            else:
                g.members[name] = folder
    for g in groups.values():
        for child, parent in children.items():
            if parent in g.members and child.is_relative_to(g.members[parent]):
                g.children.update(
                    {
                        n: child
                        for n, entries in catalog.portable.items()
                        if any(e.path.resolve() == child for e in entries)
                    }
                )
    for code, view in catalog.views.items():
        for key, directory in view.plugins.items():
            if not view.claude_compat:
                continue
            g = group("plugin", key)
            g.members.update({e.name: e.path for e in catalog.roots[directory]})
        if view.bundled:
            g = group("builtin", code)
            g.members.update({n: view.root for n in view.bundled})
    return sorted(groups.values(), key=lambda g: (g.kind, g.source)), lock


def primary_kinds(records: list[dict]) -> dict[str, str]:
    """Count each portable name once, retaining every install in the source list."""
    primary = {}
    for kind in ("git", "skills-lock", "vendor", "manual"):
        for row in records:
            if row["kind"] == kind:
                for name in row["names"]:
                    primary.setdefault(name, kind)
    return primary


def execute(
    catalog: Catalog,
    groups: list[Group],
    lock: dict,
    mode: str,
    selected: set[str],
    repos: Path,
    allow_repos: set[Path] | None = None,
) -> list[dict]:
    allowed = {p.expanduser().resolve() for p in allow_repos or ()}
    if allowed - {Path(g.source) for g in groups if g.kind == "git"}:
        raise ValueError("--allow-repo 需要指定已盘点的 Git 仓库根目录")
    if mode != "offline":
        groups = groups + installed_minimax(catalog, selected)
    missing = selected - {name for g in groups for name in g.names()}
    if missing:
        raise ValueError("找不到指定技能 " + ", ".join(sorted(missing)))
    cache = {}
    records = []
    # Finish independent installs before updating the currently running code.
    script = Path(__file__).resolve()
    for g in sorted(groups, key=lambda item: item.kind == "git" and script.is_relative_to(item.source)):
        names = g.names()
        if selected and not selected.intersection(names):
            continue
        label = catalog.short(Path(g.source)) if g.source.startswith("/") else g.source
        item = {"kind": g.kind, "source": label, "names": names, "children": sorted(g.children)}
        if g.version:
            item["current"] = g.version
        records.append(item)
        try:
            if g.kind == "git":
                repo = Path(g.source)
                managed = repo.parent == repos.resolve() and not script.is_relative_to(repo)
                policy = "explicit" if repo in allowed else "managed" if managed else "check-only"
                item["apply_policy"] = policy
                check_only = mode == "apply" and policy == "check-only"
                update_repo(repo, g.members | g.children, "check" if check_only else mode, item)
                if check_only and item["status"] == "different":
                    raise Blocked("该仓库默认只查，更新时用 --allow-repo 显式指定仓库根目录")
            elif g.kind == "skills-lock":
                name, folder = next(iter(g.members.items()))
                update_locked(folder, lock[name], repos, mode, cache, item, g.children)
                if item.get("backup"):
                    item["backup"] = catalog.short(Path(item["backup"]))
            else:
                item["status"] = {
                    "vendor": "vendor-required",
                    "builtin": "host-managed",
                    "plugin": "plugin-required",
                    "manual": "unverified",
                }[g.kind]
                if g.kind == "manual":
                    matches = matching_copies(repos, Path(g.source))
                    if matches:
                        item["matching_checkouts"] = [catalog.short(path) for path in matches]
        except Blocked as exc:
            item.update(status="blocked", reason=str(exc))
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            subprocess.SubprocessError,
        ) as exc:
            item.update(status="failed", reason=type(exc).__name__)
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="NAME",
        help="限定技能名称，可重复；同一 Git 检出为一个更新单元",
    )
    parser.add_argument(
        "--repos-dir",
        type=Path,
        default=Path.home() / "code/oss",
        help="第三方检出的父目录，直接子仓库允许安全快进。锁定安装只读其 Git 对象",
    )
    parser.add_argument(
        "--allow-repo",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="允许快进额外指定的 Git 仓库或当前脚本所在仓库，可重复。限定目标另用 --only",
    )
    parser.add_argument("--json", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    for key, text in [
        ("offline", "仅离线审计（默认）"),
        ("check", "只查上游元数据"),
        ("apply", "快进干净仓库、更新内容已核验的锁定安装"),
    ]:
        modes.add_argument("--" + key, action="store_const", const=key, dest="mode", help=text)
    args = parser.parse_args()
    mode = args.mode or "offline"
    catalog = Catalog(Path.home().resolve(), live_agents())
    receipts = bailian_installs(catalog, mode, set(args.only))
    groups, lock = ownership(catalog, receipts)
    rows = execute(
        catalog, groups, lock, mode, set(args.only), args.repos_dir.expanduser(), set(args.allow_repo)
    )
    statuses = dict(Counter(r["status"] for r in rows))
    primary = primary_kinds(rows)
    report = {
        "mode": mode,
        "statuses": statuses,
        "primary_counts": dict(Counter(primary.values())),
        "primary_kinds": primary,
        "bailian": receipts,
        "sources": rows,
        "notes": catalog.notes,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(
                row["kind"],
                row["source"],
                row["status"],
                row.get("apply_policy", ""),
                str(row.get("current", ""))[:12],
                str(row.get("target", ""))[:12],
                row.get("reason", ""),
                ", ".join(row["names"]),
            )
            if row.get("backup"):
                print("备份", row["backup"])
            if row.get("matching_checkouts"):
                print("本地同内容目录", ", ".join(row["matching_checkouts"]))
        for note in catalog.notes:
            print("注意", note["path"], note["reason"])
        for row in receipts:
            print(
                "百炼",
                row["source"],
                row["name"],
                row["status"],
                row["path"],
                "已纳入用户技能" if row["visible"] else "仅厂商目录，不纳入同步或更新",
            )
        print(f"用户技能去重后共 {len(primary)} 项", report["primary_counts"])
        print("按来源计数", statuses)
    return int("failed" in statuses or (mode == "apply" and "blocked" in statuses))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"无法核对来源 {exc}")
