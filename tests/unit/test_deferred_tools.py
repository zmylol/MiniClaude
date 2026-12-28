from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from mini_claude.core.config import MiniConfig
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from mini_claude.core.loop import AgentLoop
from mini_claude.core.mcp.client import McpClient, McpToolDef
from mini_claude.core.mcp.server import McpServerManager
from mini_claude.core.mcp.tool import McpTool
from mini_claude.core.permissions.policy import PermissionDecision, evaluate
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session.store import SessionStore
from mini_claude.core.task.manager import TaskManager
from mini_claude.core.tools.builtin import SearchToolsTool
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry


# 用两个同前缀工具检查精确搜索、描述匹配和白名单隔离。
def _registry(
    tmp_path: Path, model: str = "deepseek-flash", allowed: list[str] | None = None,
    *, max_steps: int = 3, provider: str = "anthropic",
) -> ToolRegistry:
    config = MiniConfig()
    config.llm.provider = provider
    config.llm.default_model = model
    config.agent.max_steps = max_steps
    manager = Mock(spec=McpServerManager)
    client = AsyncMock(spec=McpClient)
    manager.get_tools.return_value = [
        McpTool(client, "web", McpToolDef("open", "Visit URL")),
        McpTool(client, "web", McpToolDef("open_tab", "Create tab")),
    ]
    return AgentRunner(config, mcp_manager=manager)._build_registry(
        TaskManager(tmp_path), tool_whitelist=allowed,
    )


@pytest.mark.parametrize(("model", "allowed"), [
    ("deepseek-v4-pro", None), ("claude-sonnet-4-6", None),
    ("deepseek-flash", ["read_file"]), ("deepseek-flash", ["web__open"]),
    ("deepseek-flash", ["read_file", "search_tools"]),
])
# 功能：其他模型、没有 MCP 工具或未开放搜索的技能保持原有工具集。
# 设计：限制技能仅允许一个工具，验证既不增加搜索入口也不隐藏该工具。
def test_eager_tools(tmp_path: Path, model: str, allowed: list[str] | None) -> None:
    schemas = _registry(tmp_path, model, allowed).tool_schemas()
    assert all("defer_loading" not in schema for schema in schemas)
    names = [schema["name"] for schema in schemas]
    assert "search_tools" not in names
    if allowed:
        assert names == [name for name in allowed if name != "search_tools"]
    else:
        assert "web__open" in names


@pytest.mark.parametrize(("provider", "steps"), [("anthropic", 2), ("openai", 3)])
# 功能：仅剩一次工具机会或使用 OpenAI 接口时，Flash 仍能直接使用 MCP。
# 设计：固定模型名，分别排除步数预算和接口不支持延迟加载的情况。
def test_flash_eager_mcp(tmp_path: Path, provider: str, steps: int) -> None:
    schemas = _registry(tmp_path, provider=provider, max_steps=steps).tool_schemas()
    tools = {s["name"]: s for s in schemas}
    assert "defer_loading" not in tools["web__open"]
    assert "search_tools" not in tools


# 功能：宽泛的搜索最多加载五个工具，精确名称可命中目录末尾。
# 设计：同一个前缀匹配六个工具，分别查询前缀与最后一个完整名称。
async def test_search_limits_broad_queries() -> None:
    tool = SearchToolsTool({f"demo__tool{i}": "Demo" for i in range(6)})
    broad = await tool.invoke({"query": "demo"})
    exact = await tool.invoke({"query": "demo__tool5"})
    assert len(broad.content_blocks or []) == 5
    assert exact.content_blocks == [{"type": "tool_reference", "tool_name": "demo__tool5"}]


# 功能：搜索只暴露技能允许的 MCP 工具，搜索权限不传递给工具本身。
# 设计：用允许列表排除同前缀工具，分别检查目录、搜索结果和审批策略。
async def test_search_is_scoped(tmp_path: Path) -> None:
    registry = _registry(tmp_path, allowed=["search_tools", "read_file", "web__open"])
    tools = {s["name"]: s for s in registry.tool_schemas()}
    assert "defer_loading" not in tools["read_file"]
    description = tools["search_tools"]["description"]
    assert isinstance(description, str)
    assert "web__open" in description and "web__open_tab" not in description
    assert evaluate("search_tools", {}) == PermissionDecision.ALLOW
    assert evaluate("web__open", {}) == PermissionDecision.ASK
    for query in ("web", "VISIT url"):
        call = ToolCallBlock("s", "search_tools", {"query": query})
        result = await invoke_tool(registry, call, EventBus(), "run")
        assert result.content_blocks == [{"type": "tool_reference", "tool_name": "web__open"}]
        assert "web__open" in result.content
    for query in ("read_file", "web__open_tab", "   "):
        call = ToolCallBlock("s", "search_tools", {"query": query})
        result = await invoke_tool(registry, call, EventBus(), "run")
        assert result.content and result.content_blocks is None


# 功能：精确命中时不加载同前缀工具，引用块不会阻止自动压缩。
# 设计：模拟达到阈值的工具搜索，检查压缩入口及回传的工具引用。
async def test_search_does_not_suppress_compaction(tmp_path: Path) -> None:
    provider = AsyncMock()
    provider.chat.side_effect = [
        LlmResponse("tool_use", [ToolCallBlock("s", "search_tools", {"query": "web__open"})],
                    usage=UsageStats(90, 1, context_pct=0.9)),
        LlmResponse("end_turn", text="ok"),
    ]
    compactor = AsyncMock()
    compactor.compact.return_value = None
    context = ExecutionContext("run", "test", max_steps=3)
    await AgentLoop(provider, _registry(tmp_path), EventBus(), compactor=compactor).run(context)
    assert context.messages[2]["content"][0]["content"] == [
        {"type": "tool_reference", "tool_name": "web__open"},
    ]
    compactor.compact.assert_awaited_once()


@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-pro"])
# 功能：工具下线或切换模型后，历史中失效的引用不再发给模型。
# 设计：保存并重放一次多工具搜索，验证仍可用的引用、调用 ID 和磁盘原文。
async def test_replay_filters_references(tmp_path: Path, model: str) -> None:
    refs = [{"type": "tool_reference", "tool_name": name} for name in ("web__open", "offline__get")]
    store = SessionStore(tmp_path)
    store.append_message("sid", "user", "test")
    store.append_message("sid", "assistant", [
        {"type": "tool_use", "name": "search_tools", "input": {"query": "open"}, "id": "s"},
    ])
    store.append_message("sid", "user", [{"type": "tool_result", "tool_use_id": "s", "content": refs}])
    history = store.read_messages("sid")
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse("end_turn", text="ok")
    context = ExecutionContext("run", "test", max_steps=3, prefill_messages=history)
    await AgentLoop(provider, _registry(tmp_path, model), EventBus()).run(context)
    block = provider.chat.call_args.kwargs["messages"][2]["content"][0]
    assert block["tool_use_id"] == "s"
    if model == "deepseek-flash":
        assert block["content"] == refs[:1]
    else:
        assert isinstance(block["content"], str) and block["content"]
    assert history[2]["content"][0]["content"] == refs
    assert store.read_messages("sid") == history
