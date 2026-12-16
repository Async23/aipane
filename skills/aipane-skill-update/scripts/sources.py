"""Check the true upstream. Keep credentials, working changes and shared links local."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from catalog import metadata


class Blocked(Exception):
    pass


def git(repo: Path, *args: str, raw=False, timeout=30):
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode:
        # Git stderr can include a private URL or credentials.
        raise Blocked(f"git {args[0]} 失败（{proc.returncode}）")
    return proc.stdout if raw else proc.stdout.decode().strip()


def git_root(folder: Path, home: Path) -> Path | None:
    for path in [folder, *folder.parents]:
        if path in (home, Path(path.anchor)):
            break
        if (path / ".git").exists():
            return path
    return None


def dirty(repo: Path) -> bool:
    return bool(git(repo, "status", "--porcelain", "--untracked-files=normal"))


def verify_skill(raw: bytes, name: str) -> None:
    if metadata(raw)["name"] != name:
        raise Blocked(f"新版名称不符 {name}")


def update_repo(repo: Path, members: dict[str, Path], mode: str, result: dict) -> None:
    head = git(repo, "rev-parse", "HEAD")
    result.update(current=head, dirty=dirty(repo))
    branch = git(repo, "symbolic-ref", "-q", "HEAD")
    upstream = git(repo, "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", branch)
    if not upstream or " " not in upstream:
        raise Blocked("当前分支未跟踪上游")
    remote, ref = upstream.split(" ", 1)
    if not ref.startswith("refs/heads/") or remote.startswith("-") or remote == ".":
        raise Blocked("没有可用的远端跟踪分支")
    result["branch"] = ref.removeprefix("refs/heads/")
    if mode == "offline":
        result["status"] = "local"
        return
    target = git(repo, "ls-remote", "--exit-code", "--heads", remote, ref).split()[0]
    if not re.fullmatch("[a-f0-9]{40,64}", target):
        raise Blocked("远端提交号无效")
    result["target"] = target
    if result["dirty"]:
        raise Blocked("工作区有改动，保留本地内容")
    if target == head:
        result["status"] = "current"
        return
    if mode == "check":
        result["status"] = "different"  # Different may also mean ahead or diverged.
        return
    git(repo, "fetch", "--no-tags", "--no-recurse-submodules", remote, ref, timeout=120)
    if git(repo, "rev-parse", "FETCH_HEAD") != target:
        raise Blocked("检查后上游发生变化")
    if git(repo, "merge-base", head, target) != head:
        raise Blocked("本地领先或分叉，无法快进")
    for name, folder in members.items():
        path = str(folder.relative_to(repo) / "SKILL.md")
        verify_skill(git(repo, "show", f"{target}:{path}", raw=True), name)
    if (
        git(repo, "symbolic-ref", "-q", "HEAD") != branch
        or git(repo, "rev-parse", "HEAD") != head
        or dirty(repo)
    ):
        raise Blocked("检查后工作区发生变化")
    git(repo, "merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", target, timeout=90)
    result["actual"] = git(repo, "rev-parse", "HEAD")
    if result["actual"] != target:
        raise Blocked("快进后版本不一致")
    for name, folder in members.items():
        verify_skill((folder / "SKILL.md").read_bytes(), name)
    result["status"] = "updated"


def git_hash(kind: bytes, data: bytes) -> bytes:
    return hashlib.sha1(kind + b" " + str(len(data)).encode() + b"\0" + data).digest()


def tree_hash(folder: Path) -> str:
    """GitHub's skillFolderHash is the Git tree id, including mode and all files."""
    if folder.is_symlink() or not folder.is_dir():
        raise Blocked("锁定目录不存在或已变为软链")
    entries = []
    for f in folder.iterdir():
        if f.is_symlink() or not (f.is_file() or f.is_dir()) or f.name == ".git":
            raise Blocked("目录内含链接、嵌套仓库或特殊文件")
        name = os.fsencode(f.name)
        if f.is_dir():
            mode, digest, key = b"40000", bytes.fromhex(tree_hash(f)), name + b"/"
        else:
            mode = b"100755" if f.stat().st_mode & 0o100 else b"100644"
            digest, key = git_hash(b"blob", f.read_bytes()), name
        entries.append((key, mode + b" " + name + b"\0" + digest))
    return git_hash(b"tree", b"".join(x[1] for x in sorted(entries))).hex()


