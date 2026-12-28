from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm import OpenAIProvider, ToolCallBlock

type Exchange = tuple[list[httpx.Request], list[httpx.Response]]


# 模拟包含保活行、可选用量尾包及结束标记的 Chat Completions 流。
def _stream(*chunks: dict[str, Any]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return httpx.Response(200, text=f": ping\n\n{body}data: [DONE]\n\n",
                          headers={"Content-Type": "text/event-stream"})


# 将增量和结束原因包装成单个候选项。
def _chunk(finish: str | None = None, **delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


@pytest.fixture
# 在 HTTP 传输层模拟响应，保留真实请求序列化和流式读取。
def exchange(monkeypatch: pytest.MonkeyPatch) -> Exchange:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    requests: list[httpx.Request] = []
    responses: list[httpx.Response] = []

    # 记录请求并按预设顺序返回结果。
    async def send(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return requests, responses


@pytest.mark.parametrize("key", [None, "   ", "secret\nvalue"])
# 功能：缺少或误填 OpenAI 密钥时在启动阶段明确报错。
# 设计：保留其他接口的密钥，防止串用凭据或把含换行的密钥带进异常日志。
def test_invalid_openai_key(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unrelated")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    with pytest.raises(SystemExit, match="OPENAI_API_KEY") as exc:
        OpenAIProvider("test")
    assert "secret" not in str(exc.value)


# 功能：逐段显示正文，解析交错的并行工具调用，缓存输入只计一次。
# 设计：在结束原因之后单发用量包，先结束第二个参数，确保按索引而非抵达顺序聚合。
async def test_stream_tool_calls_and_usage(exchange: Exchange) -> None:
    requests, responses = exchange
    responses.append(_stream(
        _chunk(content="我", reasoning_content="hidden"),
        _chunk(content="看看", tool_calls=[
            {"index": 0, "id": "a", "function": {"name": "read_file", "arguments": '{"path":'}},
            {"index": 1, "id": "b", "function": {"name": "task_list", "arguments": "{"}},
        ]),
        _chunk(tool_calls=[{"index": 1, "function": {"arguments": "}"}}]),
        _chunk("tool_calls", tool_calls=[{"index": 0, "function": {"arguments": '"你好"}'}}]),
        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 12,
                                 "prompt_tokens_details": {"cached_tokens": 40}}},
    ))
    events: list[dict[str, Any]] = []
    bus = EventBus()

    # 收集真实总线发出的事件。
    async def collect(event: BaseModel) -> None:
        events.append(event.model_dump())

    bus.subscribe(collect)
    schema: dict[str, object] = {"name": "read_file", "description": "read", "input_schema": {"type": "object"}}
    reply = await OpenAIProvider("gpt-4.1-mini").chat(
        [{"role": "user", "content": "你好"}], [schema], bus, "run", system="sys", max_tokens=512,
    )
    assert requests[0].url == "https://api.openai.com/v1/chat/completions"
    body = json.loads(requests[0].content)
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["max_completion_tokens"] == 512 and body["stream_options"]["include_usage"]
    assert body["tools"] == [{"type": "function", "function": {
        "name": "read_file", "description": "read", "parameters": {"type": "object"},
    }}]
    assert reply.text == "我看看" and reply.stop_reason == "tool_use"
    assert reply.tool_calls == [
        ToolCallBlock("a", "read_file", {"path": "你好"}), ToolCallBlock("b", "task_list", {}),
    ]
    assert events[0]["type"] == "llm.model_selected" and events[0]["model"] == "gpt-4.1-mini"
    assert [e["token"] for e in events if e["type"] == "llm.token"] == ["我", "看看"]
    assert events[-1]["type"] == "llm.usage" and events[-1]["input_tokens"] == 60
    assert reply.usage and reply.usage.cache_read_input_tokens == 40
    assert reply.usage.output_tokens == 12 and reply.usage.context_pct == 100 / 1_047_576
    assert events[-1]["context_pct"] == 112 / 1_047_576


# 功能：工具结果与调用连续配对，截图只在后续用户消息中出现，超限后按原调用 ID 回传错误。
# 设计：混合旧思考块、文字、两次工具调用和步骤提醒，对照两次 HTTP 请求和回写的最后一条消息。
async def test_replay_and_image_limit(exchange: Exchange) -> None:
    requests, responses = exchange
    responses.extend([httpx.Response(413), _stream(_chunk("stop", content="缩小窗口"))])
    blocks = [
        {"type": "thinking", "thinking": "private", "signature": "sig"},
        {"type": "text", "text": "检查"},
        {"type": "tool_use", "name": "read_window", "id": "a", "input": {}},
        {"type": "tool_use", "name": "task_list", "id": "b", "input": {}},
    ]
    messages: list[dict[str, Any]] = [
        {"role": "assistant", "content": [blocks[0]]},
        {"role": "assistant", "content": blocks},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": [
                {"type": "text", "text": "frame"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}},
            ]},
            {"type": "tool_result", "tool_use_id": "b", "content": "denied", "is_error": True},
            {"type": "text", "text": "step"},
        ]},
    ]
    reply = await OpenAIProvider("test").chat(messages, [], EventBus(), "r")
    assert reply.text == "缩小窗口" and reply.stop_reason == "end_turn" and reply.usage is None
    first, retry = [json.loads(request.content)["messages"] for request in requests]
    assert [msg["role"] for msg in first] == ["system", "assistant", "tool", "tool", "user"]
    assert first[1]["content"] == "检查" and "private" not in str(first)
    assert first[2]["tool_call_id"] == "a" and "frame" in first[2]["content"]
    assert first[3]["tool_call_id"] == "b" and "denied" in first[3]["content"]
    assert "data:image/png;base64,YWJj" in str(first[4]) and "step" in str(first[4])
    assert "YWJj" not in str(retry) and retry[3] == first[3]
    assert "size limit" in retry[2]["content"] and messages[-1]["content"][0]["is_error"]


