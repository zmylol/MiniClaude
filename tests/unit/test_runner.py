from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import (
    LlmTokenEvent,
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    RunProgressEvent,
    SubagentFinishedEvent,
    ToolCallStartedEvent,
)
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session.model import Session
from mini_claude.core.session.store import SessionStore
from mini_claude.core.tools.base import ToolResult

# --- mock provider -----------------------------------------------------------


class _EndTurnProvider:
    """Immediately returns end_turn; no API calls made."""

    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        return LlmResponse(stop_reason="end_turn", text="done")


class _LoopingProvider:
    """Always returns tool_use with an unknown tool to exhaust max_steps."""

    def __init__(self) -> None:
        self._call = 0

    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        self._call += 1
        tc = ToolCallBlock(id=f"t{self._call}", name="unknown_tool", input={})
        return LlmResponse(stop_reason="tool_use", tool_calls=[tc])


class _CapturingProvider:
    # 初始化捕获型 provider，保存固定响应
    def __init__(self, response: LlmResponse) -> None:
        self.response = response
        self.messages: list[dict[str, object]] = []
        self.system: str | None = None

    # 捕获本次 LLM 调用的 messages 和 system prompt
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        self.messages = [dict(m) for m in messages]
        self.system = system
        return self.response


# --- helpers -----------------------------------------------------------------


def _config(max_steps: int = 5) -> MiniConfig:
    cfg = MiniConfig()
    cfg.agent.max_steps = max_steps
    return cfg


async def _run(
    goal: str = "test goal",
    *,
    provider: object | None = None,
    config: MiniConfig | None = None,
    tmp_path: Path,
) -> list[BaseModel]:
    collected: list[BaseModel] = []

    async def _collect(e: BaseModel) -> None:
        collected.append(e)

    cfg = config or _config()
    runner = AgentRunner(
        cfg,
        provider=provider or _EndTurnProvider(),  # type: ignore[arg-type]
        extra_handlers=[_collect],
        runs_dir=tmp_path,
    )
    await runner.run(goal)
    return collected


# --- tests -------------------------------------------------------------------


# 功能：验证 run 开始时发布携带正确 goal 的 run.started 事件
# 设计：用 extra_handlers 收集事件，而非从 events.jsonl 读取，避免文件 I/O 耦合；聚焦 runner 层的事件发布职责
async def test_run_started_event_published(tmp_path: Path) -> None:
    events = await _run(goal="my goal", tmp_path=tmp_path)
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "run.started" in types
    started = next(e for e in events if e.type == "run.started")  # type: ignore[attr-defined]
    assert started.goal == "my goal"  # type: ignore[attr-defined]


# 功能：验证成功完成时发布 status=success 的 run.finished 事件
# 设计：EndTurnProvider 触发最短成功路径，聚焦 runner 层对任何终止路径都能保证发布 finished 事件
async def test_run_finished_event_published_on_success(tmp_path: Path) -> None:
    events = await _run(tmp_path=tmp_path)
    finished = next(
        (e for e in events if e.type == "run.finished"), None  # type: ignore[attr-defined]
    )
    assert finished is not None
    assert finished.status == "success"  # type: ignore[attr-defined]


# 功能：受阻的任务将 blocked 和原因传递给订阅者
# 设计：用提前结束的模型回复走完整 runner 路径，确认事件与返回的结果一致
async def test_incomplete_run_publishes_blocked(tmp_path: Path) -> None:
    text = "[未完成] 浏览器连接需要审批。"
    provider = _CapturingProvider(LlmResponse(stop_reason="end_turn", text=text))
    runner = AgentRunner(_config(), provider=provider, runs_dir=tmp_path)
    outcome = await runner.run_and_capture("连接浏览器")
    assert (outcome.status, outcome.reason, outcome.result) == ("blocked", "incomplete", text)
    path = next(tmp_path.rglob("events.jsonl"))
    finished = json.loads(path.read_text().splitlines()[-1])
    assert finished["type"] == "run.finished"
    assert (finished["status"], finished["reason"]) == ("blocked", "incomplete")


# 功能：验证步数耗尽时 run.finished 携带 failed 状态和正确的失败原因
# 设计：LoopingProvider + max_steps=2 触发失败路径，确认 runner 在失败终止路径同样发布 finished 事件
async def test_run_finished_event_published_on_max_steps(tmp_path: Path) -> None:
    events = await _run(
        provider=_LoopingProvider(),
        config=_config(max_steps=2),
        tmp_path=tmp_path,
    )
    finished = next(e for e in events if e.type == "run.finished")  # type: ignore[attr-defined]
    assert finished.status == "failed"  # type: ignore[attr-defined]
    assert finished.reason == "exceeded_max_steps"  # type: ignore[attr-defined]