def locked_path(record: dict) -> tuple[str, str]:
    source, path = record.get("source", ""), record.get("skillPath", "")
    if (
        record.get("sourceType") != "github"
        or not isinstance(source, str)
        or not isinstance(path, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", source)
        or source.split("/")[1] in {".", ".."}
        or not re.fullmatch(r"(?:[a-zA-Z0-9_./-]+/)?SKILL\.md", path)
        or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
        or any(record.get(key) for key in ("ref", "branch", "tag", "commit", "sourceRef"))
    ):
        raise Blocked("仅自动处理 GitHub 默认分支的明确锁记录")
    expected = f"https://github.com/{source}"
    url = record.get("sourceUrl", expected)
    if not isinstance(url, str) or url.removesuffix(".git").lower() != expected.lower():
        raise Blocked("来源地址与仓库不一致")
    return source, path.removesuffix("SKILL.md").rstrip("/")


def github_trees(source: str) -> dict[str, str]:
    """Request public upstream metadata. Only the official gh client handles its own login."""
    endpoint = f"repos/{source}/git/trees/HEAD?recursive=1"
    req = Request(
        f"https://api.github.com/{endpoint}",
        headers={"User-Agent": "aipane-skill-update", "Accept": "application/vnd.github+json"},
    )
    try:
        with urlopen(req, timeout=18) as response:
            data = json.loads(response.read(24_000_000))
    except HTTPError as exc:
        exc.close()
        if exc.code not in {403, 429} or exc.headers.get("X-RateLimit-Remaining") != "0":
            raise Blocked(f"GitHub 元数据查询返回 HTTP {exc.code}") from None
        if not shutil.which("gh"):
            raise Blocked("GitHub 匿名查询额度用尽，未找到 gh") from None
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint],
            check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
        )
        if result.returncode:
            raise Blocked("GitHub 匿名查询额度用尽，gh 未能读取上游清单") from None
        data = json.loads(result.stdout)
    if data.get("truncated") or not data.get("sha") or "tree" not in data:
        raise Blocked("上游目录清单不完整")
    return {"": data["sha"], **{v["path"]: v["sha"] for v in data["tree"] if v["type"] == "tree"}}


def matching_copies(parent: Path, folder: Path) -> list[Path]:
    """Find exact committed copies in conventional layouts. Never assign ownership by similarity."""
    matches = []
    if not parent.is_dir():
        return matches
    for repo in sorted(parent.iterdir()):
        if repo.is_symlink() or not (repo / ".git").exists():
            continue
        for root in ("skill", "skills", ".agents/skills"):
            candidate = repo / root / folder.name
            file = candidate / "SKILL.md"
            if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(repo):
                continue
            try:
                if file.read_bytes() != (folder / "SKILL.md").read_bytes():
                    continue
                committed = git(repo, "rev-parse", "--verify", f"HEAD:{root}/{folder.name}")
                if tree_hash(folder) == committed == tree_hash(candidate):
                    matches.append(candidate)
            except (OSError, Blocked, subprocess.SubprocessError):
                continue
    return matches


def source_repo(parent: Path, source: str) -> Path:
    """Reuse an existing checkout. Match its remote, never just its basename."""
    expected = f"https://github.com/{source}".lower()
    for p in sorted(parent.iterdir()) if parent.is_dir() else []:
        config = p / ".git/config"
        if not config.is_file() or source.lower() not in config.read_text(errors="replace").lower():
            continue
        origin = git(p, "remote", "get-url", "origin").lower().removesuffix(".git")
        if origin.replace("git@github.com:", "https://github.com/") == expected:
            return p
    raise Blocked(f"未找到来源匹配的本地仓库 {source}，需先检出到指定仓库目录")


def materialize(repo: Path, tree: str, dest: Path) -> None:
    """Read tracked blobs into the staging directory, never change the source checkout."""
    if not re.fullmatch("[0-9a-f]{40}", tree):
        raise Blocked("异常目录哈希")
    listing = git(repo, "ls-tree", "-r", "-z", tree, raw=True)
    for record in listing.split(b"\0"):
        if not record:
            continue
        info, name = record.split(b"\t", 1)
        mode, kind, oid = info.split()
        relative = PurePosixPath(os.fsdecode(name))
        if (
            kind != b"blob"
            or mode not in (b"100644", b"100755")
            or relative.is_absolute()
            or ".." in relative.parts
            or any(p.lower() == ".git" for p in relative.parts)
        ):
            raise Blocked("新版含软链、子模块或不安全路径")
        file = dest / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as fd:
            fd.write(git(repo, "cat-file", "blob", oid.decode(), raw=True))
        file.chmod(int(mode, 8) & 0o777)
    if tree_hash(dest) != tree:
        raise Blocked("暂存目录与上游哈希不一致")


