from __future__ import annotations

import asyncio
import base64
import logging
import sys
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image
from pydantic import BaseModel

from mini_claude.core.bus.events import ToolCallFinishedEvent
from mini_claude.core.config import get_config
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from mini_claude.core.loop import AgentLoop
from mini_claude.core.mcp.client import McpClient, McpServerUnavailableError, McpToolDef
from mini_claude.core.mcp.server import McpServerManager
from mini_claude.core.mcp.tool import McpTool
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry


@pytest.mark.parametrize(("setting", "expected"), [
    ('allowed_tools = ["browser_click"]', ["browser_click"]),
    ("allowed_tools = []", []),
    ("", ["browser_click", "browser_run_code_unsafe"]),
])
# 功能：MCP 仅注册配置允许的工具，未配置时保持原有行为
# 设计：加载同名服务，验证后一份配置整体覆盖前一份，过滤在添加前缀之前执行
async def test_mcp_allowed_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, expected: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(f'[[mcp.servers]]\nname = "web"\n[[mcp.servers]]\nname = "web"\n{setting}\n')
    monkeypatch.setenv("MINI_CONFIG", str(path))
    client = AsyncMock(spec=McpClient)
    client.list_tools.return_value = [
        McpToolDef("browser_click", ""), McpToolDef("browser_run_code_unsafe", ""),
    ]
    manager = McpServerManager()
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(manager, "_connect", connect)
    await manager.start_all(get_config().mcp.servers)
    connect.assert_awaited_once()
    assert [t.name for t in manager.get_tools()] == [f"web__{name}" for name in expected]


# 功能：关闭 stdio 服务期间取消任务，仍须回收子进程并向调用方传播取消。
# 设计：真实子进程在收到 EOF 后回信并保持运行，确保取消发生在等待进程退出时。
async def test_cancel_during_mcp_close(monkeypatch: pytest.MonkeyPatch) -> None:
    client = McpClient()
    monkeypatch.setattr(client, "_initialize", AsyncMock())
    script = "import sys,time; sys.stdin.read(); print('EOF', flush=True); time.sleep(30)"
    await client.connect_stdio(sys.executable, ["-c", script])
    proc = client._proc
    assert proc is not None and proc.stdout is not None
    closing = asyncio.create_task(client.close())
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), 2) == b"EOF\n"
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert proc.returncode is not None and client._proc is None
        await client.close()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.parametrize(("tool_name", "expected"), [("browser_tabs", 115), ("read_file", 30)])
# 功能：浏览器工具留出手动批准连接的时间，其他 MCP 工具保持原超时
# 设计：捕获实际读响应的超时值，用预填的响应完成请求，无需真实等待
async def test_browser_approval_timeout(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, expected: int,
) -> None:
    client = McpClient()
    monkeypatch.setattr(client, "_write_line", AsyncMock())
    client._reader = asyncio.StreamReader()
    client._reader.feed_data(b'{"id":1,"result":{"content":[]}}\n')
    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await client.call_tool(tool_name, {})
    timeout.assert_called_once_with(expected)


@pytest.mark.parametrize("disconnect_on_write", [False, True])
# 功能：浏览器点击发出后如果没有收到回复，不自动重复执行
# 设计：模拟发送过程中断线或等待回复超时，确认只写入一次请求
async def test_no_repeat_click_after_lost_response(
    monkeypatch: pytest.MonkeyPatch, disconnect_on_write: bool,
) -> None:
    client = McpClient()
    writes = AsyncMock(side_effect=ConnectionResetError("reset") if disconnect_on_write else None)
    monkeypatch.setattr(client, "_write_line", writes)
    monkeypatch.setattr(client, "_read_line", AsyncMock(side_effect=McpServerUnavailableError("timeout")))
    monkeypatch.setattr("mini_claude.core.tools.invocation._RETRY_BASE_S", 0)
    tool = McpTool(client, "playwright", McpToolDef("browser_click", ""))
    registry = ToolRegistry()
    registry.register(tool)
    call = ToolCallBlock("one", tool.name, {"target": "e1"})
    result = await invoke_tool(registry, call, EventBus(), "test")
    assert result.is_error and "may have completed" in result.content
    assert ("reset" if disconnect_on_write else "timeout") in result.content
    writes.assert_awaited_once()


