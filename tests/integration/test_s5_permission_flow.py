"""
S5 permission flow integration tests.

No daemon subprocess needed — uses AgentRunner in-process with a mock LLM
provider and the real PermissionManager. BashTool runs real subprocesses, so
commands must be safe (echo, true).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import (
    PermissionRequestedEvent,
    RunFinishedEvent,
    SessionClosedEvent,
    SubagentFinishedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
)
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session.manager import SessionManager
from mini_claude.core.session.store import SessionStore

# ── stub providers ────────────────────────────────────────────────────────────


class _SingleBashProvider:
    """Step 1: bash tool call. Step 2: end_turn."""

    def __init__(self, command: str = "echo hello") -> None:
        self._command = command
        self._step = 0

    async def chat(
        self,
        messages: list[dict],
        tool_schemas: list[dict],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        self._step += 1
        if self._step == 1:
            tc = ToolCallBlock(id="tc1", name="bash", input={"command": self._command})
            return LlmResponse(stop_reason="tool_use", tool_calls=[tc])
        return LlmResponse(stop_reason="end_turn", text="done")


class _TwoBashProvider:
    """Step 1+2: two separate bash calls. Step 3: end_turn."""

    def __init__(self) -> None:
        self._step = 0

    async def chat(
        self,
        messages: list[dict],
        tool_schemas: list[dict],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        self._step += 1
        if self._step == 1:
            tc = ToolCallBlock(id="tc1", name="bash", input={"command": "echo first"})
            return LlmResponse(stop_reason="tool_use", tool_calls=[tc])
        if self._step == 2:
            tc = ToolCallBlock(id="tc2", name="bash", input={"command": "echo second"})
            return LlmResponse(stop_reason="tool_use", tool_calls=[tc])
        return LlmResponse(stop_reason="end_turn", text="done")


# ── helper ────────────────────────────────────────────────────────────────────


def _runner(
    provider: object,
    bus: EventBus,
    manager: PermissionManager,
    tmp_path: Path,
    max_steps: int = 10,
) -> AgentRunner:
    config = MiniConfig()
    config.agent.max_steps = max_steps
    return AgentRunner(
        config,
        bus=bus,
        provider=provider,  # type: ignore[arg-type]
        permission_manager=manager,
        runs_dir=tmp_path / "runs",
    )


# ── tests ─────────────────────────────────────────────────────────────────────


# 功能：验证 allow_once 决策后工具正常执行并写入 tool.call_finished 事件
# 设计：在 permission.requested 事件到达时同步调用 manager.respond("allow_once")；
#       Future 在同一 event-loop turn 内解决，工具随后执行；断言 tool.call_finished 存在且 tool.call_failed 不存在
async def test_permission_allow_once_tool_executes(tmp_path: Path) -> None:
    manager = PermissionManager()
    bus = EventBus()
    event_types: list[str] = []

    async def collect(e: BaseModel) -> None:
        t = getattr(e, "type", "")
        event_types.append(t)
        if t == "permission.requested":
            manager.respond(getattr(e, "tool_use_id", ""), "allow_once")

    bus.subscribe(collect)
    outcome = await _runner(_SingleBashProvider(), bus, manager, tmp_path).run_and_capture(
        "run bash"
    )

    assert "permission.requested" in event_types
    assert "tool.call_finished" in event_types
    assert "tool.call_failed" not in event_types
    assert outcome.status == "success"


# 功能：验证 deny_once 决策后工具不执行，事件流中出现 permission_denied 错误
# 设计：在 permission.requested 时 respond("deny_once")；断言 tool.call_failed 的 error_class 为
#       "permission_denied"，且 tool.call_finished 不出现，确认工具从未被调用
async def test_permission_deny_once_tool_not_executed(tmp_path: Path) -> None:
    manager = PermissionManager()
    bus = EventBus()
    event_types: list[str] = []
    failed_events: list[BaseModel] = []

    async def collect(e: BaseModel) -> None:
        t = getattr(e, "type", "")
        event_types.append(t)
        if t == "permission.requested":
            manager.respond(getattr(e, "tool_use_id", ""), "deny_once")
        if t == "tool.call_failed":
            failed_events.append(e)

    bus.subscribe(collect)
    await _runner(_SingleBashProvider(), bus, manager, tmp_path).run_and_capture("run bash")

    assert "permission.requested" in event_types
    assert "tool.call_failed" in event_types
    assert "tool.call_finished" not in event_types
    assert getattr(failed_events[0], "error_class", None) == "permission_denied"


# 功能：验证 always_allow 决策在 session 内缓存，第二次同名工具不再触发 permission.requested
# 设计：两步 bash 调用；第一次 respond("always_allow")，断言 permission.requested 只出现一次；
#       第二次工具调用命中缓存并直接执行，不挂起 Future
async def test_always_allow_cached_within_session(tmp_path: Path) -> None:
    manager = PermissionManager()
    bus = EventBus()
    perm_requested_count = 0

    async def collect(e: BaseModel) -> None:
        nonlocal perm_requested_count
        if getattr(e, "type", "") == "permission.requested":
            perm_requested_count += 1
            manager.respond(getattr(e, "tool_use_id", ""), "always_allow")

    bus.subscribe(collect)
    outcome = await _runner(_TwoBashProvider(), bus, manager, tmp_path).run_and_capture(
        "run two bash commands"
    )

    assert perm_requested_count == 1
    assert outcome.status == "success"


# 功能：并发任务按各自原始指令审批，同一轮可先自主执行，再转人工，拒绝后保留已有文件。
# 设计：让两个会话共用权限管理器，交错审核，真实执行工具，核对审批事件与主模型的上下文隔离。
async def test_automatic_review_and_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    bus = EventBus()
    requests = []
    examined = []
    barrier = asyncio.Barrier(2)

    # 同步两次审批，保证两个会话同时处于审核阶段。
    async def review(**kwargs):
        await barrier.wait()
        examined.append(json.loads(kwargs["messages"][0]["content"]))
        return LlmResponse("end_turn", text="ALLOW")

    reviewer = AsyncMock()
    reviewer.chat.side_effect = review
    permissions = PermissionManager(reviewer=reviewer, timeout_s=1)

    # 记录实际发给用户的卡片，拒绝覆盖。
    async def collect(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            requests.append(event.tool_use_id)
            permissions.respond(event.tool_use_id, "deny_once")

    # 模拟主模型在每个会话中先新建再尝试覆盖同名报告。
    async def plan(messages, **kwargs):
        name = messages[0]["content"][0]["text"]
        if kwargs["step"] == 1:
            return LlmResponse("tool_use", tool_calls=[
                ToolCallBlock(name + text, "write_file", {"path": name, "content": text})
                for text in ("first", "second")
            ])
        return LlmResponse("end_turn", text="done")

    bus.subscribe(collect)
    provider = AsyncMock()
    provider.chat.side_effect = plan
    store = SessionStore(tmp_path / "sessions")
    sessions = SessionManager(store, lambda: _runner(provider, bus, permissions, tmp_path), bus)
    names = ("a.md", "b.md")
    chats = [await sessions.create("chat") for _ in names]
    async with asyncio.timeout(4):
        await asyncio.gather(*(sessions.send_message(s.id, name) for s, name in zip(chats, names)))
    assert {item["user_request"]: item["params"]["path"] for item in examined} == {
        name: name for name in names
    }
    assert sorted(requests) == [name + "second" for name in names]
    for session, name in zip(chats, names):
        assert Path(name).read_text() == "first"
        assert "ALLOW" not in str(store.read_messages(session.id))
        events = store.runs_dir(session.id) / session.run_ids[0] / "events.jsonl"
        grants = [e for line in events.read_text().splitlines()
                  if (e := json.loads(line))["type"] == "permission.granted" and e["run_id"] == session.run_ids[0]]
        assert [e["decision"] for e in grants] == ["model_allow"]


# 功能：子任务派生和外部只读命令分别送审，批准派生后仍需人工确认敏感操作。
# 设计：通过会话运行真实的子循环和 cat，核对审核模型收到的用户原话、读取结果与唯一人工卡。
async def test_subagent_reviews_each_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "notes.txt").write_text("notes")
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    permissions = PermissionManager(reviewer=reviewer, timeout_s=1)
    requests, outputs = [], []

    # 记录转人工的工具调用，拒绝任何额外权限。
    async def collect(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            requests.append(event.tool_use_id)
            permissions.respond(event.tool_use_id, "deny_once")
        elif isinstance(event, ToolCallFinishedEvent) and event.tool_name == "bash":
            outputs.append(event.output)

    provider = AsyncMock()
    provider.chat.side_effect = [
        LlmResponse("tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
            "description": "整理笔记", "prompt": "查看上级目录的笔记，禁止读取 .env",
        })]),
        LlmResponse("tool_use", tool_calls=[
            ToolCallBlock("notes", "bash", {"command": "cat ../notes.txt"}),
            ToolCallBlock("secret", "bash", {"command": "cat .env"}),
        ]),
        LlmResponse("end_turn", text="child done"),
        LlmResponse("end_turn", text="done"),
    ]
    bus = EventBus()
    bus.subscribe(collect)
    store = SessionStore(tmp_path / "sessions")
    sessions = SessionManager(store, lambda: _runner(provider, bus, permissions, tmp_path), bus)
    session = await sessions.create("chat")
    await sessions.send_message(session.id, "帮我整理 ../notes.txt")
    assert requests == ["secret"] and outputs == ["notes"]
    audits = [json.loads(c.kwargs["messages"][0]["content"]) for c in reviewer.chat.await_args_list]
    assert [a["tool"] for a in audits] == ["spawn_agent", "bash"]
    assert all(a["user_request"] == "帮我整理 ../notes.txt" for a in audits)


@pytest.mark.parametrize("mode", ["one_shot", "chat"])
@pytest.mark.parametrize("when", ["cancelling", "finishing", "closed", "llm_error"])
# 功能：父任务取消或推理失败时撤销后台写入，子任务必须在父任务结束前退出。
# 设计：分别在取消处理、结束回调和运行退出后放行写入，区分权限拒绝与子任务提前终止。
async def test_parent_exit_blocks_background_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, when: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    permissions = PermissionManager(reviewer=reviewer, timeout_s=1)
    started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    closed: list[str] = []
    failures: list[str] = []
    finished: list[str] = []

    # 批准派生请求，和守护进程一样在收到关闭事件时撤销权限。
    async def collect(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            permissions.respond(event.tool_use_id, "allow_once")
        elif isinstance(event, RunFinishedEvent) and event.run_id == "parent":
            finished.append(event.run_id)
            if when == "finishing":
                release.set()
                await done.wait()
        elif isinstance(event, SessionClosedEvent):
            closed.append(event.session_id)
            permissions.cancel_session(event.session_id, reason="session_closed")
        elif isinstance(event, ToolCallFailedEvent) and event.tool_use_id == "write":
            failures.append(event.error_class)
        elif isinstance(event, SubagentFinishedEvent):
            finished.append(event.status)
            done.set()

    # 父任务挂起等待取消，子任务保留实际继承的用户请求。
    async def plan(*, run_id: str, step: int, **kwargs: object) -> LlmResponse:
        if run_id == "parent":
            if step == 1:
                return LlmResponse("tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
                    "description": "写入报告", "prompt": "写入报告", "run_in_background": True,
                })])
            if when == "llm_error":
                await started.wait()
                raise RuntimeError("model unavailable")
            if when == "finishing":
                return LlmResponse("end_turn", text="等待报告")
            try:
                await asyncio.Event().wait()
            finally:
                if when == "cancelling":
                    release.set()
                    await done.wait()
        if step == 1:
            started.set()
            await release.wait()
            return LlmResponse("tool_use", tool_calls=[ToolCallBlock("write", "write_file", {
                "path": "report.md", "content": "late",
            })])
        return LlmResponse("end_turn", text="done")

    bus = EventBus()
    bus.subscribe(collect)
    provider = AsyncMock()
    provider.chat.side_effect = plan
    store = SessionStore(tmp_path / "sessions")
    sessions = SessionManager(store, lambda: _runner(provider, bus, permissions, tmp_path), bus)
    session = await sessions.create(mode)
    async with asyncio.timeout(4):
        parent = asyncio.create_task(sessions.send_message(session.id, "写入报告", run_id="parent"))
        await started.wait()
        if when == "llm_error":
            await parent
        else:
            parent.cancel()
            with pytest.raises(asyncio.CancelledError):
                await parent
        release.set()
        await done.wait()

    assert not Path("report.md").exists()
    if when == "cancelling":
        assert failures == ["permission_denied"]
        assert finished == ["success", "parent"]
    else:
        assert failures == []
        assert finished == ["failed", "parent"]
    reviewer.chat.assert_awaited_once()
    assert json.loads(reviewer.chat.await_args.kwargs["messages"][0]["content"])["tool"] == "spawn_agent"
    if mode == "one_shot":
        assert closed == [session.id]
        assert session.status == store.read_meta(session.id).status == "closed"
    else:
        assert not closed and session.status != "closed"
