from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import LlmProgressEvent, LlmTokenEvent, LlmUsageEvent
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.provider import AnthropicProvider
from mini_claude.core.llm.types import LlmResponse
from mini_claude.core.runner import AgentRunner
from mini_claude.core.trace.provider import TracingProvider

# --- helpers -----------------------------------------------------------------


def _make_usage(
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read: int = 0,
    cache_create: int = 0,
) -> MagicMock:
    u = MagicMock()
    u.input_tokens = input_tokens
    u.output_tokens = output_tokens
    u.cache_read_input_tokens = cache_read
    u.cache_creation_input_tokens = cache_create
    return u


def _make_final(
    stop_reason: str = "end_turn",
    content: list[MagicMock] | None = None,
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read: int = 0,
    cache_create: int = 0,
) -> MagicMock:
    msg = MagicMock()
    msg.stop_reason = stop_reason
    msg.content = content or []
    msg.usage = _make_usage(input_tokens, output_tokens, cache_read, cache_create)
    return msg


class FakeStream:
    """Minimal async context manager that fakes the anthropic streaming interface."""

    def __init__(self, texts: list[str], final: MagicMock) -> None:
        self.deltas = [SimpleNamespace(type="text_delta", text=t) for t in texts]
        self._final = final

    async def __aenter__(self) -> FakeStream:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    # 按 SDK 的事件顺序发出输入用量和各类内容增量。
    async def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(type="message_start", message=self._final)
        for delta in self.deltas:
            yield SimpleNamespace(type="content_block_delta", delta=delta)

    async def get_final_message(self) -> MagicMock:
        return self._final


def _make_provider(
    texts: list[str] | None = None,
    stop_reason: str = "end_turn",
    content: list[MagicMock] | None = None,
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read: int = 0,
    cache_create: int = 0,
    model: str = "test-model",
) -> tuple[AnthropicProvider, MagicMock]:
    final = _make_final(stop_reason, content, input_tokens, output_tokens, cache_read, cache_create)
    client = MagicMock()
    client.messages.stream.return_value = FakeStream(texts or [], final)
    return AnthropicProvider(model=model, client=client), client


async def _chat(
    provider: AnthropicProvider,
    messages: list[dict[str, object]] | None = None,
    tool_schemas: list[dict[str, object]] | None = None,
) -> tuple[LlmResponse, list[BaseModel]]:
    collected: list[BaseModel] = []
    bus = EventBus()

    async def _collect(e: BaseModel) -> None:
        collected.append(e)

    bus.subscribe(_collect)
    result = await provider.chat(
        messages=messages or [],
        tool_schemas=tool_schemas or [],
        bus=bus,
        run_id="r1",
    )
    return result, collected


# --- tests -------------------------------------------------------------------


# 功能：切回 Anthropic 后跳过第三方接口的专用推理字段，保留原有签名思考块。
# 设计：检查 SDK 实收的历史和调用前后的原始列表，避免污染同一会话的后续请求。
async def test_replay_skips_openai_reasoning() -> None:
    provider, client = _make_provider()
    blocks = [
        {"type": "reasoning_content", "reasoning_content": "old"},
        {"type": "thinking", "thinking": "thought", "signature": "sig"},
        {"type": "text", "text": "ok"},
    ]
    history: list[dict[str, Any]] = [{"role": "assistant", "content": blocks}]
    await _chat(provider, history)
    assert client.messages.stream.call_args.kwargs["messages"][0]["content"] == blocks[1:]
    assert history[0]["content"] == blocks and len(blocks) == 3


# 功能：异步汇报的输出上限经追踪层传到 SDK，主请求仍沿用默认上限。
# 设计：复用同一个 provider 依次发起两种请求，核对 SDK 实收参数，防止预算串到下一次调用。
async def test_progress_token_limit_is_per_request() -> None:
    provider, client = _make_provider()
    traced = TracingProvider(provider, MagicMock())
    await traced.chat([], [], EventBus(), "progress", max_tokens=256)
    await traced.chat([], [], EventBus(), "main")
    assert [call.kwargs["max_tokens"] for call in client.messages.stream.call_args_list] == [256, 8192]