# 功能：验证 events.jsonl 第一行为 run.started、最后一行为 run.finished
# 设计：从 tmp_path 递归查找 events.jsonl 并按行解析，因为 events.jsonl 是 S1 的核心产物，首尾事件是完整性的最低要求
async def test_events_jsonl_created_with_started_and_finished(tmp_path: Path) -> None:
    await _run(tmp_path=tmp_path)
    jsonl_files = list(tmp_path.rglob("events.jsonl"))
    assert len(jsonl_files) == 1
    lines = [json.loads(ln) for ln in jsonl_files[0].read_text().splitlines() if ln]
    event_types = [e["type"] for e in lines]
    assert event_types[0] == "run.started"
    assert event_types[-1] == "run.finished"


# 功能：验证 runner 在 runs_dir 下创建以 run_id 命名的子目录并写入 events.jsonl
# 设计：检查 tmp_path 下只有一个子目录且该目录包含 events.jsonl，确认目录结构约定（runs/<run_id>/events.jsonl）
async def test_run_creates_run_subdirectory(tmp_path: Path) -> None:
    await _run(tmp_path=tmp_path)
    subdirs = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert len(subdirs) == 1
    assert (subdirs[0] / "events.jsonl").exists()


# 功能：验证通过 extra_handlers 注入的回调能收到所有事件
# 设计：注入第二个收集器，确认 extra_handlers 机制有效；这是测试代码注入 mock 观察器、生产代码接入 StdoutPrinter 的同一扩展点
async def test_extra_handlers_receive_events(tmp_path: Path) -> None:
    secondary: list[BaseModel] = []

    async def _second(e: BaseModel) -> None:
        secondary.append(e)

    cfg = _config()
    runner = AgentRunner(
        cfg,
        provider=_EndTurnProvider(),  # type: ignore[arg-type]
        extra_handlers=[_second],
        runs_dir=tmp_path,
    )
    await runner.run("goal")
    assert len(secondary) > 0


# 功能：验证 config.agent.max_steps 被正确传递给 AgentLoop，控制 LLM 调用次数上限
# 设计：用 LoopingProvider 的调用次数反推 max_steps 是否生效，不依赖内部状态检查，从行为角度验证配置传递
async def test_config_max_steps_passed_to_loop(tmp_path: Path) -> None:
    provider = _LoopingProvider()
    await _run(provider=provider, config=_config(max_steps=3), tmp_path=tmp_path)
    assert provider._call == 3


# 功能：验证 run.started 和 run.finished 事件使用相同且非空的 run_id
# 设计：同时检查两个事件的 run_id 字段，确认 runner 在整个 run 生命周期使用同一个 run_id
async def test_run_id_embedded_in_started_event(tmp_path: Path) -> None:
    events = await _run(tmp_path=tmp_path)
    started = next(e for e in events if e.type == "run.started")  # type: ignore[attr-defined]
    finished = next(e for e in events if e.type == "run.finished")  # type: ignore[attr-defined]
    assert started.run_id == finished.run_id  # type: ignore[attr-defined]
    assert len(started.run_id) > 0  # type: ignore[attr-defined]


# 功能：验证注入外部 EventBus 时，runner 使用该 bus 而不自建，外部订阅者能收到所有事件
# 设计：显式传入 EventBus 实例并订阅收集器，确认 runner 不再内部新建 bus（否则外部订阅者收不到事件）；
#       这是 CoreApp 注入全局 bus 的核心行为，单元测试级别验证可避免集成测试的守护进程依赖
async def test_injected_bus_receives_events(tmp_path: Path) -> None:
    from mini_claude.core.events.bus import EventBus

    external_bus = EventBus()
    collected: list[object] = []

    async def collect(e: object) -> None:
        collected.append(e)

    external_bus.subscribe(collect)

    runner = AgentRunner(
        _config(),
        bus=external_bus,
        provider=_EndTurnProvider(),  # type: ignore[arg-type]
        runs_dir=tmp_path,
    )
    await runner.run("goal")

    types = [e.type for e in collected]  # type: ignore[attr-defined]
    assert "run.started" in types
    assert "run.finished" in types


