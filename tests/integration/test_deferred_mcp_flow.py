from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import anthropic
import httpx

from mini_claude.core.config import MiniConfig
from mini_claude.core.llm.provider import AnthropicProvider
from mini_claude.core.mcp.client import McpClient, McpToolDef
from mini_claude.core.mcp.server import McpServerManager
from mini_claude.core.mcp.tool import McpTool
from mini_claude.core.runner import AgentRunner
from mini_claude.core.trace.writer import TraceWriter
from tests.integration.test_window_read_flow import _sse


# 功能：验证 Flash 能通过工具搜索加载 MCP，最后一步仍保留引用但禁用工具。
# 设计：用真实 SDK 和追踪层发送三轮请求，只模拟模型 HTTP 响应和 MCP 客户端。
async def test_deferred_mcp_flow(tmp_path: Path) -> None:
    config = MiniConfig()
    config.llm.default_model = "deepseek-flash"
    config.agent.max_steps = 3
    client = AsyncMock(spec=McpClient)
    client.call_tool.return_value = "Opened"
    mcp = Mock(spec=McpServerManager)
    tool = McpTool(client, "playwright", McpToolDef("browser_navigate", "Navigate to URL"))
    mcp.get_tools.return_value = [tool]
    params = {"url": "https://example.org"}
    search = {"type": "tool_use", "id": "s", "name": "search_tools", "input": {"query": "browser navigate"}}
    navigate = {"type": "tool_use", "id": "n", "name": tool.name, "input": params}
    bodies: list[dict[str, Any]] = []

    # 记录 SDK 序列化后的请求，依次返回搜索、导航与最终回答。
    def model(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return _sse(search, "tool_use")
        if len(bodies) == 2:
            return _sse(navigate, "tool_use")
        return _sse({"type": "text", "text": "Done"}, "end_turn")

    http = httpx.AsyncClient(transport=httpx.MockTransport(model))
    async with anthropic.AsyncAnthropic(
        api_key="fixture", base_url="https://api.deepseek.com/anthropic", http_client=http,
    ) as sdk:
        runner = AgentRunner(
            config, provider=AnthropicProvider(config.llm.default_model, sdk), runs_dir=tmp_path,
            mcp_manager=mcp, trace=Mock(spec=TraceWriter),
        )
        outcome = await runner.run_and_capture("Open example.org")

    first, second, final = bodies
    tools = {t["name"]: t for t in first["tools"]}
    assert "defer_loading" not in tools["search_tools"]
    assert tools[tool.name]["defer_loading"] is True
    assert first["tools"] == second["tools"] == final["tools"]
    assert second["messages"][-2]["content"] == [search]
    result = second["messages"][-1]["content"][0]
    assert result == {
        "type": "tool_result", "tool_use_id": "s",
        "content": [{"type": "tool_reference", "tool_name": tool.name}],
    }
    assert final["messages"][-3]["content"][0] == result
    assert final["messages"][-1]["content"][0]["content"] == "Opened"
    assert final["tool_choice"] == {"type": "none"}
    client.call_tool.assert_awaited_once_with("browser_navigate", params)
    assert (outcome.status, outcome.result) == ("success", "Done")
