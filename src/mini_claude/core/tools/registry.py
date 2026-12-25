from __future__ import annotations

from mini_claude.core.tools.base import BaseTool


class ToolRegistry:
    # 工具和加载方式一起保存，同名注册时一起替换。
    def __init__(self) -> None:
        self._tools: dict[str, tuple[BaseTool, bool]] = {}

    # 注册工具；同名覆盖
    def register(self, tool: BaseTool, *, defer_loading: bool = False) -> None:
        self._tools[tool.name] = (tool, defer_loading)

    # 按名称查找工具，不存在返回 None
    def get(self, name: str) -> BaseTool | None:
        entry = self._tools.get(name)
        return entry[0] if entry else None

    # 只从本次运行已注册的工具生成搜索目录。
    def deferred_catalog(self) -> dict[str, str]:
        return {tool.name: tool.description for tool, deferred in self._tools.values() if deferred}

    # 返回所有工具的 Anthropic 格式 schema 列表
    def tool_schemas(self) -> list[dict[str, object]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
                **({"defer_loading": True} if deferred else {}),
            }
            for tool, deferred in self._tools.values()
        ]