# 功能：验证 session run 会从 thread.jsonl 预填 messages，并把 notes 注入 system prompt
# 设计：用 CapturingProvider 截获 LLM 入参，不触发真实 API；同时断言 run 目录写到 session/runs 下
async def test_session_history_and_notes_injected(tmp_path: Path) -> None:
    from mini_claude.core.session.model import Session
    from mini_claude.core.session.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    session = Session(
        id="sess-1",
        mode="chat",
        status="active",
        title="",
        created_at="t",
        updated_at="t",
    )
    store.write_meta(session)
    store.append_message("sess-1", "user", "remember python")
    store.append_note("sess-1", "Python 3.12", "run-old")

    provider = _CapturingProvider(LlmResponse(stop_reason="end_turn", text="done"))
    runner = AgentRunner(_config(), provider=provider, runs_dir=tmp_path / "runs")

    await runner.run_and_capture("remember python", run_id="run-new", session=session, store=store)

    message, = provider.messages
    assert message["role"] == "user"
    assert message["content"][0] == {"type": "text", "text": "remember python"}
    assert "## Step budget" not in str(store.read_messages(session.id))
    assert provider.system is not None
    assert "Python 3.12" in provider.system
    assert (store.runs_dir("sess-1") / "run-new" / "events.jsonl").exists()
    assert not (tmp_path / "runs" / "run-new").exists()


# 功能：后台执行期间主任务继续工作，完成后只提醒一次，正文由主模型主动取回。
# 设计：让两个子任务等主模型执行独立步骤后再一起结束，核对成功和受阻状态、请求副本及落盘历史。
async def test_background_result_reminders(tmp_path: Path) -> None:
    release, finished = asyncio.Event(), asyncio.Event()
    statuses: dict[str, str] = {}
    requests: list[list[dict[str, Any]]] = []

    # 在两个子任务都发出完成事件后再结束主模型的独立步骤。
    async def receive(event: BaseModel) -> None:
        if isinstance(event, SubagentFinishedEvent):
            statuses[event.run_id] = event.status
            if len(statuses) == 2:
                finished.set()

    # 子任务只在主模型发起第二次请求后才能完成。
    async def reply(*, messages: list[dict[str, Any]], run_id: str, step: int, **_: Any) -> LlmResponse:
        if run_id != "main":
            await release.wait()
            return LlmResponse("end_turn", text=messages[0]["content"][0]["text"])
        requests.append(messages)
        if step == 1:
            return LlmResponse("tool_use", tool_calls=[
                ToolCallBlock(str(i), "spawn_agent", {
                    "description": "核对", "prompt": text, "run_in_background": True,
                }) for i, text in enumerate(("result A", "[未完成] result B"))
            ])
        if step == 2:
            release.set()
            await finished.wait()
            return LlmResponse("tool_use", tool_calls=[ToolCallBlock("list", "task_list", {})])
        if step == 3:
            return LlmResponse("tool_use", tool_calls=[
                ToolCallBlock(rid, "agent_result", {"run_id": rid}) for rid in statuses
            ])
        return LlmResponse("end_turn", text="已核对")

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(_config(6), provider=provider, extra_handlers=[receive])
    store = SessionStore(tmp_path)
    session = Session(id="chat", mode="chat", status="active", title="", created_at="t", updated_at="t")
    store.append_message(session.id, "user", "核对")
    async with asyncio.timeout(2):
        result = await runner.run_and_capture("核对", run_id="main", session=session, store=store)
    assert result.status == "success" and len(requests) == 4
    assert set(statuses.values()) == {"success", "blocked"}
    notes = [request[-1]["content"][-1]["text"] for request in requests]
    for rid, status in statuses.items():
        call = f"agent_result(run_id='{rid}')"
        assert call in notes[2] and status in notes[2]
        assert sum(note.count(call) for note in notes) == 1
        assert call not in str(store.read_messages(session.id))
    assert "result A" not in notes[2] and "result B" not in notes[2]
    assert requests[3][:-2] == requests[2]
    assert {b["content"] for b in requests[3][-1]["content"][:-1]} == {"result A", "[未完成] result B"}


