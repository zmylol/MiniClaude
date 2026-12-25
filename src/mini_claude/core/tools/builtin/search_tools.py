from __future__ import annotations

from pydantic import BaseModel

from mini_claude.core.tools.base import BaseTool, ToolResult


class SearchToolsParams(BaseModel):
    query: str


class SearchToolsTool(BaseTool):
    name = "search_tools"
    params_model = SearchToolsParams
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }

    # 搜索入口只列出工具名称，避免完整描述占用初始上下文。
    def __init__(self, catalog: dict[str, str]) -> None:
        self._catalog = catalog
        self.description = (
            "Load MCP tools before calling them. Query by exact name or space-separated "
            "keywords matching the name and description. Returns up to 5 matches. "
            "Available tools: " + ", ".join(catalog)
        )

    # 精确名称只加载一个工具，否则按目录顺序匹配全部关键词。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        query = str(params["query"]).strip()
        words = query.casefold().split()
        matches = []
        if query in self._catalog:
            matches.append(query)
        elif words:
            for name, description in self._catalog.items():
                text = f"{name} {description}".casefold()
                if all(word in text for word in words):
                    matches.append(name)
                    if len(matches) == 5:
                        break
        if not matches:
            return ToolResult(content="No matching tools. Try a listed tool name.")
        return ToolResult(
            content="Loaded: " + ", ".join(matches),
            content_blocks=[{"type": "tool_reference", "tool_name": name} for name in matches],
        )