@pytest.mark.parametrize("chunk", [
    _chunk(content="ALLOW"),
    _chunk("stop", refusal="ALLOW"),
    _chunk("content_filter", content="ALLOW"),
    _chunk("tool_calls"),
    _chunk("tool_calls", tool_calls=[{"index": 0, "id": "t", "function": {"name": "bash", "arguments": "[]"}}]),
    _chunk("tool_calls", tool_calls=[{"index": 0, "id": "t", "function": {"name": "bash", "arguments": "{"}}]),
    _chunk("tool_calls", tool_calls=[
        {"index": i, "id": "same", "function": {"name": "task_create", "arguments": "{}"}}
        for i in range(2)
    ]),
    {"error": {"message": "upstream error"}},
])
# 功能：不完整的审批文字、无效工具调用和流中错误不能当作正常回答。
# 设计：即使收到结束标记，也要求有效停止原因和完整的对象参数。
async def test_invalid_stream_fails_closed(exchange: Exchange, chunk: dict[str, Any]) -> None:
    exchange[1].append(_stream(chunk))
    with pytest.raises(ValueError):
        await OpenAIProvider("test").chat([], [], EventBus(), "r")


# 功能：达到输出上限时由主循环为被截断的工具补错误结果。
# 设计：仅生成半个 JSON，验证保留工具标识并明确返回 max_tokens。
async def test_truncated_call(exchange: Exchange) -> None:
    exchange[1].append(_stream(_chunk("length", tool_calls=[
        {"index": 0, "id": "t", "function": {"name": "task_list", "arguments": "{"}},
    ])))
    result = await OpenAIProvider("test").chat([], [], EventBus(), "r")
    assert result.stop_reason == "max_tokens"
    assert result.tool_calls == [ToolCallBlock("t", "task_list", {})]


# 功能：兼容只返回普通 JSON 的第三方服务，回传模型要求的推理字段并保持正文独立。
# 设计：同一客户端先收到分片推理，下一次携带工具但禁用调用，检查序列化请求。
async def test_gateway_replay(exchange: Exchange, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.test/api/v1/")
    requests, responses = exchange
    responses.extend([
        _stream(_chunk(reasoning_content="part"), _chunk("stop", reasoning_content="2", content="ok")),
        httpx.Response(200, json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}),
    ])
    provider = OpenAIProvider("third-party")
    schema: dict[str, object] = {"name": "demo", "description": "demo", "input_schema": {"type": "object"}}
    first = await provider.chat([], [schema], EventBus(), "first")
    assert first.text == "ok"
    blocks = [*first.thinking_blocks, {"type": "text", "text": first.text}]
    reply = await provider.chat(
        [{"role": "assistant", "content": blocks}, {"role": "user", "content": "next"}],
        [schema], EventBus(), "next", max_tokens=256, disable_tools=True,
    )
    body = json.loads(requests[-1].content)
    assert requests[-1].url == "https://gateway.test/api/v1/chat/completions"
    assert body["tool_choice"] == "none" and body["max_tokens"] == 256
    assert body["messages"][1] == {"role": "assistant", "content": "ok", "reasoning_content": "part2"}
    assert reply.text == "done" and reply.stop_reason == "end_turn"


# 功能：网关明确拒绝可选流参数或要求新版输出限制字段时，仅调整被拒绝的参数。
# 设计：先后返回两种参数错误，再返回无用量的结果，确认请求预算和正文保留。
async def test_gateway_parameter_errors(exchange: Exchange, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.test/v1")
    requests, responses = exchange
    responses.extend([
        httpx.Response(422, json={"detail": "Unknown field: stream_options"}),
        httpx.Response(400, json={"error": {"message": "Use max_completion_tokens instead of max_tokens"}}),
        _stream(_chunk("stop", content="done")),
    ])
    reply = await OpenAIProvider("gateway").chat([], [], EventBus(), "r", max_tokens=100)
    first, second, last = [json.loads(r.content) for r in requests]
    assert first.pop("stream_options") == {"include_usage": True} and first == second
    assert second.pop("max_tokens") == last.pop("max_completion_tokens") == 100
    assert second == last and reply.text == "done"


# 功能：其他 HTTP 错误直接交给调用方处理。
# 设计：模拟模型名错误，确保请求未被盲目重发。
async def test_model_error_not_retried(exchange: Exchange) -> None:
    requests, responses = exchange
    responses.append(httpx.Response(400, json={"error": {"message": "Unknown model"}}))
    with pytest.raises(httpx.HTTPStatusError):
        await OpenAIProvider("unknown").chat([], [], EventBus(), "r")
    assert len(requests) == 1