def _make_tool(
    tool_name: str = "read_file",
    server_name: str = "filesystem",
) -> tuple[McpTool, AsyncMock]:
    client = AsyncMock(spec=McpClient)
    tool_def = McpToolDef(
        name=tool_name,
        description=f"Read a file via {server_name}",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    tool = McpTool(client, server_name, tool_def)
    return tool, client


# 功能：McpTool.invoke 应调用 client.call_tool 并将返回值封装为 ToolResult
# 设计：mock client.call_tool 返回固定字符串，验证 ToolResult.content 一致
@pytest.mark.asyncio
async def test_invoke_calls_mcp_client() -> None:
    tool, client = _make_tool()
    client.call_tool = AsyncMock(return_value="file content here")
    result = await tool.invoke({"path": "/tmp/test.txt"})
    assert not result.is_error
    assert result.content == "file content here"
    client.call_tool.assert_called_once_with("read_file", {"path": "/tmp/test.txt"})


# 功能：工具名应以 {server_name}__ 为前缀防止命名冲突
# 设计：验证 McpTool.name 格式为 "filesystem__read_file"
def test_tool_name_prefixed() -> None:
    tool, _ = _make_tool("read_file", "filesystem")
    assert tool.name == "filesystem__read_file"


# 功能：client 抛 McpServerUnavailableError 时应返回 is_error=True 且不重新抛出
# 设计：mock client.call_tool 抛该异常，断言 ToolResult.is_error=True 且消息含 server 名称
@pytest.mark.asyncio
async def test_unavailable_returns_error() -> None:
    tool, client = _make_tool()
    client.call_tool = AsyncMock(side_effect=McpServerUnavailableError("process died"))
    result = await tool.invoke({"path": "/tmp/x.txt"})
    assert result.is_error
    assert result.error_type == "runtime_error"
    assert "filesystem" in result.content


# 功能：client 抛其他异常时应返回 runtime_error 类型的 ToolResult
# 设计：mock client.call_tool 抛 RuntimeError，断言 ToolResult 被正确包装
@pytest.mark.asyncio
async def test_runtime_error_caught() -> None:
    tool, client = _make_tool()
    client.call_tool = AsyncMock(side_effect=RuntimeError("unexpected failure"))
    result = await tool.invoke({"path": "/tmp/y.txt"})
    assert result.is_error
    assert result.error_type == "runtime_error"
    assert "unexpected failure" in result.content


# 功能：input_schema 应直接使用 MCP tool_def 中的 schema，而非 pydantic model
# 设计：验证 params_model 为 None，input_schema 与 tool_def.input_schema 一致
def test_input_schema_from_tool_def() -> None:
    tool, _ = _make_tool()
    assert McpTool.params_model is None
    assert "path" in tool.input_schema.get("properties", {})


# 功能：纯文字 MCP 结果继续按换行拼接，工具主动报告的错误可返回给模型。
# 设计：为同一个工具依次注入正常与 isError 响应，对照检查结果和失败信息。
async def test_text_only_mcp_result_and_reported_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = McpClient()
    tool = McpTool(client, "test", McpToolDef("read", ""))
    parts = [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]
    monkeypatch.setattr(client, "_call", AsyncMock(side_effect=[
        {"content": parts},
        {"content": parts, "isError": True},
    ]))
    result = await tool.invoke({})
    assert result.content == "first\nsecond"
    assert result.content_blocks is None
    error = await tool.invoke({})
    assert error.is_error
    assert "first\nsecond" in error.content


# 功能：工具报告图文错误时，只返回失败说明，不披露截图及附带的文字。
# 设计：在同一响应中放入可识别的两种私有内容，检查工具错误的可见文本。
async def test_mcp_error_with_image_hides_its_contents(monkeypatch: pytest.MonkeyPatch) -> None:
    client = McpClient()
    parts = [
        {"type": "text", "text": "private caption"},
        {"type": "image", "mimeType": "image/png", "data": "cGl4ZWxz"},
    ]
    monkeypatch.setattr(client, "_call", AsyncMock(return_value={"isError": True, "content": parts}))
    result = await McpTool(client, "test", McpToolDef("capture", "")).invoke({})
    assert result.is_error and result.error_type == "tool_error"
    assert "failed" in result.content
    assert "private caption" not in result.content
    assert "cGl4ZWxz" not in result.content


# 功能：超长响应只影响当前调用，下一次调用跳过剩余数据并读到自己的回复。
# 设计：分批传入超长行、诊断和下一条 JSON，检查工具错误分类、发送次数及日志。
async def test_oversize_mcp_response_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    client = McpClient()
    writes = AsyncMock()
    monkeypatch.setattr(client, "_write_line", writes)
    reader = asyncio.StreamReader(limit=100)
    client._reader = reader
    tool = McpTool(client, "test", McpToolDef("capture", ""))
    reader.feed_data(b"x" * 101)
    result = await tool.invoke({})
    assert result.is_error and result.error_type == "tool_error"
    assert "response too large" in result.content

    reader.feed_data(b"private image tail" * 8 + b"\nprivate diagnostic\n")
    reader.feed_data(b'{"id":2,"result":{"content":[{"type":"text","text":"fresh"}]}}\n')
    with caplog.at_level(logging.DEBUG, logger="mini_claude.core.mcp.client"):
        second = await tool.invoke({})
    assert second.content == "fresh"
    assert writes.await_count == 2
    assert "private" not in caplog.text


# 为 MCP 返回值生成单行图片，允许用超宽图验证尺寸限制。
def _image_bytes(fmt: str, width: int = 1) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, 1)).save(output, format=fmt)
    return output.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
