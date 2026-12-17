from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from mini_claude.core.config import McpServerConfig, get_config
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


# 在本机提供一个点击后会改变按钮文字的测试页面。
async def _serve_page(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        if await reader.read(4096):
            writer.write(
                b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n"
                b"""<button onclick="this.textContent='Confirmed'">Start</button>"""
            )
            await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.integration
@pytest.mark.skipif(os.environ.get("MINI_TEST_PLAYWRIGHT") != "1", reason="Requires npx and Chrome")
# 功能：验证真实 Playwright MCP 可以直接使用导航返回的元素编号点击并读取结果。
# 设计：用临时无头浏览器替代个人 Chrome，只访问本地测试页，检查两次调用的快照。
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
        finally:
            await manager.stop_all()
