from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import PermissionDeniedEvent, PermissionRequestedEvent
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.builtin.bash import BashTool
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry

# --- stub tools --------------------------------------------------------------


class _EchoParams(BaseModel):
    msg: str


class _EchoTool(BaseTool):
    name = "echo"
    description = "Echoes the msg param"
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {"msg": {"type": "string"}},
        "required": ["msg"],
    }
    params_model = _EchoParams

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content=str(params["msg"]))


class _SlowTool(BaseTool):
    name = "slow"
    description = "Sleeps forever"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        await asyncio.sleep(60)
        return ToolResult(content="done")


class _BrokenTool(BaseTool):
    name = "broken"
    description = "Always raises"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        raise RuntimeError("boom")


# --- helpers -----------------------------------------------------------------


def _call(name: str, inp: dict[str, object] | None = None, uid: str = "t1") -> ToolCallBlock:
    return ToolCallBlock(id=uid, name=name, input=inp or {})


async def _run(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    timeout: float = 5.0,
) -> tuple[ToolResult, list[BaseModel]]:
    bus = EventBus()
    events: list[BaseModel] = []

    async def _collect(e: BaseModel) -> None:
        events.append(e)

    bus.subscribe(_collect)
    result = await invoke_tool(registry, tool_call, bus, run_id="r1", timeout=timeout)
    return result, events


# --- tests -------------------------------------------------------------------


