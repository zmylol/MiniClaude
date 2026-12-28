from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import PermissionRequestedEvent
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus, EventHandler
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session.manager import SessionManager
from mini_claude.core.session.store import SessionStore
from mini_claude.core.subagent.registry import BackgroundTaskRegistry
from mini_claude.core.subagent.tool import SpawnAgentTool


@pytest.fixture
# 创建只包含两个文件的仓库，隔离用户配置和真实工作区。
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    subprocess.run(["git", "init", "-q"], check=True)
    for name in ("a", "b"):
        (root / name).write_text("base")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "base"], check=True)
    return root


# 按批次生成与模型实际工具调用一致的参数。
def _batch(*files: str) -> LlmResponse:
    tasks = [{"description": path, "prompt": f"edit {path}", "files": [path]} for path in files]
    return LlmResponse("tool_use", [ToolCallBlock("batch", "run_workers", {"tasks": tasks})])


# 直接进入协调者子循环，复用真实审批、运行深度和事件转发。
async def _coordinate(
    tmp_path: Path, provider: AsyncMock, handler: EventHandler | None = None,
    permissions: PermissionManager | None = None,
) -> None:
    bus = EventBus()
    if handler:
        bus.subscribe(handler)
    tool = SpawnAgentTool(
        provider, bus, "parent", permissions, 8, BackgroundTaskRegistry(), tmp_path / "runs", "s",
    )
    await tool.invoke({"description": "协调", "prompt": "goal", "subagent_type": "coordinator"})


# 功能：普通聊天自动委派并行工作，协调者只能读取、拆分和汇总。
# 设计：用屏障保证两次写入完成后才互读，核对真实 Git 工作树、事件、权限与最终会话记录。
async def test_parallel_coordinator(repo: Path, tmp_path: Path) -> None:
    barrier = asyncio.Barrier(2)
    reports = []
    events: list[dict[str, Any]] = []
    schemas: dict[str, set[str]] = {}
    results: dict[str, tuple[str, str]] = {}
    snapshots: list[list[str]] = []
    approvals = PermissionManager()

    # 走真实权限流程，保留审批事件用来核对会话归属。
    async def collect(event: BaseModel) -> None:
        events.append(event.model_dump())
        if isinstance(event, PermissionRequestedEvent):
            approvals.respond(event.tool_use_id, "allow_once")

    # 模拟协调者尝试越权、派发工作，两个子任务各写自己的文件并读取相邻文件。
    async def chat(*, messages: list[dict[str, Any]], run_id: str, step: int,
                   tool_schemas: list[dict[str, Any]], **kwargs: Any) -> LlmResponse:
        schemas[run_id] = {t["name"] for t in tool_schemas}
        if run_id == "root":
            if step == 1:
                return LlmResponse("tool_use", [ToolCallBlock("delegate", "spawn_agent", {
                    "description": "协调", "prompt": "修改 a 和 b", "subagent_type": "coordinator",
                })])
            return LlmResponse("end_turn", text=messages[-1]["content"][0]["content"])
        if "coordinator" in kwargs["system"]:
            if step == 1:
                return LlmResponse("tool_use", [
                    ToolCallBlock("direct", "write_file", {"path": "x", "content": "bad"}),
                    *_batch("a", "b").tool_calls,
                ])
            reports.extend(messages[-1]["content"][:2])
            return LlmResponse("end_turn", text="汇总完成")

        name = "a" if "edit a" in str(messages[0]) else "b"
        other = "b" if name == "a" else "a"
        if step == 1:
            return LlmResponse("tool_use", [
                ToolCallBlock(run_id, "write_file", {"path": name, "content": name}),
            ])
        if step == 2:
            await asyncio.wait_for(barrier.wait(), 5)
            trees = subprocess.check_output(["git", "worktree", "list", "--porcelain"], text=True)
            snapshots.append([line for line in trees.splitlines() if line.startswith("worktree ")])
            return LlmResponse("tool_use", [
                ToolCallBlock(f"{name}-own", "read_file", {"path": name}),
                ToolCallBlock(f"{name}-other", "read_file", {"path": other}),
            ])
        blocks = messages[-1]["content"]
        results[name] = (blocks[0]["content"], blocks[1]["content"])
        return LlmResponse("end_turn", text=f"finished {name}")

    bus = EventBus()
    bus.subscribe(collect)
    provider = AsyncMock()
    provider.chat.side_effect = chat
    runner = AgentRunner(MiniConfig(), provider=provider, bus=bus, permission_manager=approvals)
    manager = SessionManager(SessionStore(tmp_path / "sessions"), lambda: runner, bus)
    session = await manager.create("chat")
    await manager.send_message(session.id, "修改 a 和 b", run_id="root")

    assert "coordinator" in provider.chat.await_args_list[0].kwargs["system"]
    assert "run_workers" not in schemas.pop("root")
    coordinator, = [e["run_id"] for e in events if e["type"] == "subagent.started"
                    and e["parent_run_id"] == "root"]
    assert schemas.pop(coordinator) == {"run_workers", "read_file", "list_dir"}
    assert len(schemas) == 2
    assert all(tools == {"read_file", "list_dir", "write_file"} for tools in schemas.values())
    assert len(snapshots) == 2 and all(len(trees) == 3 for trees in snapshots)
    assert results == {"a": ("a", "base"), "b": ("b", "base")}
    assert not (repo / "x").exists()
    assert [(repo / path).read_text() for path in ("a", "b")] == ["a", "b"]
    requests = [e for e in events if e["type"] == "permission.requested"]
    assert [e["tool_name"] for e in requests] == ["spawn_agent", "run_workers", "write_file", "write_file"]
    assert all(e["session_id"] == session.id for e in requests)
    for kind in ("subagent.started", "subagent.finished"):
        assert {e["run_id"] for e in events if e["type"] == kind and e["parent_run_id"] == coordinator} == schemas.keys()
    history = await manager.get_history(session.id)
    assert "unknown tool" in reports[0]["content"]
    summary = reports[1]["content"]
    assert "finished a" in summary and "finished b" in summary
    assert history[-1]["content"][0]["text"] == "汇总完成"
    assert len(subprocess.check_output(["git", "worktree", "list"]).splitlines()) == 1