# 功能：主任务和子任务各自复用完整请求前缀，批量工具结果后仍能收到最新预算。
# 设计：真实派生 executor，逐次复制 SDK 入参，防止共享可变列表让历史前缀断言误通过。
async def test_budget_preserves_parent_and_child_prefixes(tmp_path: Path) -> None:
    provider, client = _make_provider(model="deepseek-flash")
    spawn = SimpleNamespace(type="tool_use", name="spawn_agent", id="spawn", input={
        "description": "执行", "prompt": "检查任务", "subagent_type": "executor",
    })
    a, b, c, d = [
        SimpleNamespace(type="tool_use", name="task_list", id=uid, input={})
        for uid in "abcd"
    ]
    replies = iter([[spawn], [a, b], [c], [], [d], []])
    requests = []

    # 依次返回主任务派生、子任务执行和主任务收尾的模型响应。
    def reply(**kwargs: Any) -> FakeStream:
        requests.append(deepcopy(kwargs))
        calls = next(replies)
        if calls:
            return FakeStream([], _make_final("tool_use", calls))
        return FakeStream(["done"], _make_final())

    client.messages.stream.side_effect = reply
    config = MiniConfig()
    config.agent.max_steps = 8
    runner = AgentRunner(config, provider=provider, runs_dir=tmp_path)
    outcome = await runner.run_and_capture("派生任务")
    assert outcome.status == "success"
    main, child, child2, child3, main2, main3 = requests
    assert main["system"] != child["system"]
    for first, second, third in ((main, main2, main3), (child, child2, child3)):
        assert first["system"] == second["system"] == third["system"]
        assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert first["tools"] == second["tools"] == third["tools"]
        for step, (prev, curr) in enumerate(((first, second), (second, third)), 2):
            assert curr["messages"][:-2] == prev["messages"]
            blocks = curr["messages"][-1]["content"]
            assert all(block["type"] == "tool_result" for block in blocks[:-1])
            assert f"Step {step}/8" in blocks[-1]["text"]
    assert [b["tool_use_id"] for b in child2["messages"][-1]["content"][:-1]] == ["a", "b"]


# 功能：验证每次 chat 调用都发布携带模型名和路由策略的 llm.model_selected 事件
# 设计：检查事件数量为 1 且字段精确匹配，因为 S6 路由报告依赖此事件统计模型使用分布
async def test_model_selected_event_published() -> None:
    provider, _ = _make_provider()
    _, events = await _chat(provider)
    sel = [e for e in events if e.type == "llm.model_selected"]  # type: ignore[attr-defined]
    assert len(sel) == 1
    assert sel[0].model == "test-model"  # type: ignore[attr-defined]
    assert sel[0].strategy == "static"  # type: ignore[attr-defined]
    assert sel[0].run_id == "r1"  # type: ignore[attr-defined]


# 功能：验证流式响应的每个 token 触发独立的 llm.token 事件，内容与顺序均正确
# 设计：使用 FakeStream 控制精确的 token 序列，断言数量和各 token 的值，排除批量合并或跳过情况
async def test_token_events_published_per_chunk() -> None:
    provider, _ = _make_provider(texts=["Hello", " world"])
    _, events = await _chat(provider)
    tokens = [e for e in events if e.type == "llm.token"]  # type: ignore[attr-defined]
    assert len(tokens) == 2
    assert tokens[0].token == "Hello"  # type: ignore[attr-defined]
    assert tokens[1].token == " world"  # type: ignore[attr-defined]


