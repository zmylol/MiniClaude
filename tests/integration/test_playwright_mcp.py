from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from mini_claude.core.compact.playwright_snapshots import compact_playwright_snapshots
from mini_claude.core.config import McpServerConfig, get_config
from mini_claude.core.context import ExecutionContext
from mini_claude.core.mcp.server import McpServerManager


@pytest.fixture
# 只加载仓库中的浏览器配置，避免测试继承其他浏览器连接。
def playwright_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpServerConfig:
    config_path = Path(__file__).resolve().parents[2] / ".mini" / "config.toml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_CONFIG", str(config_path))
    for key in tuple(os.environ):
        if key.startswith("PLAYWRIGHT_MCP_"):
            monkeypatch.delenv(key)
    return next(s for s in get_config().mcp.servers if s.name == "playwright")


# 功能：验证 MiniClaude 使用橙色后台标签页组，保留连接审批和断开时的页面。
# 设计：直接校验启动参数，防止隔离模式覆盖扩展模式或手动选中的标签被自动关闭。
def test_background_tab_group(playwright_server: McpServerConfig) -> None:
    args = playwright_server.args
    assert "--extension" in args and "--background" in args
    assert args[args.index("--session-name") + 1] == "MiniClaude"
    assert args[args.index("--session-color") + 1] == "orange"
    assert args[args.index("--cdp-timeout") + 1] == "90000"
    assert not {"--headless", "--isolated", "--no-tab-group", "--close-tabs-on-disconnect"} & set(args)
    assert playwright_server.env["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] == ""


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
    playwright_server.args.remove("--extension")
    playwright_server.args.remove("--background")
    playwright_server.args.extend(["--headless", "--isolated"])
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