@pytest.mark.parametrize("empty_turn", [False, True])
# 功能：等待中的空回复不丢失已完成的提醒，压缩后只重发尚未取回的结果。
# 设计：分别让两个子任务同时或先后结束，取回第一个时触发真实压缩，检查第二个仍可领取。
async def test_background_reminders_after_compaction(tmp_path: Path, empty_turn: bool) -> None:
    children: list[str] = []
    notes: list[str] = []
    release = asyncio.Event()
    retrieve = 4 if empty_turn else 3

    # 用不含编号的摘要模拟压缩器，避免模型从摘要中猜到任务编号。
    async def reply(*, run_id: str, step: int, messages: list[dict[str, Any]], **_: Any) -> LlmResponse:
        if run_id == "compact":
            return LlmResponse("end_turn", text="已取回第一份结果")
        if run_id == "main:progress":
            return LlmResponse("end_turn", text="核对中")
        if run_id != "main":
            children.append(run_id)
            if empty_turn and len(children) == 2:
                await release.wait()
            return LlmResponse("end_turn", text=run_id)
        notes.append(messages[-1]["content"][-1]["text"])
        if step == 1:
            return LlmResponse("tool_use", [
                ToolCallBlock(uid, "spawn_agent", {
                    "description": uid, "prompt": uid, "run_in_background": True,
                }) for uid in ("a", "b")
            ])
        if step == 2:
            return LlmResponse("end_turn", text="等待任务")
        if empty_turn and step == 3:
            release.set()
            return LlmResponse("end_turn")
        if step in (retrieve, retrieve + 1):
            return LlmResponse("tool_use", [
                ToolCallBlock(f"get-{step}", "agent_result", {"run_id": children[step - retrieve]}),
            ], usage=UsageStats(100, 10, context_pct=0.9) if step == retrieve else None)
        return LlmResponse("end_turn", text=messages[-1]["content"][0]["content"])

    provider = AsyncMock()
    provider.chat.side_effect = reply
    config = _config(6)
    config.compaction.auto_threshold = 0.8
    runner = AgentRunner(config, provider=provider, runs_dir=tmp_path)
    async with asyncio.timeout(2):
        result = await runner.run_and_capture("核对", run_id="main")
    first, second = children
    assert first in notes[retrieve - 1] and second in notes[retrieve - 1]
    assert first not in notes[retrieve] and second in notes[retrieve]
    assert result.result == second


@pytest.mark.parametrize("mode", ["idle", "early_query", "mixed_query", "last_tool_step"])
# 功能：空闲、过早查结果或即将用完工具预算时，挂起主循环和进度汇报，完成后才恢复。
# 设计：子任务等待多个汇报周期，核对唤醒请求的提示内容和取回结果，排除多余推理和提前结束。
async def test_resume_on_background_completion(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mini_claude.core.progress._REPORT_SECONDS", 0.01)
    idle = asyncio.Event()
    get_step = 2 if mode == "last_tool_step" else 3
    child_id = ""
    notes = []
    reports = []
    started = []

    # 记录真实执行的工具，提前查结果的请求不应进入总线或进度汇报。
    async def receive(event: BaseModel) -> None:
        if isinstance(event, ToolCallStartedEvent):
            started.append(event.tool_use_id)

    # 模拟模型暂停或试图轮询，收到完成提示后才取回结果。
    async def reply(*, run_id: str, messages: list[dict[str, Any]], step: int, **_: Any) -> LlmResponse:
        nonlocal child_id
        if run_id == "main:progress":
            reports.append(step)
            return LlmResponse("end_turn", text="正在检查")
        if run_id != "main":
            child_id = run_id
            if mode != "last_tool_step":
                await idle.wait()
            await asyncio.sleep(0.04)
            return LlmResponse("end_turn", text="子任务结果")
        notes.append(messages[-1]["content"][-1]["text"])
        if step == 1:
            return LlmResponse("tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
                "description": "检查", "prompt": "检查", "run_in_background": True,
            })])
        if step == get_step:
            return LlmResponse("tool_use", tool_calls=[ToolCallBlock("get", "agent_result", {"run_id": child_id})])
        if step == 2:
            idle.set()
            if mode == "idle":
                return LlmResponse("end_turn", text="等待检查结果")
            rid = messages[-1]["content"][0]["content"].split("run_id=")[1].split(".")[0]
            calls = [ToolCallBlock("early", "agent_result", {"run_id": rid})]
            if mode == "mixed_query":
                calls.append(ToolCallBlock("list", "task_list", {}))
            return LlmResponse("tool_use", tool_calls=calls)
        return LlmResponse("end_turn", text=messages[-1]["content"][0]["content"])

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(
        _config(3 if mode == "last_tool_step" else 6), provider=provider,
        runs_dir=tmp_path, extra_handlers=[receive],
    )
    async with asyncio.timeout(2):
        result = await runner.run_and_capture("检查", run_id="main")
    assert len(notes) == get_step + 1 and f"agent_result(run_id='{child_id}')" in notes[get_step - 1]
    assert result.result == "子任务结果" and not reports
    assert started == (["spawn", "list", "get"] if mode == "mixed_query" else ["spawn", "get"])