# 功能：首包即显示输入用量，之后按累计字节节流估算输出，只有可见文本能进入回答。
# 设计：交错推理、工具参数和文字，固定分片时间并检查事件不含原始推理或参数，最终用量仍取自服务端。
async def test_stream_progress_counts_hidden_and_visible_output(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, client = _make_provider(
        model="deepseek-flash", input_tokens=100, cache_read=42, cache_create=8, output_tokens=17,
    )
    client.messages.stream.return_value.deltas = [
        SimpleNamespace(type="thinking_delta", thinking="秘密"),
        SimpleNamespace(type="input_json_delta", partial_json="private"),
        SimpleNamespace(type="text_delta", text="回答"),
    ]
    times = iter([0.0, 0.01, 0.2])
    monkeypatch.setattr("mini_claude.core.llm.provider.monotonic", lambda: next(times))
    result, events = await _chat(provider)
    progress = [e for e in events if isinstance(e, LlmProgressEvent)]
    assert [p.estimated_output_tokens for p in progress] == [0, 2, 5]
    assert progress[0].input_tokens == 100
    assert progress[0].cache_read_input_tokens == 42
    assert progress[0].cache_creation_input_tokens == 8
    assert progress[0].context_window == 1_048_576
    assert "秘密" not in str(events) and "private" not in str(events)
    assert result.text == "回答"
    assert isinstance(events[-1], LlmUsageEvent) and events[-1].output_tokens == 17


@pytest.mark.parametrize(("model", "expected"), [
    ("deepseek-flash", 160_000 / 1_048_576),
    ("test-model", 0.8),
])
# 功能：按模型窗口计算含缓存的输入占用率，同时保留各项原始用量。
# 设计：用相同输入对照 DeepSeek 和未知模型，核对 TUI 事件和自动压缩使用的返回值。
async def test_usage_event_published_after_stream(model: str, expected: float) -> None:
    provider, _ = _make_provider(
        model=model, input_tokens=200, output_tokens=75, cache_read=150_000, cache_create=9_800,
    )
    result, events = await _chat(provider)
    event, = [e for e in events if isinstance(e, LlmUsageEvent)]
    assert result.usage is not None
    for usage in (event, result.usage):
        assert usage.input_tokens == 200
        assert usage.output_tokens == 75
        assert usage.cache_read_input_tokens == 150_000
        assert usage.cache_creation_input_tokens == 9_800
        assert usage.context_pct == expected


# 功能：验证先发布模型选择事件，再发布进度和文本，最后发布实际用量。
# 设计：检查类型列表的首尾元素，聚焦 provider 的时序契约，而非中间 token 事件的顺序（那由流本身决定）
async def test_event_order_model_selected_first_usage_last() -> None:
    provider, _ = _make_provider(texts=["hi"])
    _, events = await _chat(provider)
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert types[0] == "llm.model_selected"
    assert "llm.token" in types
    assert types[-1] == "llm.usage"


# 功能：验证 stop_reason=tool_use 时 final_message content block 被正确解析为 ToolCallBlock
# 设计：注入带 tool_use block 的 final_message，逐字段检查 ToolCallBlock 的 id/name/input，确认解析路径完整
async def test_tool_use_parsed_from_final_message() -> None:
    tool_block = MagicMock()
    tool_block.type = "tool_use"
    tool_block.id = "toolu_01"
    tool_block.name = "read_file"
    tool_block.input = {"path": "README.md"}
    provider, _ = _make_provider(stop_reason="tool_use", content=[tool_block])
    result, _ = await _chat(provider)
    assert result.stop_reason == "tool_use"
    assert len(result.tool_calls) == 1
    tc = result.tool_calls[0]
    assert tc.id == "toolu_01"
    assert tc.name == "read_file"
    assert tc.input == {"path": "README.md"}


# 功能：流中未收到停止原因时不能把已显示的审批文字当成完整回复。
# 设计：模拟在 ALLOW 后中断的事件流，排除将半截文本误判为批准的情况。
async def test_missing_stop_reason_is_incomplete() -> None:
    provider, _ = _make_provider(texts=["ALLOW"], stop_reason="")
    with pytest.raises(ValueError, match="stop_reason"):
        await _chat(provider)


# 功能：验证 stop_reason=end_turn 时不产生任何工具调用
# 设计：与 test_tool_use_parsed 互补，确认 stop_reason 决策树的另一侧，防止 end_turn 响应被误解析为 tool_use
async def test_end_turn_produces_no_tool_calls() -> None:
    provider, _ = _make_provider(stop_reason="end_turn")
    result, _ = await _chat(provider)
    assert result.stop_reason == "end_turn"
    assert result.tool_calls == []


# 功能：验证多个流式 token 被正确拼接为 LlmResponse.text 字段
# 设计：三段 token 拼接，检查 result.text 完整字符串，因为 StdoutPrinter 消费 text 字段展示最终输出
async def test_text_accumulated_from_tokens() -> None:
    provider, _ = _make_provider(texts=["foo", "bar", "baz"])
    result, _ = await _chat(provider)
    assert result.text == "foobarbaz"


# 功能：验证缺少 ANTHROPIC_API_KEY 时 provider 初始化立即 SystemExit 而非等到调用时才报错
# 设计：用 monkeypatch 清除环境变量后实例化，确认 fail-fast 行为，防止"幽灵 run"（有 started 但无 finished 事件）
async def test_missing_api_key_raises_system_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        AnthropicProvider(model="any")


# 功能：验证空流式响应不发布任何 llm.token 事件且 result.text 为空字符串
# 设计：texts=[] 覆盖零 token 边界条件，确认 text="" 而非 None，避免调用方对空内容做额外 None 判断
async def test_no_tokens_when_response_is_empty() -> None:
    provider, _ = _make_provider(texts=[])
    result, events = await _chat(provider)
    tokens = [e for e in events if e.type == "llm.token"]  # type: ignore[attr-defined]
    assert tokens == []
    assert result.text == ""


# 构造带普通文字和两次读屏调用的工具结果批次。
def _image_batch() -> list[dict[str, Any]]:
    png = {"type": "image", "source": {
        "type": "base64", "media_type": "image/png",
        "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==",
    }}
    return [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "a", "content": [png]},
        {"type": "tool_result", "tool_use_id": "b", "content": "plain result"},
        {"type": "tool_result", "tool_use_id": "c", "content": [png]},
    ]}]