@pytest.mark.parametrize("requested", [True, False])
# 功能：取消工具调用时仅结束已经发出的审批请求，并向外层传播取消。
# 设计：分别在真实人工审批挂起后取消和请求发出前模拟取消，核对拒绝事件数量、关联编号和原因。
async def test_cancel_pending_approval(requested: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    manager = PermissionManager()
    bus = EventBus()
    waiting = asyncio.Event()
    denied = []

    # 收到审批卡后通知外层任务，并记录最终拒绝结果。
    async def collect(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            waiting.set()
        elif isinstance(event, PermissionDeniedEvent):
            denied.append((event.run_id, event.tool_use_id, event.decision))

    bus.subscribe(collect)
    if not requested:
        monkeypatch.setattr(manager, "check_and_wait", AsyncMock(side_effect=asyncio.CancelledError))
    call = _call("echo", {"msg": "hi"})
    task = asyncio.create_task(invoke_tool(registry, call, bus, "r", permission_manager=manager))
    if requested:
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert denied == ([("r", "t1", "cancelled")] if requested else [])


# 功能：审批结果准备返回后若调用任务立即被取消，也要发布唯一的取消终态事件。
# 设计：在 check_and_wait 返回后安排取消，并让 granted 事件处理器让出控制权，复现终态事件发布窗口。
async def test_cancel_after_permission_response_still_emits_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    manager = PermissionManager()
    bus = EventBus()
    events: list[BaseModel] = []
    task_holder: dict[str, asyncio.Task[ToolResult]] = {}

    async def collect(event: BaseModel) -> None:
        if getattr(event, "type", "") == "permission.granted":
            await asyncio.sleep(0)
        events.append(event)

    async def check_and_wait(**kwargs: object) -> tuple[bool, str]:
        await kwargs["event_emitter"]({
            "type": "permission.requested",
            "tool_use_id": "t1",
            "tool_name": "echo",
            "params": {"msg": "hi"},
            "param_preview": "hi",
            "session_id": "s",
            "ts": "now",
        })
        asyncio.get_running_loop().call_soon(task_holder["task"].cancel)
        return True, "allow_once"

    monkeypatch.setattr(manager, "check_and_wait", check_and_wait)
    bus.subscribe(collect)
    task = asyncio.create_task(
        invoke_tool(registry, _call("echo", {"msg": "hi"}), bus, "r", permission_manager=manager)
    )
    task_holder["task"] = task

    with pytest.raises(asyncio.CancelledError):
        await task

    terminal = [
        event for event in events if getattr(event, "type", "") in
        {"permission.granted", "permission.denied"}
    ]
    assert len(terminal) == 1
    assert (terminal[0].type, terminal[0].decision) == ("permission.granted", "allow_once")


# 功能：审批期间工作目录别名发生变化时仍在原先确认的真实目录执行。
# 设计：在收到审批请求后将目录链接改指向工作区内另一个目录，再核对子进程实际路径。
async def test_bash_cwd_pinned_before_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(first)
    manager = PermissionManager()
    registry = ToolRegistry()
    registry.register(BashTool())
    bus = EventBus()

    # 模拟用户确认请求前，链接被其他任务更新。
    async def approve(event: BaseModel) -> None:
        if getattr(event, "type", "") == "permission.requested":
            alias.unlink()
            alias.symlink_to(second)
            manager.respond("t1", "allow_once")

    bus.subscribe(approve)
    call = _call("bash", {"command": "pwd; true", "cwd": "alias"})
    result = await invoke_tool(registry, call, bus, "r", permission_manager=manager)
    assert alias.resolve() == second.resolve()
    assert Path(result.content.strip()).resolve() == first.resolve()


# 功能：验证正常调用时返回工具内容且发布 started + finished 事件
# 设计：同时检查返回值和事件序列，因为 invoke_tool 的双重职责是"返回结果 + 发布事件"，缺一不可
async def test_success_returns_content_and_finished_event() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    result, events = await _run(registry, _call("echo", {"msg": "hi"}))
    assert not result.is_error
    assert result.content == "hi"
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert types[0] == "tool.call_started"
    assert "tool.call_finished" in types
    assert "tool.call_failed" not in types


# 功能：验证调用不存在的工具时返回 runtime_error 并发布 failed 事件而非 finished
# 设计：传入空 registry，确认 error_type 和事件类型同时正确，排除"未知工具却发布了 finished"的情况
async def test_unknown_tool_returns_runtime_error() -> None:
    result, events = await _run(ToolRegistry(), _call("nonexistent"))
    assert result.is_error
    assert result.error_type == "runtime_error"
    assert "unknown tool" in result.content
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "tool.call_started" in types
    assert "tool.call_failed" in types
    assert "tool.call_finished" not in types


# 功能：验证缺少必填参数时返回 schema_error 而非 runtime_error
# 设计：注册需要 msg 参数的 EchoTool 但传空 input，确认错误分类准确，schema 错误与运行时错误对 S4 重试策略有不同影响
async def test_missing_required_param_gives_schema_error() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    result, events = await _run(registry, _call("echo", {}))  # "msg" is required
    assert result.is_error
    assert result.error_type == "schema_error"
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "tool.call_failed" in types


# 功能：验证工具执行超时时返回 timeout 类型错误而非 runtime_error
# 设计：使用永久 sleep 的 SlowTool + 极短超时（50ms），测试 asyncio.wait_for 的超时路径，确认超时被正确分类
async def test_timeout_gives_timeout_error() -> None:
    registry = ToolRegistry()
    registry.register(_SlowTool())
    result, events = await _run(registry, _call("slow"), timeout=0.05)
    assert result.is_error
    assert result.error_type == "timeout"
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "tool.call_failed" in types


# 功能：验证工具内部抛出异常时被捕获并转为 runtime_error，错误信息保留原始异常消息
# 设计：工具直接 raise RuntimeError，确认异常不向上传播（invoke_tool 的"不抛异常"契约），error_message 包含 "boom"
async def test_runtime_exception_gives_runtime_error() -> None:
    registry = ToolRegistry()
    registry.register(_BrokenTool())
    result, events = await _run(registry, _call("broken"))
    assert result.is_error
    assert result.error_type == "runtime_error"
    assert "boom" in result.content


# 功能：验证 tool.call_started 始终是第一个被发布的事件，即使工具调用最终失败
# 设计：用不存在的工具触发失败路径，确认即使失败也先发布 started，保证事件流的时序可观测性
async def test_started_event_always_first() -> None:
    result, events = await _run(ToolRegistry(), _call("nonexistent"))
    assert events[0].type == "tool.call_started"  # type: ignore[attr-defined]


# 功能：审批完成后并发创建文件或更换路径时，不得执行超出原授权的操作。
# 设计：在已授权事件处理器里制造变化，核对现有文件内容和最终错误，避免读到外部数据。
@pytest.mark.parametrize("tool_name", ["write_file", "bash"])
async def test_changed_scope_before_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str) -> None:
    from mini_claude.core.tools.builtin.write_file import WriteFileTool

    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    mgr = PermissionManager()
    registry = ToolRegistry()
    registry.register(WriteFileTool())
    registry.register(BashTool())
    bus = EventBus()
    params = {"path": "doc", "content": "new"} if tool_name == "write_file" else {"command": "cat doc"}

    # 模拟另一个并发任务抢在执行前创建文件或更新链接。
    async def change(event: BaseModel) -> None:
        if getattr(event, "type", "") == "permission.requested":
            mgr.respond("t1", "allow_once")
        if getattr(event, "type", "") == "permission.granted":
            if tool_name == "write_file":
                (root / "doc").write_text("first")
            else:
                (tmp_path / "outside").write_text("first")
                (root / "doc").symlink_to(tmp_path / "outside")

    bus.subscribe(change)
    result = await invoke_tool(registry, _call(tool_name, params), bus, "r", permission_manager=mgr)
    assert result.is_error and "first" not in result.content
    assert (root / "doc").read_text() == "first"
