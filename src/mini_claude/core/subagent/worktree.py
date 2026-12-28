from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

_apply_lock = threading.Lock()


# 固定仓库和路径语义，禁止继承其他索引、执行仓库钩子或刷新用户索引。
def _git(root: Path, *args: str, patch: bytes = b"") -> bytes:
    result = subprocess.run(
        ["git", "--literal-pathspecs", "--no-optional-locks",
         "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=root, input=patch, capture_output=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {args[0]}: {message}")
    return result.stdout


# 批次内所有工作树共用同一提交，文件路径以仓库根目录为准。
def base_commit(root: Path) -> str:
    if _git(root, "rev-parse", "--show-prefix").strip():
        raise RuntimeError("请从 Git 仓库根目录启动协作")
    return _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()


@contextmanager
# 每个 worker 独享一个临时工作树，退出时只删除自己创建的工作树。
def worktree(root: Path, base: str) -> Iterator[Path]:
    with TemporaryDirectory(prefix="mini-worker-") as directory:
        tree = Path(directory).resolve()
        _git(root, "worktree", "add", "--detach", "--quiet", str(tree), base)
        try:
            yield tree
        finally:
            _git(root, "worktree", "remove", "--force", str(tree))


# 在临时索引中标记新增文件，按分配的文件名生成包含空文件的补丁。
def make_patch(tree: Path, base: str, files: list[str]) -> bytes:
    present = [name for name in files if (tree / name).is_file()]
    if not present:
        return b""
    _git(tree, "add", "-N", "-f", "--", *present)
    return _git(
        tree, "diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", base, "--", *present,
    )


# 检查提交、目标路径和暂存状态，提前拦截可能导致部分写回的目录冲突。
def check_clean(root: Path, base: str, files: list[str]) -> None:
    if base_commit(root) != base:
        raise RuntimeError("协作期间 HEAD 已变化")
    for name in files:
        target = root / name
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError(f"目标不是普通文件: {name}")
        for parent in Path(name).parents:
            path = root / parent
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise RuntimeError(f"目标目录冲突: {parent}")
    dirty = _git(root, "status", "--porcelain", "--untracked-files=all", "--ignored", "--", *files)
    if dirty:
        raise RuntimeError("目标文件存在本地改动: " + dirty.decode(errors="replace").strip())
    # skip-worktree 或 assume-unchanged 会让 status 漏报用户改动。
    tracked = _git(root, "ls-files", "-v", "-z", "--", *files)
    for entry in tracked.split(b"\0"):
        if entry and not entry.startswith(b"H "):
            raise RuntimeError("无法确认目标文件状态: " + os.fsdecode(entry[2:]))


# 串行复查并一次应用整批补丁，不暂存、不提交，避免并发批次覆盖彼此。
def apply_patch(
    root: Path, base: str, files: list[str], patch: bytes, cancel: threading.Event | None = None,
) -> None:
    with _apply_lock:
        check_clean(root, base, files)
        if patch and not (cancel and cancel.is_set()):
            _git(root, "apply", "--whitespace=nowarn", "-", patch=patch)