# 按 SDK 实际的异常类型构造 HTTP 拒绝响应。
def _status_error(status: int) -> anthropic.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.test"))
    return anthropic.APIStatusError("fixture", response=response, body=None)


# 功能：截图请求过大时，模型收到相关工具错误，终端照常显示恢复后的回答。
# 设计：保存每次请求的副本，验证两个图片调用 ID、普通结果、会话状态和流式事件。
async def test_oversize_image_batch_recovers_with_tool_errors() -> None:
    messages = _image_batch()
    requests: list[list[dict[str, Any]]] = []

    # 首次提交返回真实的 413 异常，重试时给出普通模型响应。
    def reject_then_reply(**kwargs: Any) -> FakeStream:
        requests.append(deepcopy(kwargs["messages"]))
        if len(requests) == 1:
            raise _status_error(413)
        return FakeStream(["Resize the window."], _make_final())

    provider, client = _make_provider()
    client.messages.stream.side_effect = reject_then_reply
    result, events = await _chat(provider, messages)
    assert requests[0] == _image_batch()
    assert len(requests) == 2
    recovered = requests[1][-1]["content"]
    assert [b["tool_use_id"] for b in recovered] == ["a", "b", "c"]
    assert recovered[1] == requests[0][-1]["content"][1]
    for block in (recovered[0], recovered[2]):
        assert block["is_error"] is True and "size limit" in block["content"]
    assert "iVBORw0KGgo" not in str(requests[1])
    assert messages == requests[1]
    assert result.text == "Resize the window."
    assert [e.model_dump()["type"] for e in events] == [
        "llm.model_selected", "llm.progress", "llm.progress", "llm.token", "llm.usage",
    ]


@pytest.mark.parametrize("status,has_images,calls", [(413, False, 1), (400, True, 1), (413, True, 2)])
# 功能：不会重试无图片、非体积限制错误，也不会重复提交已移除截图的请求。
# 设计：两次请求都被拒绝时，断言实际调用次数及最后上报的 HTTP 状态。
async def test_unrecoverable_payload_errors_propagate(status: int, has_images: bool, calls: int) -> None:
    messages = _image_batch() if has_images else [{"role": "user", "content": "hello"}]
    provider, client = _make_provider()
    client.messages.stream.side_effect = _status_error(status)
    with pytest.raises(anthropic.APIStatusError) as exc:
        await _chat(provider, messages)
    assert exc.value.status_code == status
    assert client.messages.stream.call_count == calls


# 功能：截图被拒且重连时，终端仍能收到恢复后回答的全部文字。
# 设计：在首个 token 前依次模拟 413 和断连，对照流式事件与最终回答。
async def test_image_fallback_streams_after_connection_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, client = _make_provider()
    monkeypatch.setattr("mini_claude.core.llm.provider.asyncio.sleep", AsyncMock())
    client.messages.stream.side_effect = [
        _status_error(413), httpx.ReadError("disconnected"), FakeStream(["Try again."], _make_final()),
    ]
    result, events = await _chat(provider, _image_batch())
    tokens = [event.token for event in events if isinstance(event, LlmTokenEvent)]
    assert "".join(tokens) == result.text == "Try again."


@pytest.mark.parametrize("reply", [
    ["窗", "口显示 12", "34"], ["重新读取", "成功"], ["窗口"], [],
])
# 功能：半途断流后，终端和历史均得到完整的重试回答，不重复已显示的前缀。
# 设计：模拟跨分块重放、改写、缩短和转为无文字响应，第二次断流发生在重放途中。
async def test_retry_after_partial_output(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reply: list[str],
) -> None:
    provider, client = _make_provider()
    monkeypatch.setattr("mini_claude.core.llm.provider.asyncio.sleep", AsyncMock())
    first = FakeStream(["窗口", "显示"], _make_final())
    second = FakeStream(["窗"], _make_final())
    for stream in (first, second):
        stream.get_final_message = AsyncMock(side_effect=httpx.ReadError("private-body"))
    client.messages.stream.side_effect = [first, second, FakeStream(reply, _make_final())]

    result, events = await _chat(provider, _image_batch())
    progress = [e for e in events if isinstance(e, LlmProgressEvent)]
    assert sum(p.estimated_output_tokens == 0 for p in progress) == 3
    tokens = [event for event in events if isinstance(event, LlmTokenEvent)]
    assert [event.token for event in tokens[:2]] == ["窗口", "显示"]
    visible = ""
    for event in tokens:
        visible = event.token if event.replace else visible + event.token
    assert visible == result.text == "".join(reply)
    if visible.startswith("窗口显示"):
        assert [event.token for event in tokens[2:]] == [" 12", "34"]
    assert "private-body" not in caplog.text