@contextmanager
def exclusive_install(directory: Path):
    """Serialize our swaps without creating a persistent lock file."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked("另一个进程正在更新共享安装") from None
        yield
    finally:
        os.close(fd)


def install_locked(
    repo: Path, folder: Path, record: dict, target: str, result: dict, children: dict[str, Path] | None = None
) -> None:
    agents = folder.parent.parent
    lock = agents / ".skill-lock.json"
    if folder.parent.resolve() != folder.parent or lock.is_symlink():
        raise Blocked("共享目录或锁文件被重定向")
    before = lock.read_bytes()
    state = json.loads(before)
    if state.get("version") != 3 or state["skills"].get(folder.name) != record:
        raise Blocked("锁版本不支持或目标记录已改变")
    with exclusive_install(agents), tempfile.TemporaryDirectory(prefix=".aipane-stage-", dir=agents) as temp:
        stage = Path(temp) / folder.name
        stage.mkdir(mode=0o700)
        materialize(repo, target, stage)
        verify_skill((stage / "SKILL.md").read_bytes(), folder.name)
        for name, path in (children or {}).items():
            skill = stage / path.relative_to(folder) / "SKILL.md"
            if not skill.is_file():
                raise Blocked(f"新版缺少包内技能 {name}")
            verify_skill(skill.read_bytes(), name)
        state["skills"][folder.name].update(skillFolderHash=target, updatedAt=datetime.now(UTC).isoformat())
        new_lock = stage.parent / ".skill-lock.json"
        new_lock.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
        new_lock.chmod(lock.stat().st_mode & 0o777)
        if tree_hash(folder) != record["skillFolderHash"] or lock.read_bytes() != before:
            raise Blocked("检查后技能或锁文件发生变化")
        backups = agents / "backups"
        if backups.is_symlink():
            raise Blocked("备份目录为软链")
        backups.mkdir(mode=0o700, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="aipane-skill-", dir=backups))
        result["backup"] = str(backup)
        (backup / lock.name).write_bytes(before)
        old = backup / folder.name
        folder.rename(old)
        try:
            stage.rename(folder)
            if tree_hash(folder) != target or lock.read_bytes() != before:
                raise Blocked("写入后校验异常或锁文件已变化")
            new_lock.replace(lock)
        except BaseException:
            if not stage.exists():
                folder.rename(stage)
            old.rename(folder)
            raise
        result.update(actual=target, status="updated")


def update_locked(
    folder: Path,
    record: dict,
    parent: Path,
    mode: str,
    cache: dict,
    result: dict,
    children: dict[str, Path] | None = None,
):
    source, subdir = locked_path(record)
    current = tree_hash(folder)
    result.update(current=current, source=source)
    if record.get("skillFolderHash") != current:
        raise Blocked("完整目录与安装记录不符，保留本地内容")
    if mode == "offline":
        result["status"] = "verified-local"
        return
    if source not in cache:
        try:
            cache[source] = github_trees(source)
        except Blocked as exc:
            cache[source] = str(exc)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            cache[source] = f"GitHub 清单不可用（{type(exc).__name__}）"
    trees = cache[source]
    if isinstance(trees, str):
        raise Blocked(trees)
    target = trees.get(subdir)
    if not target:
        raise Blocked("上游信息不可用，或原路径已移动")
    result["target"] = target
    if current == target:
        result["status"] = "current"
    elif mode == "check":
        result["status"] = "different"
    else:
        repo = source_repo(parent, source)
        if ("fetched", source) not in cache:
            git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "origin", "HEAD", timeout=120)
            cache["fetched", source] = git(repo, "rev-parse", "FETCH_HEAD")
        commit = cache["fetched", source]
        if git(repo, "rev-parse", f"{commit}:{subdir}") != target:
            raise Blocked("上游版本或来源发生变化")
        install_locked(repo, folder, record, target, result, children)
