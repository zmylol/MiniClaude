from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from tests.integration.test_window_read_flow import _daemon


# 功能：只配置 OpenAI 时，主任务能读文件、回复并沿用内部会话格式，记忆回顾也走相同接口。
# 设计：经真实 TCP 提交任务，只拦截模型 HTTP 请求，核对两步预算下工具结果、提醒和回顾的边界。
async def test_openai_tool_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path), "MINI_PORT": str(free_port), "MINI_MAX_STEPS": "2",
        "MINI_LLM_PROVIDER": "openai", "MINI_LLM_DEFAULT_MODEL": "fixture-model",
        "OPENAI_BASE_URL": "https://fixture.test/v1", "OPENAI_API_KEY": "fixture",
    })
    monkeypatch.setattr("mini_claude.core.app.setup_logging", lambda _: None)
    Path("note.txt").write_text("7391")
    params = {"path": "note.txt"}
    call = {
        "type": "function", "id": "call_1",
        "function": {"name": "read_file", "arguments": json.dumps(params)},
    }
    requests: list[httpx.Request] = []

    # 按顺序返回工具调用、最终答复和空记忆更新。
    async def model(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        delta: dict[str, object]
        if len(requests) == 1:
            delta, finish = {"tool_calls": [{"index": 0, **call}]}, "tool_calls"
        else:
            delta, finish = {"content": "答案是 7391" if len(requests) == 2 else "{}"}, "stop"
        chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return httpx.Response(
            200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            headers={"Content-Type": "text/event-stream"},
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", model)
    async with _daemon(free_port, monkeypatch) as client:
        session = await client.send_command("session.create", {"mode": "chat"})
        sid = session["session_id"]
        await client.send_command("session.send_message", {"session_id": sid, "content": "读 note.txt"})
        history = await client.send_command("session.get_history", {"session_id": sid})

    bodies = []
    for request in requests:
        assert request.url == "https://fixture.test/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture"
        body = json.loads(request.content)
        assert body["model"] == "fixture-model" and body["stream"]
        bodies.append(body)
    first, final, memory = bodies
    assert [message["role"] for message in first["messages"]] == ["system", "user"]
    assert any(tool["function"]["name"] == "read_file" for tool in first["tools"])
    assert "tools" not in final and "tools" not in memory
    assistant, tool, reminder = final["messages"][-3:]
    replay, = assistant["tool_calls"]
    assert assistant["role"] == "assistant" and replay["function"]["name"] == "read_file"
    assert replay["id"] == "call_1" and json.loads(replay["function"]["arguments"]) == params
    assert tool == {"role": "tool", "tool_call_id": "call_1", "content": "7391"}
    assert reminder["role"] == "user" and "Step 2/2" in str(reminder["content"])
    assert json.loads(memory["messages"][-1]["content"])["assistant"] == "答案是 7391"
    _, use, result, answer = history["messages"]
    assert use["content"] == [{"type": "tool_use", "id": "call_1", "name": "read_file", "input": params}]
    assert result["content"] == [{"type": "tool_result", "tool_use_id": "call_1", "content": "7391"}]
    assert answer["content"] == [{"type": "text", "text": "答案是 7391"}]
