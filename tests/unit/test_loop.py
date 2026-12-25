from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.loop import AgentLoop
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.registry import ToolRegistry

# --- stubs -------------------------------------------------------------------


class _MockProvider:
    """Returns canned responses in order; raises exc immediately if given."""

    def __init__(
        self,
        responses: list[LlmResponse],
        exc: BaseException | None = None,
    ) -> None:
        self._responses = iter(responses)
        self._exc = exc
        self.prompts: list[str] = []
        self.reminders: list[str] = []
        self.schemas: list[list[dict[str, object]]] = []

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
        self.prompts.append(system or "")
        blocks = messages[-1]["content"]
        assert messages[-1]["role"] == "user" and isinstance(blocks, list)
        self.reminders.append(blocks[-1]["text"])
        self.schemas.append(tool_schemas)
        if self._exc is not None:
            raise self._exc
        return next(self._responses)


class _EchoTool(BaseTool):
    name = "echo"
    description = "Echoes msg"
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {"msg": {"type": "string"}},
        "required": ["msg"],
    }

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content=str(params["msg"]))


class _FailTool(BaseTool):
    name = "fail"
    description = "Always raises"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        raise RuntimeError("tool error")


# --- helpers -----------------------------------------------------------------


def _ctx(max_steps: int = 5) -> ExecutionContext:
    return ExecutionContext(run_id="r1", goal="test goal", max_steps=max_steps)


def _tc(name: str = "echo", inp: dict[str, object] | None = None, uid: str = "t1") -> ToolCallBlock:
    return ToolCallBlock(id=uid, name=name, input=inp or {"msg": "hi"})


def _make_loop(
    provider: _MockProvider,
    registry: ToolRegistry | None = None,
    bus: EventBus | None = None,
) -> tuple[AgentLoop, EventBus]:
    b = bus or EventBus()
    return AgentLoop(provider, registry or ToolRegistry(), b), b  # type: ignore[arg-type]


async def _events(bus: EventBus) -> list[BaseModel]:
    collected: list[BaseModel] = []

    async def _h(e: BaseModel) -> None:
        collected.append(e)

    bus.subscribe(_h)
    return collected


# --- tests -------------------------------------------------------------------


# 功能：验证 LLM 返回 end_turn 时 loop 将 context 标记为 success
# 设计：单步 provider 直接返回 end_turn，最简正常路径，确认 loop 的基本终止逻辑
async def test_end_turn_marks_success() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text="done")])
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 1


# 功能：验证达到 max_steps 时 loop 以 exceeded_max_steps 原因将 context 标记为 failed
# 设计：设置 max_steps=2 + 无限 tool_use provider，同时验证 step 数量和失败原因，确认计数器与终止逻辑联动正确
async def test_max_steps_marks_failed() -> None:
    tc = _tc("unknown", {})
    provider = _MockProvider([LlmResponse(stop_reason="tool_use", tool_calls=[tc])] * 10)
    loop, _ = _make_loop(provider)
    ctx = _ctx(max_steps=2)
    await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "exceeded_max_steps"
    assert ctx.step == 2