@pytest.mark.parametrize("failure", ["blocked", "conflict", "denied"])
# 功能：子任务受阻、用户拒绝或目标发生冲突时决不部分回写，也不丢失成功子任务的结果。
# 设计：另一个子任务正常写入，模拟并发编辑或失败，检查原文件和交给协调者的错误。
async def test_batch_failure(repo: Path, tmp_path: Path, failure: str) -> None:
    reports: list[dict[str, Any]] = []
    permissions = PermissionManager()

    # 按文件区分审批结果，模拟拒绝后模型仍声称完成。
    async def approve(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            deny = failure == "denied" and event.params.get("path") == "b"
            permissions.respond(event.tool_use_id, "deny_once" if deny else "allow_once")

    # 在子任务完成前从外部修改同一个文件，或令该任务报告受阻。
    async def chat(*, messages: list[dict[str, Any]], run_id: str, step: int,
                   **kwargs: Any) -> LlmResponse:
        if "coordinator" in kwargs["system"]:
            if step == 1:
                return _batch("a", "b")
            reports.append(messages[-1]["content"][0])
            return LlmResponse("end_turn", text="[未完成] 未合并")
        name = "a" if "edit a" in str(messages[0]) else "b"
        if step == 1:
            return LlmResponse("tool_use", [
                ToolCallBlock(run_id, "write_file", {"path": name, "content": name}),
            ])
        if name == "b":
            if failure == "blocked":
                return LlmResponse("end_turn", text="[未完成] blocker")
            if failure == "conflict":
                (repo / name).write_text("user edit")
        return LlmResponse("end_turn", text=f"finished {name}")

    provider = AsyncMock()
    provider.chat.side_effect = chat
    await _coordinate(tmp_path, provider, approve, permissions)
    assert reports[0]["is_error"] and "finished a" in reports[0]["content"]
    assert "b" in reports[0]["content"]
    assert (repo / "a").read_text() == "base"
    assert (repo / "b").read_text() == ("user edit" if failure == "conflict" else "base")
    assert len(subprocess.check_output(["git", "worktree", "list"]).splitlines()) == 1


@pytest.mark.parametrize("during_approval", [False, True])
# 功能：取消协调者时批次发出终态，所有工作树在父调用退出前清理。
# 设计：分别在批次等待审批和两个模型请求都进入阻塞点时取消，检查事件和真实工作树。
async def test_cancel_workers(repo: Path, tmp_path: Path, during_approval: bool) -> None:
    ready = asyncio.Barrier(2 if during_approval else 3)
    events = []

    # 收集批次起止事件，在审批卡已发送后通知主任务执行取消。
    async def collect(event: BaseModel) -> None:
        if getattr(event, "tool_name", None) == "run_workers":
            events.append(event.model_dump())
        if isinstance(event, PermissionRequestedEvent):
            await ready.wait()

    # 启动一批工作后一直阻塞子任务，等待外层取消。
    async def chat(*, run_id: str, step: int, **kwargs: Any) -> LlmResponse:
        if "coordinator" in kwargs["system"]:
            return _batch("a", "b") if step == 1 else LlmResponse("end_turn", text="done")
        await ready.wait()
        await asyncio.Future()
        raise AssertionError("unreachable")

    provider = AsyncMock()
    provider.chat.side_effect = chat
    permissions = PermissionManager() if during_approval else None
    task = asyncio.create_task(_coordinate(tmp_path, provider, collect, permissions))
    try:
        await asyncio.wait_for(ready.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(subprocess.check_output(["git", "worktree", "list"]).splitlines()) == 1
    assert [e["type"] for e in events if e["type"].startswith("tool.")] == [
        "tool.call_started", "tool.call_failed",
    ]
    assert events[-1]["error_class"] == "cancelled"


# 功能：创建授权针对主工作区，worker 仍可在临时树中多次修订同一个新文件。
# 设计：两次写入均经真实审批，验证最终仅落地最后一个版本且主仓库未暂存。
async def test_worker_revises_new_file(repo: Path, tmp_path: Path) -> None:
    permissions = PermissionManager()
    scopes = []

    # 记录审批定位的实际目录。
    async def approve(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            scopes.append(event.scope)
            permissions.respond(event.tool_use_id, "allow_once")

    provider = AsyncMock()
    provider.chat.side_effect = [
        _batch("new"),
        *(LlmResponse("tool_use", [ToolCallBlock(text, "write_file", {"path": "new", "content": text})])
          for text in ("draft", "final")),
        LlmResponse("end_turn", text="finished"), LlmResponse("end_turn", text="summary"),
    ]
    await _coordinate(tmp_path, provider, approve, permissions)
    assert scopes[1:] == [str(repo.resolve())] * 2
    assert (repo / "new").read_text() == "final"
    assert subprocess.check_output(["git", "status", "--porcelain"]) == b"?? new\n"


# 功能：隔离 worker 不能获得被项目 executor 角色禁止的工具。
# 设计：项目只允许读取，检查真正传给模型的工具清单和越权请求的结果。
async def test_worker_respects_executor_profile(repo: Path, tmp_path: Path) -> None:
    agents = repo / ".mini/agents"
    agents.mkdir(parents=True)
    (agents / "executor.toml").write_text('[agent]\nallowed_tools=["read_file"]\n')
    provider = AsyncMock()
    provider.chat.side_effect = [
        _batch("a"),
        LlmResponse("tool_use", [ToolCallBlock("bad", "write_file", {"path": "a", "content": "bad"})]),
        LlmResponse("end_turn", text="done"), LlmResponse("end_turn", text="summary"),
    ]
    await _coordinate(tmp_path, provider)
    schemas = provider.chat.await_args_list[1].kwargs["tool_schemas"]
    assert [s["name"] for s in schemas] == ["read_file"]
    assert (repo / "a").read_text() == "base"


# 功能：等待最终冲突检查时取消任务不得延迟写回主工作区。
# 设计：控制最后一次检查的暂停点，在工作线程返回前确定父任务已经收到取消信号。
async def test_cancel_before_apply(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from mini_claude.core.subagent import worktree

    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    check = worktree.check_clean

    # 仅拦截 apply_patch 内部的二次检查。
    def pause(root: Path, base: str, files: list[str]) -> None:
        check(root, base, files)
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(timeout=5)

    monkeypatch.setattr(worktree, "check_clean", pause)
    provider = AsyncMock()
    provider.chat.side_effect = [
        _batch("a"),
        LlmResponse("tool_use", [ToolCallBlock("edit", "write_file", {"path": "a", "content": "changed"})]),
        LlmResponse("end_turn", text="done"), LlmResponse("end_turn", text="summary"),
    ]
    task = asyncio.create_task(_coordinate(tmp_path, provider))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (repo / "a").read_text() == "base"
