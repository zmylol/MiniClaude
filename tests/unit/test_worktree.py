from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mini_claude.core.subagent.worktree import (
    apply_patch,
    base_commit,
    check_clean,
    make_patch,
    worktree,
)


# 只在临时仓库运行 Git，测试提交不依赖用户身份或钩子。
def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output([
        "git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@example.org",
        "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", *args,
    ])


@pytest.fixture
# 创建包含普通文件和忽略规则的仓库。
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("base\n")
    (tmp_path / ".gitignore").write_text("ignored\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "initial")
    return tmp_path


# 功能：无提交或不在仓库根目录时禁止启动隔离任务。
# 设计：分别验证空仓库和有提交仓库的子目录，防止把相对路径应用到错误的位置。
def test_requires_repository_root_with_commit(repo: Path) -> None:
    subdir = repo / "src"
    subdir.mkdir()
    with pytest.raises(RuntimeError):
        base_commit(subdir)
    _git(subdir, "init", "-q")
    with pytest.raises(RuntimeError):
        base_commit(subdir)


# 功能：同一提交上的工作树互不可见，合并只写回分配文件且不改变暂存区。
# 设计：嵌套两个真实工作树，覆盖通配符文件名、空文件、未写入目标和无关的已暂存修改。
def test_combine_isolated_patches(repo: Path) -> None:
    base = base_commit(repo)
    (repo / "user").write_text("staged")
    _git(repo, "add", "user")
    staged = _git(repo, "diff", "--cached")
    files = ["a.txt", "b[1]", "empty", "absent"]
    with worktree(repo, base) as one, worktree(repo, base) as two:
        assert one.is_absolute() and two.is_absolute() and one != two
        assert _git(one, "branch", "--show-current") == b""
        (one / "a.txt").write_text("changed\n")
        assert (two / "a.txt").read_text() == "base\n"
        (two / "b[1]").write_text("new")
        (two / "b1").write_text("unassigned")
        (two / "empty").touch()
        assert not (one / "b[1]").exists()
        assert make_patch(one, base, ["absent"]) == b""
        assert make_patch(two, base, ["a.txt", "absent"]) == b""
        patch = make_patch(one, base, files[:1]) + make_patch(two, base, files[1:])
    assert not one.exists() and not two.exists()
    apply_patch(repo, base, files, patch)
    assert (repo / "a.txt").read_text() == "changed\n"
    assert (repo / "b[1]").read_text() == "new"
    assert (repo / "empty").read_bytes() == b""
    assert not (repo / "b1").exists()
    assert _git(repo, "diff", "--cached") == staged
    assert base_commit(repo) == base


# 功能：worker 抛出异常时移除工作树及注册信息，不触发检出钩子。
# 设计：用写入标记文件的钩子检测副作用，对比异常前后 Git 登记的工作树。
def test_worktree_cleanup_on_error(repo: Path) -> None:
    before = _git(repo, "worktree", "list", "--porcelain")
    hook = repo / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\ntouch "{repo}/checkout"\n')
    hook.chmod(0o755)
    with pytest.raises(ValueError, match="worker"):
        with worktree(repo, base_commit(repo)) as tree:
            (tree / "output").touch()
            raise ValueError("worker")
    assert not tree.exists() and not (repo / "checkout").exists()
    assert _git(repo, "worktree", "list", "--porcelain") == before


@pytest.mark.parametrize("conflict", ["modified", "staged", "untracked", "ignored", "link", "head"])
# 功能：目标冲突或基准变化时整批不写回，也不能破坏用户暂存区。
# 设计：先生成两个文件的改动，再模拟执行中的用户编辑或提交，比较冲突前后的文件和索引。
def test_refuse_conflicts(repo: Path, conflict: str) -> None:
    base = base_commit(repo)
    files = ["a.txt", "ignored" if conflict == "ignored" else "new"]
    with worktree(repo, base) as tree:
        for name in files:
            (tree / name).write_text("worker")
        patch = make_patch(tree, base, files)
    if conflict in ("modified", "staged"):
        (repo / "a.txt").write_text("user")
        if conflict == "staged":
            _git(repo, "add", "a.txt")
            (repo / "a.txt").write_text("base\n")
    elif conflict == "head":
        _git(repo, "commit", "-qm", "advance", "--allow-empty")
    elif conflict == "link":
        (repo / "new").symlink_to("a.txt")
    else:
        (repo / files[1]).write_text("user")
    before = _git(repo, "diff", "--cached")
    snapshot = [p.read_bytes() if p.exists() else None for p in map(repo.joinpath, files)]
    with pytest.raises(RuntimeError):
        apply_patch(repo, base, files, patch)
    assert _git(repo, "diff", "--cached") == before
    assert [p.read_bytes() if p.exists() else None for p in map(repo.joinpath, files)] == snapshot


@pytest.mark.parametrize("link", [False, True])
# 功能：新文件的父目录被替换为链接或文件时，不能先写回同批其他文件。
# 设计：Git 应用补丁时可能先写入第一个文件再报路径错误，此处要求提前发现冲突。
def test_reject_obstructed_parent(repo: Path, link: bool) -> None:
    base = base_commit(repo)
    files = ["a.txt", "dir/new"]
    with worktree(repo, base) as tree:
        (tree / "dir").mkdir()
        for name in files:
            (tree / name).write_text("worker")
        patch = make_patch(tree, base, files)
    if link:
        (repo / "dir").symlink_to(".")
    else:
        (repo / "dir").write_text("user")
    with pytest.raises(RuntimeError):
        apply_patch(repo, base, files, patch)
    assert (repo / "a.txt").read_text() == "base\n"
    assert not (repo / "new").exists()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
# 功能：索引被设置为忽略本地修改时也不能认定目标干净。
# 设计：人为让 git status 看不到用户改动，直接验证任务启动和写回共用的检查。
def test_reject_hidden_edits(repo: Path, flag: str) -> None:
    _git(repo, "update-index", flag, "a.txt")
    (repo / "a.txt").write_text("user")
    assert _git(repo, "status", "--porcelain", "--", "a.txt") == b""
    with pytest.raises(RuntimeError):
        check_clean(repo, base_commit(repo), ["a.txt"])
