#!/usr/bin/env python3
"""Audit portable user skills. Mutations are create-only symlinks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
from catalog import NAME, NESTED, Catalog, live_agents


def plan(
    catalog: Catalog, only: set[str], sources: list[Path], promote: set[str], nested: bool
) -> list[dict]:
    """Return edges in dependency order. Never infer consent from a private root."""
    hub = catalog.hub
    shared = {e.name: e for e in catalog.roots[hub] if e.path == hub / e.name and not e.parent}
    inputs = {}
    for path in sources:
        folder = Path(os.path.abspath(path.expanduser()))
        entry = catalog.entry(folder)
        if not NAME.fullmatch(entry.name) or entry.name != folder.name or entry.name in inputs:
            raise ValueError(f"源目录名称不匹配或重复 {folder.name}")
        if (
            folder.is_relative_to(hub)
            or folder.resolve().is_relative_to(hub.resolve())
            or folder.is_symlink()
            or (folder / "SKILL.md").is_symlink()
        ):
            raise ValueError("源目录应为独立的原始技能目录")
        inputs[entry.name] = entry
    names = only | set(inputs) | promote
    available = set(catalog.portable) | set(inputs) | set(shared)
    unknown = names - available
    if unknown:
        raise ValueError("找不到指定技能 " + ", ".join(sorted(unknown)))
    if nested and names:
        names.update(
            n for n, entries in catalog.portable.items() if any(entry.parent in names for entry in entries)
        )
    actions = []
    planned = set()

    def record(action, name, agent, dest, src=None, digest=None):
        actions.append(
            {"action": action, "name": name, "agent": agent, "dest": dest, "src": src, "digest": digest}
        )
        if action == "link":
            planned.add(dest)

    def add(name, agent, dest, src, entry):
        if dest in planned or os.path.lexists(dest):
            record("occupied", name, agent, dest, src)
        elif (
            dest.parent.resolve() != dest.parent
            or not dest.is_relative_to(catalog.home)
            or dest == src
            or dest in src.parents
            or (entry.path / "SKILL.md").is_symlink()
        ):
            record("unsafe-root", name, agent, dest, src)
        else:
            record("link", name, agent, dest, src, entry.digest)

    for name in sorted(names or available):
        entries = catalog.portable.get(name, [])
        entry = inputs.get(name) or shared.get(name)
        canonical = hub / name
        if not NAME.fullmatch(name):
            record("invalid-name", name, "-", hub)
            continue
        if name in inputs and name in shared and shared[name].path.resolve() != entry.path.resolve():
            record("source-conflict", name, "hub", canonical, entry.path)
            continue
        if entry is None:
            children = [e for e in entries if e.parent and e.path.is_relative_to(hub)]
            if children:
                if not nested:
                    record("nested", name, "-", children[0].path)
                    continue
                entry = children[0]
                canonical = entry.path
                if (
                    len({e.path.resolve() for e in entries}) != 1
                    or entry.path.name != name
                    or entry.path.parent.name != "skills"
                ):
                    record("nested-conflict", name, "-", canonical)
                    continue
            elif name not in promote:
                record("host-only", name, "-", entries[0].path)
                continue
            elif len({e.path.resolve() for e in entries}) != 1 or any(
                e.path.name != name
                or e.parent
                or e.path.parent not in {v.root for v in catalog.views.values()}
                for e in entries
            ):
                record("source-conflict", name, "hub", canonical)
                continue
            else:
                entry = entries[0]
        if not entry.parent and name not in shared:
            add(name, "hub", canonical, entry.path, entry)
            if canonical not in planned:
                continue
        # A second source (e.g. a provider-specific build) stays untouched.
        for key, view in catalog.views.items():
            dest = view.root / name
            if name in view.active:
                continue
            if name in view.unsupported:
                record("unsupported-file-symlink", name, key, dest)
                continue
            if name in view.excluded or view.reason(name, dest) or view.reason(name, canonical):
                record("disabled", name, key, dest)
                continue
            if name in view.bundled:
                record("builtin-collision", name, key, dest)
                continue
            if any(root / name in planned for root in view.roots):
                continue
            if hub in view.roots and (not entry.parent or key in NESTED):
                continue
            if key == "m" and hub not in view.roots:
                record("external-disabled", name, key, dest)
                continue
            add(name, key, dest, canonical, entry)
    return actions


def apply_links(actions: list[dict], home: Path) -> None:
    for item in actions:
        if item["action"] != "link":
            continue
        dest, src = item["dest"], item["src"]
        try:
            if dest.parent.resolve() != dest.parent or not dest.is_relative_to(home):
                raise ValueError("路径已改变或在用户目录外")
            if hashlib.sha256((src / "SKILL.md").read_bytes()).hexdigest() != item["digest"]:
                raise ValueError("来源已改变")
            dest.parent.mkdir(parents=True, exist_ok=True)
            # symlink fails atomically on EEXIST, including a dangling link.
            dest.symlink_to(src, target_is_directory=True)
            item["action"] = "linked"
            if not (dest / "SKILL.md").samefile(src / "SKILL.md"):
                raise ValueError("软链回读失败")
        except (OSError, ValueError) as exc:
            item.update(action="failed", error=type(exc).__name__)


def serialize(catalog: Catalog, actions: list[dict]) -> list[dict]:
    return [
        {
            k: catalog.short(v) if isinstance(v, Path) else v
            for k, v in row.items()
            if v is not None and k != "digest"
        }
        for row in actions
    ]


def print_summary(report: dict) -> None:
    skills = report["skills"]
    print(f"用户技能并集 {len(skills)}，全部入口可发现 {report['summary']['common']}（按配置与文件推算）")
    for key, agent in report["agents"].items():
        plugins = agent["plugin_entries"].values()
        print(
            f"{key} {agent['label']} 共 {agent['covered']}，"
            f"插件别名 {len(agent['plugins'])}，限定名 {len(agent['qualified'])}，"
            f"禁用 {len(agent['disabled'])}"
        )
        if plugins:
            print(
                f"  插件技能 {len(plugins)}，其中禁用 {sum(p['disabled'] for p in plugins)}，"
                f"与用户技能同名 {sum(p['collision'] for p in plugins)}"
            )
    gaps = {}
    for name, skill in skills.items():
        for field, reason in (("missing", "缺少"), ("disabled", "已禁用")):
            if skill[field]:
                gaps.setdefault((reason, " ".join(skill[field])), []).append(name)
    for (reason, codes), names in gaps.items():
        print(f"{codes} {reason} {len(names)} 项", ", ".join(names))
    for label, names in (
        ("生效入口正文不同", [n for n, r in skills.items() if r["different_effective_text"]]),
        (
            "仅其他副本正文不同",
            [n for n, r in skills.items() if r["different_text"] and not r["different_effective_text"]],
        ),
        ("项目候选", [r["name"] for r in report["project_candidates"]]),
    ):
        if names:
            print(label, ", ".join(names))
    for issue in report["notes"]:
        print("注意", issue["path"], issue["reason"])
    for row in report["actions"]:
        print(
            row["action"], row["agent"], row["name"], row["dest"], "-> " + row["src"] if "src" in row else ""
        )
    print("操作", dict(Counter(r["action"] for r in report["actions"])))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", "--dry-run", action="store_true", help="仅盘点并预览（默认）")
    mode.add_argument("--apply", action="store_true", help="仅创建缺少的链接")
    parser.add_argument("--only", action="append", default=[], metavar="NAME", help="限定名称，可重复")
    parser.add_argument(
        "--source",
        type=Path,
        action="append",
        default=[],
        metavar="DIR",
        help="从指定技能原目录建立共享入口，可重复",
    )
    parser.add_argument(
        "--promote", action="append", default=[], metavar="NAME", help="将指定宿主的独有用户技能共享，可重复"
    )
    parser.add_argument("--include-nested", action="store_true", help="为单层宿主暴露包内 skills 子目录")
    parser.add_argument("--workspace", type=Path, help="另列项目候选，仅允许在检查模式下使用")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.workspace and args.apply:
        parser.error("项目范围仅可检查")
    home, agents = Path.home().resolve(), live_agents()
    catalog = Catalog(home, agents, args.workspace)
    actions = plan(catalog, set(args.only), args.source, set(args.promote), args.include_nested)
    if args.apply:
        apply_links(actions, home)
        catalog = Catalog(home, agents)
        for row in actions:
            if row["action"] != "linked":
                continue
            key = row["agent"]
            items = catalog.roots[catalog.hub] if key == "hub" else catalog.views[key].active.values()
            if not any(e.name == row["name"] and e.digest == row["digest"] for e in items):
                row.update(action="failed", error="rediscovery")
    report = catalog.report()
    report["actions"] = serialize(catalog, actions)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_summary(report)
    return int(
        any(
            a["action"]
            in {"failed", "occupied", "unsafe-root", "source-conflict", "nested-conflict", "invalid-name"}
            for a in actions
        )
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"无法盘点 {exc}")