@pytest.mark.parametrize("override", [None, "按三阶段工作流协调任务"])
# 功能：普通会话和技能都有调度规则，提前取结果不影响同批工具或主模型的下一步。
# 设计：子任务必须等父模型做完独立工作才可结束，核对每个调用的回执、通知时机与系统前缀。
async def test_early_result_does_not_block_independent_work(tmp_path: Path, override: str | None) -> None:
    release = asyncio.Event()
    requests = []

    # 第二步夹带提前查询，第三步仍能做独立工作并释放子任务。
    async def reply(*, run_id: str, step: int, messages: list[dict[str, Any]], system: str, **_: Any) -> LlmResponse:
        if run_id == "main:progress":
            return LlmResponse("end_turn", text="核对中")
        if run_id != "main":
            await release.wait()
            return LlmResponse("end_turn", text="核对完毕")
        requests.append((system, messages[-1]["content"]))
        if step == 1:
            return LlmResponse("tool_use", [ToolCallBlock("spawn", "spawn_agent", {
                "description": "核对", "prompt": "核对", "run_in_background": True,
            })])
        rid = requests[1][1][0]["content"].split("run_id=")[1].split(".")[0]
        if step == 2:
            return LlmResponse("tool_use", [
                ToolCallBlock("early", "agent_result", {"run_id": rid}),
                ToolCallBlock("create", "task_create", {"subject": "整理数据"}),
            ])
        if step == 3:
            release.set()
            return LlmResponse("end_turn", text="等待核对")
        if step == 4:
            return LlmResponse("tool_use", [ToolCallBlock("get", "agent_result", {"run_id": rid})])
        return LlmResponse("end_turn", text=messages[-1]["content"][0]["content"])

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(_config(6), provider=provider, runs_dir=tmp_path)
    async with asyncio.timeout(2):
        outcome = await runner.run_and_capture("整理数据", run_id="main", system_prompt_override=override)
    assert outcome.result == "核对完毕"
    early, create, note = requests[2][1]
    assert early["tool_use_id"] == "early" and early.get("is_error") and "reminder" in early["content"]
    assert create["tool_use_id"] == "create" and "整理数据" in create["content"]
    assert "agent_result(" not in note["text"] and "agent_result(" in requests[3][1][-1]["text"]
    system, = {s for s, _ in requests}
    assert "Do not poll" in system and "agent_result" in system and "waiting" in system
    assert override is None or override in system


@pytest.mark.parametrize(("steps", "allowed"), [(2, None), (5, ["spawn_agent"])])
# 功能：工具白名单或剩余步数不允许取回结果时，不启动无人接收的后台任务。
# 设计：模拟最后一个工具步骤和仅开放派生的技能，核对错误回执和模型调用次数。
async def test_background_spawn_requires_retrieval(tmp_path: Path, steps: int, allowed: list[str] | None) -> None:
    provider = AsyncMock()
    provider.chat.side_effect = [
        LlmResponse("tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
            "description": "检查", "prompt": "检查", "run_in_background": True,
        })]),
        LlmResponse("end_turn", text="[未完成] 无法取回结果"),
    ]
    runner = AgentRunner(_config(steps), provider=provider, runs_dir=tmp_path)
    await runner.run_and_capture("检查", run_id="main", tool_whitelist=allowed)
    block = provider.chat.await_args_list[1].kwargs["messages"][-1]["content"][0]
    assert block.get("is_error") and "agent_result" in block["content"]
    assert provider.chat.await_count == 2 and [path.name for path in tmp_path.iterdir()] == ["main"]