# 功能：每轮提示剩余预算，最后一轮只回答，仍可正常完成任务
# 设计：模拟六轮执行，核对各阶段提示、可用工具和最终状态，确保预算不进入对话历史
async def test_step_budget_and_final_answer() -> None:
    provider = _MockProvider([
        *(LlmResponse(stop_reason="tool_use", tool_calls=[_tc(uid=str(i))]) for i in range(5)),
        LlmResponse(stop_reason="end_turn", text="done"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx(max_steps=6)
    await loop.run(ctx)
    assert len(set(provider.prompts)) == 1
    assert "## Step budget" not in provider.prompts[0]
    for i, prompt in enumerate(provider.reminders, 1):
        assert f"Step {i}/6" in prompt
        assert f"{7 - i} remaining including this step" in prompt
    assert "Avoid exploration" not in provider.reminders[0]
    assert "Avoid exploration" in provider.reminders[1]
    assert "Last chance to use tools" in provider.reminders[-2]
    assert "Final answer only" in provider.reminders[-1]
    assert "read_window" in provider.prompts[0] and "playwright__" in provider.prompts[0]
    assert "cwd" in provider.prompts[0] and "greetings" in provider.prompts[0]
    assert provider.schemas == [registry.tool_schemas()] * 5 + [[]]
    assert (ctx.step, ctx.status, ctx.result) == (6, "success", "done")
    assert "## Step budget" not in str(ctx.messages)


@pytest.mark.parametrize(("name", "args", "outputs", "failed", "warn_at"), [
    ("read_file", "aa", ["denied"] * 2, True, [3]),
    ("read_file", "abab", ["denied"] * 4, True, [5]),
    ("read_file", "aab", ["denied"] * 3, True, [3]),
    ("read_file", "aa", ["denied", "missing"], True, []),
    ("read_file", "aaa", ["data"] * 3, False, [4]),
    ("read_file", "aaa", ["data", "data", "new"], False, []),
    ("bash", ["ls"] * 3, ["private_result"] * 3, False, [4]),
    ("bash", ["ls"] * 3, ["a", "a", "b"], False, []),
    ("bash", ["ls"] * 3, ["[no output]"] * 3, False, []),
    ("bash", ["ls"] * 3, ["  "] * 3, False, []),
    ("bash", ["tail log >> out"] * 3, ["ok"] * 3, False, []),
    ("bash", ["python3 script.py"] * 3, ["done"] * 3, False, []),
    ("playwright__browser_navigate", "abc", [
        f'- heading "No results found" [ref=e{i}]' for i in range(3)
    ], False, [4]),
    ("playwright__browser_navigate", "abc", [
        '- heading "未找到相关结果"', '- heading "商品"', '- heading "未找到相关结果"',
    ], False, []),
    ("playwright__browser_snapshot", "a", [
        "- Page Title: Verify you are human\nprivate_result",
    ], False, [2]),
    ("playwright__browser_navigate", "a", ["- link \"Verify you are human\""], False, []),
    ("playwright__browser_snapshot", "aaa", [f"### Snapshot r{i}\npage" for i in range(3)], False, [4]),
    ("playwright__browser_wait_for", "aaa", ["timeout"] * 3, True, []),
    ("agent_result", "aaa", ["still running"] * 3, False, []),
    ("write_file", "aaa", ["ok"] * 3, False, []),
])
# 功能：识别连续失败、交替失败和重复读取，忽略进展、等待及轮询
# 设计：逐轮改变参数、结果或工具，核对提醒轮次，并确保反馈不进入消息历史
async def test_execution_feedback(
    name: str, args: str | list[str], outputs: list[str], failed: bool, warn_at: list[int],
) -> None:
    key = "command" if name == "bash" else "msg"
    calls = [_tc(name, {key: arg}, str(i)) for i, arg in enumerate(args)]
    provider = _MockProvider([
        *(LlmResponse(stop_reason="tool_use", tool_calls=[call]) for call in calls),
        LlmResponse(stop_reason="end_turn", text="done"),
    ])
    registry = ToolRegistry()
    tool = _EchoTool()
    tool.name = name
    tool.invoke = AsyncMock(side_effect=[
        ToolResult(output, is_error=failed, error_type="tool_error" if failed else None)
        for output in outputs
    ])
    registry.register(tool)
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx(max_steps=100)
    await loop.run(ctx)
    assert len(set(provider.prompts)) == 1
    assert [i for i, prompt in enumerate(provider.reminders, 1) if "## Execution feedback" in prompt] == warn_at
    assert all("private_result" not in prompt for prompt in provider.prompts + provider.reminders)
    assert "## Execution feedback" not in str(ctx.messages)
    assert ctx.status == "success" and ctx.step == len(calls) + 1


@pytest.mark.parametrize("changed", [False, True])
# 功能：窗口截图依照实际图像判断是否重复，不将图像或参数写入系统提示
# 设计：固定窗口与截图说明，只修改最后一张图片内容，防止仅比较摘要误判
async def test_window_feedback_compares_images(changed: bool) -> None:
    tool = _EchoTool()
    tool.name = "read_window"
    tool.invoke = AsyncMock(side_effect=[
        ToolResult("Captured window", content_blocks=[
            {"type": "image", "source": {"media_type": "image/png", "data": data}}
        ]) for data in ["secret", "secret", "new" if changed else "secret"]
    ])
    registry = ToolRegistry()
    registry.register(tool)
    provider = _MockProvider([
        *(LlmResponse(stop_reason="tool_use", tool_calls=[_tc(tool.name, {"app": "private_app"}, str(i))])
          for i in range(3)),
        LlmResponse(stop_reason="end_turn", text="done"),
    ])
    loop, _ = _make_loop(provider, registry)
    await loop.run(_ctx())
    assert ("## Execution feedback" in provider.reminders[-1]) == (not changed)
    for text in (provider.prompts[-1], provider.reminders[-1]):
        assert "secret" not in text and "private_app" not in text


# 功能：单步任务禁止执行工具，即使模型无视限制也不能产生副作用
# 设计：强制模型返回工具请求，核对没有工具事件且会话中保留配对的错误结果
async def test_last_step_rejects_unsolicited_tool() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="tool_use", tool_calls=[_tc()])])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, bus = _make_loop(provider, registry)
    events = await _events(bus)
    ctx = _ctx(max_steps=1)
    await loop.run(ctx)
    assert not any(getattr(e, "type").startswith("tool.") for e in events)
    assert ctx.messages[-1]["content"][0]["tool_use_id"] == "t1"
    assert ctx.messages[-1]["content"][0]["is_error"]
    assert ctx.reason == "exceeded_max_steps"


