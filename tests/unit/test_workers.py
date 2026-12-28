from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from mini_claude.core.subagent.tool import SpawnAgentTool
from mini_claude.core.subagent.workers import RunWorkersParams, RunWorkersTool
from mini_claude.core.tools.builtin import ListDirTool, ReadFileTool, WriteFileTool


@pytest.mark.parametrize("files", [
    ["a", "a"], ["a", "./a"], ["a", "a/b"], ["B/a", "b/A"], ["/tmp/file"], ["../a"],
    ["."], [".git/config"], ["dir/.GiT"], ["a/../b"], [""],
])
# 功能：拒绝路径越界、重叠、别名和 Git 元数据目标。
# 设计：把每个路径分给独立任务，确认注册表的参数校验在申请权限和创建工作树前就会拒绝。
def test_invalid_assignments(files: list[str]) -> None:
    with pytest.raises(ValidationError):
        RunWorkersParams(tasks=[
            {"description": "edit", "prompt": "edit", "files": [f]} for f in files
        ])


# 功能：worker 文件工具固定到自身工作树，读写均不能通过链接或绝对路径越界。
# 设计：主目录与工作树包含同名文件，再尝试未授权写入、访问 Git 元数据和目录链接。
async def test_worker_file_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tmp_path / "a").write_text("main")
    (tree / "link").symlink_to(tmp_path)
    read = ReadFileTool(root=tree)
    listing = ListDirTool(root=tree)
    write = WriteFileTool(root=tree, writable={"a", "link/a"})
    await write.invoke({"path": "a", "content": "worker"})
    assert (await read.invoke({"path": "a"})).content == "worker"
    assert "a" in (await listing.invoke({})).content
    for tool in (read, listing, write):
        for path in (str(tmp_path / "a"), "../a", "link/a", ".git"):
            with pytest.raises(PermissionError):
                await tool.invoke({"path": path, "content": "bad"})
    with pytest.raises(PermissionError):
        await write.invoke({"path": "b", "content": "bad"})
    assert not (tree / "b").exists()
    assert (tmp_path / "a").read_text() == "main"


@pytest.mark.parametrize("role", ["coordinator", "executor", "batch"])
# 功能：协调者和整批派工由各 worker 的预算和审批超时约束，普通派生仍有单工具时限。
# 设计：记录真实工具分派设置的超时时间，避免让测试等待默认的两分钟。
async def test_batch_timeout(role: str, tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock, patch

    from mini_claude.core.events.bus import EventBus
    from mini_claude.core.llm.types import ToolCallBlock
    from mini_claude.core.subagent.registry import BackgroundTaskRegistry
    from mini_claude.core.tools.base import ToolResult
    from mini_claude.core.tools.invocation import invoke_tool
    from mini_claude.core.tools.registry import ToolRegistry

    spawner = SpawnAgentTool(AsyncMock(), EventBus(), "root", None, 8,
                             BackgroundTaskRegistry(), tmp_path, "")
    tool = RunWorkersTool(spawner) if role == "batch" else spawner
    registry = ToolRegistry()
    registry.register(tool)
    task = {"description": "edit", "prompt": "edit"}
    params = {"tasks": [{**task, "files": ["a"]}]} if role == "batch" else {**task, "subagent_type": role}
    call = ToolCallBlock("batch", tool.name, params)
    with (
        patch.object(tool, "invoke", AsyncMock(return_value=ToolResult("done"))),
        patch("asyncio.timeout", wraps=asyncio.timeout) as deadline,
    ):
        await invoke_tool(registry, call, EventBus(), "parent")
        deadline.assert_called_once_with(120.0 if role == "executor" else None)