# 功能：连续三轮沉默后，后台汇报与第四次主请求并行，只有主模型的自发文字进入历史。
# 设计：两次请求通过事件互相等待，串行实现会超时；同时检查汇报输入范围、独立事件流和落盘内容。
async def test_async_progress_isolated_from_main_request(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session = Session(id="chat", mode="chat", status="active", title="", created_at="t", updated_at="t")
    store.append_message(session.id, "user", "查看任务")
    main_started = asyncio.Event()
    reported = asyncio.Event()
    events: list[BaseModel] = []
    update = "已查询任务列表，正在核对进度。"
    spontaneous = "还有一项待核实。"

    # 只有面向用户的完整汇报才能释放主请求。
    async def receive(event: BaseModel) -> None:
        events.append(event)
        if isinstance(event, RunProgressEvent):
            reported.set()

    # 第四步与后台生成互相等待，主请求还会主动输出正文和工具调用。
    async def reply(*, bus: EventBus, step: int, run_id: str, **_: Any) -> LlmResponse:
        if run_id != "r":
            await main_started.wait()
            await bus.publish(LlmTokenEvent(run_id=run_id, token="草稿", ts="t"))
            return LlmResponse(stop_reason="end_turn", text=update)
        if step == 5:
            return LlmResponse(stop_reason="end_turn", text="全部完成")
        if step == 4:
            main_started.set()
            await reported.wait()
            await bus.publish(LlmTokenEvent(run_id=run_id, token=spontaneous, ts="t"))
        return LlmResponse(
            stop_reason="tool_use", text=spontaneous if step == 4 else "",
            tool_calls=[ToolCallBlock(str(step), "task_list", {"private": "secret"})],
            thinking_blocks=[{"type": "thinking", "thinking": "private-thought", "signature": "sig"}],
        )

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(_config(max_steps=6), provider=provider, extra_handlers=[receive])
    async with asyncio.timeout(2):
        result = await runner.run_and_capture("查看任务", run_id="r", session=session, store=store)
    assert result.result == "全部完成"
    assert [e.message for e in events if isinstance(e, RunProgressEvent)] == [update]
    assert [e.token for e in events if isinstance(e, LlmTokenEvent)] == [spontaneous]
    requests = [call.kwargs for call in provider.chat.await_args_list]
    side, = [r for r in requests if r["run_id"] != "r"]
    assert not side["tool_schemas"] and side["max_tokens"] == 256
    assert "查看任务" in str(side["messages"]) and "task_list" in str(side["messages"])
    assert "secret" not in str(side) and "private-thought" not in str(side)
    for request in requests:
        if request["run_id"] == "r":
            assert "## Progress update" not in request["system"]
            assert update not in str(request["messages"])
    history = str(SessionStore(tmp_path).read_messages(session.id))
    assert update not in history and spontaneous in history and "全部完成" in history
    assert update in (store.runs_dir(session.id) / "r" / "events.jsonl").read_text()


@pytest.mark.parametrize("finish", ["text", "end", "error", "cancel", "slow_cleanup"])
# 功能：主模型沉默时即使一次请求还没结束也能触发汇报，主模型开口或任务退出时取消迟到的汇报。
# 设计：缩短独立定时器，用事件确定并发顺序，分别验证失败隔离、流式抢先、正常完成和取消。
async def test_progress_during_long_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str,
) -> None:
    monkeypatch.setattr("mini_claude.core.progress._REPORT_SECONDS", 0.01)
    started = asyncio.Event()
    stopped = asyncio.Event()
    finished = asyncio.Event()

    # 令独立请求卡在主模型之外，验证主流程无需等待汇报完成。
    async def reply(*, run_id: str, bus: EventBus, **_: Any) -> LlmResponse:
        if run_id != "r":
            started.set()
            try:
                if finish == "error":
                    raise RuntimeError("unavailable")
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if finish != "slow_cleanup":
                    raise
                await finished.wait()
                return LlmResponse(stop_reason="end_turn", text="过时的汇报")
            finally:
                stopped.set()
        await started.wait()
        if finish == "text":
            await bus.publish(LlmTokenEvent(run_id=run_id, token="回答", ts="t"))
            await stopped.wait()
        elif finish == "cancel":
            raise asyncio.CancelledError()
        return LlmResponse(stop_reason="end_turn", text="回答")

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(_config(), provider=provider, runs_dir=tmp_path)
    async with asyncio.timeout(2):
        if finish == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await runner.run("检查", run_id="r")
        else:
            result = await runner.run_and_capture("检查", run_id="r")
            assert result.status == "success" and result.result == "回答"
        finished.set()
        await stopped.wait()
    assert stopped.is_set() and provider.chat.await_count == 2
    assert "run.progress" not in (tmp_path / "r" / "events.jsonl").read_text()