# 功能：自定义角色仍能感知预算，收尾时明确未完成的任务保留结果并报告失败
# 设计：用单步预算覆盖角色提示，检查最终结果和失败原因
async def test_incomplete_final_answer_with_override() -> None:
    partial = "[未完成] 已找到页面，还没有检查结果。"
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text=partial)])
    loop, _ = _make_loop(provider)
    ctx = _ctx(max_steps=1)
    ctx.system_prompt_override = "Custom role"
    await loop.run(ctx)
    assert provider.prompts[0].startswith("Custom role")
    assert "Step 1/1" in provider.reminders[0] and "[未完成]" in provider.prompts[0]
    assert (ctx.status, ctx.reason, ctx.result) == ("failed", "exceeded_max_steps", partial)


# 功能：普通轮次明确未完成时报告受阻，保留原文，不把工具失败直接判成任务失败
# 设计：让自定义角色先调用不可用工具再说明阻塞，覆盖前导空白与自定义提示覆盖
async def test_incomplete_before_limit_is_blocked() -> None:
    partial = "  [未完成] 等待 Chrome 授权。"
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc("missing")]),
        LlmResponse(stop_reason="end_turn", text=partial),
    ])
    loop, _ = _make_loop(provider)
    ctx = _ctx(max_steps=100)
    ctx.system_prompt_override = "Custom role"
    await loop.run(ctx)
    assert all("[未完成]" in prompt for prompt in provider.prompts)
    assert (ctx.status, ctx.reason, ctx.result) == ("blocked", "incomplete", partial)
    assert ctx.messages[-1]["content"][0]["text"] == partial


# 功能：普通轮次没有有效回答时不报告成功
# 设计：用纯空白模拟没有可显示内容的 end_turn，区分空回答和步数耗尽
async def test_empty_answer_before_limit_fails() -> None:
    loop, _ = _make_loop(_MockProvider([LlmResponse(stop_reason="end_turn", text="  ")]))
    ctx = _ctx()
    await loop.run(ctx)
    assert (ctx.status, ctx.reason) == ("failed", "empty_response")


@pytest.mark.parametrize(("reason", "text"), [("end_turn", " "), ("max_tokens", "partial")])
# 功能：最后一轮空回答或被截断时保留现有文字，避免误报成功
# 设计：分别模拟空结束与输出超限，核对失败原因和可见结果
async def test_unfinished_final_step(reason: str, text: str) -> None:
    loop, _ = _make_loop(_MockProvider([LlmResponse(stop_reason=reason, text=text)]))
    ctx = _ctx(max_steps=1)
    await loop.run(ctx)
    assert (ctx.reason, ctx.result) == ("exceeded_max_steps", text)


# 功能：验证"调工具 → end_turn"的两步路径最终标记为 success
# 设计：provider 返回 [tool_use, end_turn] 序列，注册真实 EchoTool，覆盖最常见的正常工作路径
async def test_tool_use_then_end_turn_marks_success() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="end_turn", text="summary"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 2


