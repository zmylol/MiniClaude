from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from mini_claude.core.app import CoreApp
from mini_claude.core.config import MiniConfig
from mini_claude.core.transport.socket_client import SocketClient

# 两张不同的 1×1 灰度 PNG，分别代表同一窗口首次显示和刷新后的画面。
BLACK = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="
WHITE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
TARGET = {"app": "Fixture", "window_title": "Readback"}


# 构造 Messages 流，交给项目真实使用的 SDK 解码工具调用及最终回答。
def _sse(block: dict[str, Any], stop: str) -> httpx.Response:
    message: dict[str, Any] = {
        "id": "msg_fixture", "type": "message", "role": "assistant",
        "model": "deepseek-flash", "content": [], "stop_reason": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    }
    start_block = {"type": "text", "text": ""} if block["type"] == "text" else block
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": start_block},
    ]
    if block["type"] == "text":
        events.append({
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": block["text"]},
        })
    events.extend([
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ])
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})


# 用真实 IPC 启动及关闭隔离的 CoreApp；以下回调替代操作系统的退出信号。
@asynccontextmanager
async def _daemon(port: int, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SocketClient]:
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[Callable[[], None]] = loop.create_future()

    # 守护进程注册退出处理器时，监听套接字和所有命令均已就绪。
    def on_ready(signum: int, stop: Callable[[], None]) -> None:
        if not ready.done():
            ready.set_result(stop)

    monkeypatch.setattr(loop, "add_signal_handler", on_ready)
    client = SocketClient("127.0.0.1", port)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        tasks.create_task(CoreApp().run())
        stop = await ready
        try:
            await client.connect()
            tasks.create_task(client.run_event_loop())
            yield client
        finally:
            await client.close()
            stop()


# 功能：同一会话允许读取、拒绝再次读取、最后允许读取新画面，验证每次答案及截图的保存边界。
# 设计：经客户端真实 TCP 审批，模拟 Peekaboo 子进程与模型 HTTP 响应，仅在模型收到正确图片字节时返回对应颜色。
async def test_window_read_approval_refresh_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    config = MiniConfig(port=free_port)
    config.llm.default_model = "deepseek-flash"
    config.trace.file = str(tmp_path / "trace.jsonl")
    monkeypatch.setattr("mini_claude.core.app.get_config", lambda: config)
    monkeypatch.setattr("mini_claude.core.app.setup_logging", lambda _: None)
    expanduser = Path.expanduser
    monkeypatch.setattr(Path, "expanduser", lambda p: (
        tmp_path.joinpath(*p.parts[1:]) if p.parts[:2] == ("~", ".mini") else expanduser(p)
    ))
    monkeypatch.setattr("mini_claude.core.runner.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    inventory = {
        "target_application_info": {"pid": 42, "app_name": "Fixture", "bundle_id": "test.app"},
        "windows": [{"window_title": "Readback", "window_id": 7}],
    }
    (tmp_path / "inventory.json").write_text(json.dumps({"data": inventory}))
    binary = tmp_path / "peekaboo"
    binary.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> calls\n'
        'case "$1" in window) /bin/cat inventory.json;; see) /bin/cat frame.png;; *) exit 1;; esac\n'
    )
    binary.chmod(0o700)
    calls = tmp_path / "calls"
    calls.touch()
    request_bodies = []
    memory_requests = []

    # 单独记录无工具的记忆回顾，主回答由实际收到的图片或拒绝标记决定。
    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("tools"):
            memory_requests.append(body)
            return _sse({"type": "text", "text": "{}"}, "end_turn")
        request_bodies.append(body)
        content = body["messages"][-1]["content"]
        if content[0]["type"] == "text":
            block = {"type": "tool_use", "id": f"call_{len(request_bodies)}",
                     "name": "read_window", "input": TARGET}
            return _sse(block, "tool_use")
        result = content[0]
        if result.get("is_error"):
            answer = "denied"
        else:
            answer = {BLACK: "black", WHITE: "white"}[result["content"][0]["source"]["data"]]
        return _sse({"type": "text", "text": answer}, "end_turn")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(model))
    async with anthropic.AsyncAnthropic(api_key="fixture", http_client=http_client) as sdk:
        monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda api_key: sdk)
        async with _daemon(free_port, monkeypatch) as client:
            approvals: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            client.on_event(approvals.put)
            await client.send_command("event.subscribe", {"topics": ["permission.requested"]})
            session = await client.send_command("session.create", {"mode": "chat"})
            sid = session["session_id"]
            for frame, decision, answer in [
                (BLACK, "allow_once", "black"), (WHITE, "deny_once", "denied"),
                (WHITE, "allow_once", "white"),
            ]:
                (tmp_path / "frame.png").write_bytes(base64.b64decode(frame))
                before = calls.read_text()
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(client.send_command(
                        "session.send_message", {"session_id": sid, "content": "Read fixture window"},
                    ))
                    approval = await asyncio.wait_for(approvals.get(), timeout=5)
                    assert approval["tool_name"] == "read_window"
                    assert calls.read_text() == before
                    await client.send_command("permission.respond", {
                        "tool_use_id": approval["tool_use_id"], "decision": decision,
                    })
                history = await client.send_command("session.get_history", {"session_id": sid})
                assert history["messages"][-1]["content"] == [{"type": "text", "text": answer}]
                if decision == "deny_once":
                    assert calls.read_text() == before
    assert len(memory_requests) == 3
    for review, answer in zip(memory_requests, ["black", "denied", "white"], strict=True):
        message, = review["messages"]
        assert message["role"] == "user"
        turn = json.loads(message["content"])
        assert (turn["user"], turn["assistant"]) == ("Read fixture window", answer)
        assert "tool_result" not in message["content"]
        assert BLACK not in message["content"] and WHITE not in message["content"]
    assert len(request_bodies) == 6
    assert all(b["model"] == "deepseek-flash" and b["stream"] for b in request_bodies)
    assert all(any(t["name"] == "read_window" for t in b["tools"]) for b in request_bodies)
    assert "permission denied" in request_bodies[3]["messages"][-1]["content"][0]["content"].lower()
    for i in (1, 5):
        result = request_bodies[i]["messages"][-1]["content"][0]
        assert result["tool_use_id"] == request_bodies[i]["messages"][-2]["content"][0]["id"]
        source = result["content"][0]["source"]
        assert (source["type"], source["media_type"]) == ("base64", "image/png")
    assert BLACK not in json.dumps(request_bodies[2:])
    assert WHITE not in json.dumps(request_bodies[:5])
    assert calls.read_text().splitlines() == [
        "window list --app Fixture --json",
        "see --mode window --pid 42 --window-id 7 --no-elements --format png --path -",
    ] * 2
    session_path = tmp_path / ".mini" / "sessions" / sid
    event_files = list(session_path.glob("runs/*/events.jsonl"))
    assert len(event_files) == 3
    for path in [tmp_path / "trace.jsonl", session_path / "thread.jsonl", *event_files]:
        saved = path.read_text()
        assert BLACK not in saved and WHITE not in saved