# 功能：审批期间不汇报，获批之后同一长任务可以多次触发定时汇报。
# 设计：模拟工具审批事件并让主流程等待两次独立汇报，验证定时器的暂停、恢复和重置。
async def test_progress_resumes_after_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.progress._REPORT_SECONDS", 0.01)
    updates: asyncio.Queue[str] = asyncio.Queue()

    # 只收集对外发布的汇报。
    async def receive(event: BaseModel) -> None:
        if isinstance(event, RunProgressEvent):
            updates.put_nowait(event.message)

    # 在同一次主请求内模拟等待审批和后续长操作。
    async def reply(*, run_id: str, bus: EventBus, **_: Any) -> LlmResponse:
        if run_id != "r":
            return LlmResponse(stop_reason="end_turn", text="正在处理")
        await bus.publish(PermissionRequestedEvent(
            run_id=run_id, tool_use_id="t", tool_name="bash", params={},
            param_preview="", session_id="s", ts="t",
        ))
        await asyncio.sleep(0.03)
        assert updates.empty()
        await bus.publish(PermissionGrantedEvent(
            run_id=run_id, tool_use_id="t", decision="allow_once", ts="t",
        ))
        await updates.get()
        await updates.get()
        return LlmResponse(stop_reason="end_turn", text="完成")

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(_config(), provider=provider, runs_dir=tmp_path, extra_handlers=[receive])
    async with asyncio.timeout(1):
        result = await runner.run_and_capture("检查", run_id="r")
    assert result.status == "success" and provider.chat.await_count == 3


@pytest.mark.parametrize(("nested", "background_at", "decision"), [
    (False, None, "allow_once"), (True, None, "deny_once"), (True, None, "timeout"),
    (False, "检查", "deny_once"), (True, "检查", "deny_once"), (True, "转交", "deny_once"),
])
# 功能：前台子任务等待审批时暂停主任务汇报，批准、拒绝或超时后恢复，后台分支不影响计时。
# 设计：真实派生子任务并挂起写入审批，记录等待期间的模型请求，审批后让子任务等到下一次汇报才返回。
async def test_progress_during_subagent_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
    background_at: str | None, decision: str,
) -> None:
    monkeypatch.setattr("mini_claude.core.progress._REPORT_SECONDS", 0.01)
    permissions = PermissionManager(timeout_s=0.04)
    reported = asyncio.Event()
    child_done = asyncio.Event()
    during_wait: list[bool] = []

    # 放行派生请求，并让写入审批跨过多个汇报周期。
    async def receive(event: BaseModel) -> None:
        if isinstance(event, PermissionRequestedEvent):
            if event.tool_name == "spawn_agent":
                permissions.respond(event.tool_use_id, "allow_once")
                return
            reported.clear()
            if decision != "timeout":
                if background_at is None:
                    await asyncio.sleep(0.04)
                else:
                    await reported.wait()
                permissions.respond(event.tool_use_id, decision)
        elif isinstance(event, (PermissionGrantedEvent, PermissionDeniedEvent)) and event.tool_use_id == "write":
            during_wait.append(reported.is_set())
            reported.clear()

    # 在后台分支完成前保留主任务，确保前后台均有同样的汇报机会。
    async def reply(*, messages: list[dict[str, Any]], run_id: str, step: int, **_: Any) -> LlmResponse:
        if run_id == "r:progress":
            reported.set()
            return LlmResponse(stop_reason="end_turn", text="完成")
        goal = messages[0]["content"][0]["text"]
        if step == 1:
            if goal == "写入":
                tool = ToolCallBlock("write", "write_file", {
                    "path": str(tmp_path / "result"), "content": "ok",
                })
            else:
                tool = ToolCallBlock(run_id, "spawn_agent", {
                    "description": "检查", "prompt": "转交" if nested and run_id == "r" else "写入",
                    "run_in_background": goal == background_at,
                })
            return LlmResponse(stop_reason="tool_use", tool_calls=[tool])
        elif goal == "写入":
            await reported.wait()
            child_done.set()
        elif run_id == "r":
            await child_done.wait()
        return LlmResponse(stop_reason="end_turn", text="完成")

    provider = AsyncMock()
    provider.chat.side_effect = reply
    runner = AgentRunner(
        _config(), provider=provider, permission_manager=permissions,
        runs_dir=tmp_path, extra_handlers=[receive],
    )
    async with asyncio.timeout(2):
        result = await runner.run_and_capture("检查", run_id="r")
    assert result.status == "success"
    assert during_wait == [background_at is not None]


