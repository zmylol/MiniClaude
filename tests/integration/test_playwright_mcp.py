from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mini_claude.core.compact.playwright_snapshots import compact_playwright_snapshots
from mini_claude.core.config import McpServerConfig, MiniConfig, get_config
from mini_claude.core.context import ExecutionContext
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.mcp.client import McpClient, McpToolDef
from mini_claude.core.mcp.server import McpServerManager
from mini_claude.core.runner import AgentRunner


@pytest.fixture
# 只加载仓库中的浏览器配置，避免测试继承其他浏览器连接。
def playwright_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpServerConfig:
    config_path = Path(__file__).resolve().parents[2] / ".mini" / "config.toml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_CONFIG", str(config_path))
    for key in tuple(os.environ):
        if key.startswith("PLAYWRIGHT_MCP_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("PLAYWRIGHT_MCP_USER_DATA_DIR", str(tmp_path / "old-profile"))
    return next(s for s in get_config().mcp.servers if s.name == "playwright")


@pytest.mark.parametrize("token", ["", "test-token"])
# 功能：有令牌时自动新建并清理橙色后台组，没有令牌时隔离运行，均不弹出授权页。
# 设计：截取真实启动环境，注入同名组恢复选项，防止误接管旧组或把令牌写进配置日志。
async def test_background_tab_group(
    playwright_server: McpServerConfig, monkeypatch: pytest.MonkeyPatch, token: str,
) -> None:
    key = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
    monkeypatch.setenv(key, token)
    monkeypatch.setenv("PLAYWRIGHT_MCP_RESUME_SESSION", "1")
    monkeypatch.setenv("PLAYWRIGHT_MCP_CDP_ENDPOINT", "http://localhost:9222")
    monkeypatch.setenv("PLAYWRIGHT_MCP_CDP_HEADERS", "x-playwright-extension-resume-session:true")
    monkeypatch.setenv("PLAYWRIGHT_MCP_CONFIG", "old.json")
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(McpClient, "_initialize", AsyncMock())
    monkeypatch.setattr(McpClient, "_drain_stderr", AsyncMock())
    monkeypatch.setattr(McpClient, "list_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(McpClient, "close", AsyncMock())
    manager = McpServerManager()
    await manager.start_all([playwright_server])
    await manager.stop_all()
    args = spawn.call_args.args
    env = spawn.call_args.kwargs["env"]
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["OPENAI_API_KEY"] == ""
    assert not env.get("PLAYWRIGHT_MCP_USER_DATA_DIR")
    assert "--resume-session" not in args and env["PLAYWRIGHT_MCP_RESUME_SESSION"] == "0"
    assert not any(env.get(f"PLAYWRIGHT_MCP_{key}") for key in ("CDP_ENDPOINT", "CDP_HEADERS", "CONFIG"))
    extension = {"--extension", "--background", "--close-tabs-on-disconnect"}
    if token:
        assert env[key] == token
        playwright_server.env[key] = token
        assert token not in repr(playwright_server)
        assert extension.issubset(args)
        assert args[args.index("--session-name") + 1] == "miniclaude"
        assert args[args.index("--session-color") + 1] == "orange"
        assert not {"--headless", "--isolated", "--no-tab-group"}.intersection(args)
    else:
        assert not extension.intersection(args)
        assert {"--headless", "--isolated"}.issubset(args)


# 生成一次列举标签页的工具请求。
def _list_tabs() -> LlmResponse:
    call = ToolCallBlock("tabs", "playwright__browser_tabs", {"action": "list"})
    return LlmResponse(stop_reason="tool_use", tool_calls=[call])


@pytest.mark.parametrize("finish", ["success", "failed", "cancelled"])
# 功能：并发任务各用一个浏览器，结束、失败或取消只断开自己的连接。
# 设计：通过真实 runner 并行调用工具，阻塞其中一个，验证另一个收尾时不会重连或关闭它。
async def test_browser_per_run(
    playwright_server: McpServerConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, finish: str,
) -> None:
    monkeypatch.setenv("PLAYWRIGHT_MCP_EXTENSION_TOKEN", "test-token")
    opened: list[McpClient] = []
    closed: list[McpClient] = []
    calls: list[McpClient] = []
    names: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()

    # 记录握手时创建的独立客户端。
    async def connect(client: McpClient, *args: object) -> None:
        opened.append(client)

    # 暂停第一个任务，使第二个任务在它的工具调用期间完成。
    async def invoke(client: McpClient, name: str, arguments: object) -> str:
        names.append(name)
        calls.append(client)
        if len(calls) == 1:
            started.set()
            await release.wait()
        return "about:blank"

    # 只记录已经启动的连接。
    async def close(client: McpClient) -> None:
        if client in opened:
            closed.append(client)

    monkeypatch.setattr(McpClient, "connect_stdio", connect)
    monkeypatch.setattr(McpClient, "list_tools", AsyncMock(return_value=[McpToolDef("browser_tabs", "")]))
    monkeypatch.setattr(McpClient, "call_tool", invoke)
    monkeypatch.setattr(McpClient, "close", close)
    manager = McpServerManager()
    await manager.start_all([playwright_server])
    done = LlmResponse(stop_reason="end_turn", text="done")

    # 多轮运行共用守护进程的工具管理器，模型按脚本执行。
    async def run(*responses: object) -> str:
        provider = AsyncMock()
        provider.chat.side_effect = responses
        runner = AgentRunner(MiniConfig(), provider=provider, mcp_manager=manager, runs_dir=tmp_path)
        return (await runner.run_and_capture("test")).status

    try:
        before = len(opened)
        assert await run(done) == "success"
        assert len(opened) == before
        first = asyncio.create_task(run(_list_tabs(), done))
        try:
            await asyncio.wait_for(started.wait(), 2)
            end = ValueError() if finish == "failed" else done
            status = await run(_list_tabs(), _list_tabs(), end)
            assert status == ("failed" if finish == "failed" else "success")
            assert len(calls) == 3 and calls[1] is calls[2] and calls[0] is not calls[1]
            assert closed.count(calls[1]) == 1 and calls[0] not in closed
        finally:
            if finish == "cancelled":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                release.set()
                await first
        assert names == ["browser_tabs"] * 3
        assert closed.count(calls[0]) == 1
    finally:
        await manager.stop_all()


# 在本机提供一个带有长列表且点击后会改变按钮文字的测试页面。
async def _serve_page(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        if await reader.read(4096):
            writer.write(
                b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n"
                b"""<button onclick="this.textContent='Confirmed'">Start</button>"""
                + b"".join(f"<button>Row {i}</button>".encode() for i in range(150))
            )
            await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.integration
@pytest.mark.skipif(os.environ.get("MINI_TEST_PLAYWRIGHT") != "1", reason="Requires npx and Chrome")
# 功能：验证真实 Playwright 的导航和点击可复用元素编号，旧快照可压缩。
# 设计：用隔离浏览器访问本地页面，检查真实返回格式及最新引用是否保留。
async def test_playwright_navigate_and_click(playwright_server: McpServerConfig) -> None:
    manager = McpServerManager()
    async with await asyncio.start_server(_serve_page, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        try:
            await manager.start_all([playwright_server])
            tools = {tool.name: tool for tool in manager.get_tools()}
            page = await tools["playwright__browser_navigate"].invoke({
                "url": f"http://127.0.0.1:{port}/",
            })
            assert not page.is_error, page.content
            ref = re.search(r'button "Start".*?\[ref=([^\]]+)\]', page.content)
            assert ref and "Confirmed" not in page.content, page.content
            clicked = await tools["playwright__browser_click"].invoke({"target": ref.group(1)})
            assert not clicked.is_error and "Confirmed" in clicked.content, clicked.content

            ctx = ExecutionContext(run_id="test", goal="Click Start", max_steps=3)
            for action, result in [("navigate", page), ("click", clicked)]:
                ctx.add_assistant_message([{
                    "type": "tool_use", "id": action, "name": f"playwright__browser_{action}",
                }])
                ctx.add_tool_result(action, result.content)
            request = compact_playwright_snapshots(ctx.messages)
            old = request[2]["content"][0]["content"]
            assert "Start" in old and "Row 100" not in old
            assert request[-1]["content"][0]["content"] == clicked.content
        finally:
            await manager.stop_all()