# 功能：验证工具结果按 Anthropic 格式（tool_result user 消息）追加到消息历史
# 设计：检查 messages[2]（tool_result 所在位置），断言 tool_use_id 和 content，确认 loop 正确调用了 context.add_tool_result
async def test_tool_result_appended_to_context() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc(inp={"msg": "hello"})]),
        LlmResponse(stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    # messages: [goal, assistant(tool_use), user(tool_result), assistant(end_turn)]
    tool_result_msg = ctx.messages[2]
    assert tool_result_msg["role"] == "user"
    block = tool_result_msg["content"][0]  # type: ignore[index]
    assert block["tool_use_id"] == "t1"
    assert block["content"] == "hello"


# 功能：验证工具失败时 loop 不终止，而是将错误追加上下文让 LLM 重新决策
# 设计：工具始终 raise + provider 第二步返回 end_turn，确认 loop 最终到达 success；这是 agent 区别于普通脚本的核心特性
async def test_tool_failure_loop_continues_to_success() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc("fail", {})]),
        LlmResponse(stop_reason="end_turn", text="handled error"),
    ])
    registry = ToolRegistry()
    registry.register(_FailTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 2


# 功能：验证工具失败的错误信息以 is_error=True 追加进上下文，让 LLM 能感知工具调用失败
# 设计：检查 tool_result block 中的 is_error 标记，与 test_tool_failure_loop_continues_to_success 互补
async def test_tool_failure_result_is_error_in_context() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc("fail", {})]),
        LlmResponse(stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(_FailTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    tool_result_msg = ctx.messages[2]
    block = tool_result_msg["content"][0]  # type: ignore[index]
    assert block.get("is_error") is True


# 功能：验证收到 CancelledError 时 loop 将 context 标记为 cancelled 后继续上抛 CancelledError
# 设计：用 pytest.raises 捕获 CancelledError，同时检查 context.status，确认优雅退出行为：先记录状态，再传播取消信号
async def test_cancelled_error_marks_failed_and_reraises() -> None:
    provider = _MockProvider([], exc=asyncio.CancelledError())
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    with pytest.raises(asyncio.CancelledError):
        await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "cancelled"


# 功能：验证 LLM 调用异常被捕获并标记为 llm_error，不向上传播
# 设计：provider 抛 RuntimeError，确认 loop 不崩溃、context 状态为 failed/llm_error，异常被正确吸收
async def test_llm_api_error_marks_failed() -> None:
    provider = _MockProvider([], exc=RuntimeError("api error"))
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "llm_error"


# 功能：验证每个步骤都发布 step.started 和 step.finished 事件
# 设计：注入 bus + 事件收集器，检查事件类型集合，确认步骤级事件的可观测性（S2 TUI 依赖这两个事件显示进度）
async def test_step_started_and_finished_events_published() -> None:
    bus = EventBus()
    events = await _events(bus)
    provider = _MockProvider([LlmResponse(stop_reason="end_turn")])
    loop, _ = _make_loop(provider, bus=bus)
    ctx = _ctx()
    await loop.run(ctx)
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "step.started" in types
    assert "step.finished" in types


# 功能：验证多步执行后 step 计数器正确累积到步数总量
# 设计：三步序列 [tool_use, tool_use, end_turn]，确认 step==3，排除计数器初始化错误或某步未递增的情况
async def test_step_counter_increments_across_steps() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="end_turn", text="done"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx(max_steps=10)
    await loop.run(ctx)
    assert ctx.step == 3
    assert ctx.status == "success"


# 功能：验证 LLM 文本响应以正确的 content block 格式追加到消息历史
# 设计：检查 messages[1] 的 role 和 content block 结构，确认 loop 构造的 assistant 消息符合 Anthropic 格式
async def test_assistant_message_blocks_added_to_context() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text="answer")])
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assistant_msg = ctx.messages[1]
    assert assistant_msg["role"] == "assistant"
    blocks = assistant_msg["content"]
    assert blocks[0]["type"] == "text"  # type: ignore[index]
    assert blocks[0]["text"] == "answer"  # type: ignore[index]


# 功能：浏览器调研连续转向脚本时，提醒复用浏览器和文件工具，不重复打断普通编程任务。
# 设计：用假工具模拟导航后接三次不同脚本，只有第二次脚本之后的请求收到一次指引。
@pytest.mark.parametrize("use_browser,batch", [(True, False), (False, False), (True, True)])
async def test_browser_script_feedback(use_browser: bool, batch: bool) -> None:
    browser = "playwright__browser_navigate"
    calls = [_tc(browser, {"msg": "page"})] if use_browser else []
    calls.extend(_tc("bash", {"command": f"python3 private_{i}.py"}, str(i)) for i in range(3))
    groups = [calls[:1], calls[1:]] if batch else [[call] for call in calls]
    provider = _MockProvider([
        *(LlmResponse(stop_reason="tool_use", tool_calls=group) for group in groups),
        LlmResponse(stop_reason="end_turn", text="done"),
    ])
    registry = ToolRegistry()
    for name in (browser, "bash"):
        tool = _EchoTool()
        tool.name = name
        tool.invoke = AsyncMock(return_value=ToolResult("ok"))
        registry.register(tool)
    loop, _ = _make_loop(provider, registry)
    await loop.run(_ctx(max_steps=10))
    reminders = [i for i, p in enumerate(provider.reminders, 1) if "## Execution feedback" in p]
    assert reminders == ([3 if batch else 4] if use_browser else [])
    assert all("private_" not in p for p in provider.prompts + provider.reminders)