# 功能：验证 session run 中注册了 note_save，工具调用会写入 notes.md
# 设计：mock provider 第一步请求 note_save、第二步 end_turn，覆盖 runner→registry→tool invocation 的完整路径
async def test_session_registers_note_save_tool(tmp_path: Path) -> None:
    from mini_claude.core.session.model import Session
    from mini_claude.core.session.store import SessionStore

    class _NoteProvider:
        # 初始化调用计数器，用于返回两步响应
        def __init__(self) -> None:
            self.calls = 0

        # 第一步请求 note_save，第二步返回 end_turn
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            self.calls += 1
            if self.calls == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            id="note-1",
                            name="note_save",
                            input={"content": "Use Python 3.12"},
                        )
                    ],
                )
            return LlmResponse(stop_reason="end_turn", text="noted")

    store = SessionStore(tmp_path / "sessions")
    session = Session(
        id="sess-1",
        mode="chat",
        status="active",
        title="",
        created_at="t",
        updated_at="t",
    )
    store.append_message("sess-1", "user", "remember")

    runner = AgentRunner(_config(max_steps=3), provider=_NoteProvider(), runs_dir=tmp_path)
    await runner.run_and_capture("remember", run_id="run-1", session=session, store=store)

    assert "Use Python 3.12" in store.read_notes("sess-1")


# 功能：读屏后自动压缩长会话，再次打开时仍能读到摘要和最终回答。
# 设计：用已落盘的三条旧消息触发旧下标错误，再通过新的存储实例验证恢复内容和截图脱敏。
async def test_resume_after_screenshot_and_auto_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path)
    session = Session(id="chat", mode="chat", status="active", title="", created_at="t", updated_at="t")
    for role, text in (("user", "hello"), ("assistant", "ready"), ("user", "read the new number")):
        store.append_message(session.id, role, text)

    pixels = "dGVzdC1zY3JlZW5zaG90"
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": pixels}}
    tools = AsyncMock(side_effect=[
        ToolResult("Captured window", content_blocks=[image]), ToolResult("ok"),
    ])
    monkeypatch.setattr("mini_claude.core.loop.invoke_tool", tools)
    high_usage = UsageStats(input_tokens=900, output_tokens=20, context_pct=0.9)

    # 两次工具调用均达到压缩阈值，模型必须先拿到截图才能报告读到的数字。
    def reply(*, messages: list[dict[str, Any]], step: int, run_id: str, **_: object) -> LlmResponse:
        if run_id == "compact":
            return LlmResponse(stop_reason="end_turn", text="The window showed 3842.")
        if step == 1:
            return LlmResponse(
                stop_reason="tool_use", tool_calls=[ToolCallBlock("read", "read_window", {})],
                usage=high_usage,
            )
        if step == 2:
            assert messages[-1]["content"][0]["content"] == [image]
            return LlmResponse(
                stop_reason="tool_use", text="The screenshot says 3842.",
                tool_calls=[ToolCallBlock("list", "task_list", {})], usage=high_usage,
            )
        assert [msg["role"] for msg in messages] == ["user", "assistant", "user"]
        assert str(messages).count("## Step budget") == 1
        assert "Step 3/5" in messages[-1]["content"][-1]["text"]
        return LlmResponse(stop_reason="end_turn", text="3842")

    provider = AsyncMock()
    provider.chat.side_effect = reply
    config = _config()
    config.compaction.auto_threshold = 0.8
    outcome = await AgentRunner(config, provider=provider).run_and_capture(
        "read the new number", run_id="readback", session=session, store=store,
    )
    assert outcome.result == "3842"
    reopened = SessionStore(tmp_path)
    reopened.append_message(session.id, "user", "repeat the last answer")
    next_provider = _CapturingProvider(LlmResponse(stop_reason="end_turn", text="3842 again"))
    await AgentRunner(config, provider=next_provider).run_and_capture(
        "repeat the last answer", session=session, store=reopened,
    )
    assert next_provider.messages[0] == {"role": "user", "content": "The window showed 3842."}
    answer, question = next_provider.messages[-2:]
    assert answer == {"role": "assistant", "content": [{"type": "text", "text": "3842"}]}
    assert question["role"] == "user"
    assert question["content"][0] == {"type": "text", "text": "repeat the last answer"}
    assert "## Step budget" not in str(reopened.read_messages(session.id))
    assert all(pixels not in file.read_text() for file in tmp_path.rglob("*") if file.is_file())