@pytest.mark.parametrize("truncated", [False, True])
# 功能：合法图片保留原始字节，截断的图片只能返回工具错误。
# 设计：四种格式分别移除最后一字节，覆盖仅检查文件头时容易遗漏的损坏。
async def test_mcp_image_integrity(monkeypatch: pytest.MonkeyPatch, fmt: str, truncated: bool) -> None:
    client = McpClient()
    raw = _image_bytes(fmt)
    data = base64.b64encode(raw[:-1] if truncated else raw).decode()
    mime = "image/" + fmt.lower()
    monkeypatch.setattr(client, "_call", AsyncMock(return_value={
        "content": [{"type": "image", "mimeType": mime, "data": data}],
    }))
    result = await McpTool(client, "test", McpToolDef("capture", "")).invoke({})
    if truncated:
        assert result.is_error and result.error_type == "tool_error"
        assert result.content_blocks is None and data not in result.content
    else:
        assert not result.is_error
        assert result.content_blocks[0]["source"]["data"] == data


@pytest.mark.parametrize("mime,data", [
    ("image/svg+xml", "AAAA"),
    ("image/png", "@@@"),
    ("image/png", "AAAA"),
    ("image/jpeg", base64.b64encode(_image_bytes("PNG")).decode()),
    ("image/png", base64.b64encode(_image_bytes("PNG", 8193)).decode()),
    ("image/png", "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF1sAAAAASUVORK5CYII="),
], ids=["unsupported", "invalid-base64", "not-image", "wrong-mime", "oversized", "bad-png-checksum"])
# 功能：拦截无效编码、损坏数据或声明格式不符的图片，错误说明中不带原始数据。
# 设计：通过 MCP 工具入口分别测试各种无效响应，确保错误不会被归类为可重试。
async def test_invalid_mcp_image_is_a_tool_error(
    monkeypatch: pytest.MonkeyPatch, mime: str, data: str
) -> None:
    client = McpClient()
    monkeypatch.setattr(client, "_call", AsyncMock(return_value={
        "content": [{"type": "image", "mimeType": mime, "data": data}],
    }))
    result = await McpTool(client, "test", McpToolDef("capture", "")).invoke({})
    assert result.is_error and result.error_type == "tool_error"
    assert result.content_blocks is None
    assert data not in result.content


@pytest.mark.parametrize("refresh_failed", [False, True])
# 功能：模型只收到新截图；刷新失败时，上一帧也不会随错误消息再次发送。
# 设计：记录两次成功或先成功后失败的完整模型请求，同时检查终端摘要。
async def test_image_reaches_next_model_step_and_events_only_show_summary(
    monkeypatch: pytest.MonkeyPatch, refresh_failed: bool,
) -> None:
    client = McpClient()
    tool = McpTool(client, "test", McpToolDef("capture", "Read a window"))
    registry = ToolRegistry()
    registry.register(tool)
    # Both observations contain a PNG plus companion text in wire order.
    png = base64.b64encode(_image_bytes("PNG")).decode()
    parts = [
        {"type": "text", "text": "window title"},
        {"type": "image", "mimeType": "image/png", "data": png},
        {"type": "text", "text": "window content"},
    ]
    success = {"content": parts}
    failure = {"isError": True, "content": [{"type": "text", "text": "Window closed."}]}
    monkeypatch.setattr(client, "_call", AsyncMock(side_effect=[
        success, failure if refresh_failed else success,
    ]))
    usage = UsageStats(input_tokens=50, output_tokens=3, context_pct=0.9)
    responses = iter([
        LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(uid, tool.name, {})], usage=usage)
        for uid in ("first", "second")
    ] + [LlmResponse(stop_reason="end_turn", text="done")])
    requests: list[list[dict[str, Any]]] = []

    # 留下本轮快照，避免后续上下文更新影响断言。
    async def chat(*, messages: list[dict[str, Any]], **kwargs: object) -> LlmResponse:
        requests.append(deepcopy(messages))
        return next(responses)

    provider, compactor = AsyncMock(), AsyncMock()
    provider.chat.side_effect = chat
    outputs: list[str] = []

    # 收集终端实际收到的工具完成事件内容。
    async def observe(event: BaseModel) -> None:
        if isinstance(event, ToolCallFinishedEvent):
            outputs.append(event.output)

    bus = EventBus()
    bus.subscribe(observe)
    context = ExecutionContext(run_id="r1", goal="read window", max_steps=3)
    await AgentLoop(provider, registry, bus, compactor=compactor).run(context)

    expected = [parts[0], {
        "type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png},
    }, parts[2]]
    assert requests[1][-1]["content"][0]["content"] == expected
    assert png not in str(requests[2][:-1])
    latest = requests[2][-1]["content"][0]
    if refresh_failed:
        assert latest["is_error"] and "Window closed" in latest["content"]
        assert outputs == ["[image: image/png]"]
    else:
        assert latest["content"] == expected
        assert outputs == ["[image: image/png]"] * 2
        compactor.compact.assert_not_awaited()
    assert context.status == "success"
