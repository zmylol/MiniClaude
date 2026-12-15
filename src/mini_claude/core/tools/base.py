from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import BaseModel

type ToolContent = str | list[dict[str, Any]]


# 用图片格式生成可保存的摘要，省略同一截图附带的文字。
def image_summary(blocks: list[dict[str, Any]]) -> str:
    return " ".join(
        f"[image: {block['source']['media_type']}]" for block in blocks if block["type"] == "image"
    )


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    # "runtime_error" | "tool_error" | "timeout" | "schema_error" | "permission_denied"
    error_type: str | None = None
    # 仅在图文结果中设置；content 保留为可展示的简短说明。
    content_blocks: list[dict[str, Any]] | None = None


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]
    params_model: ClassVar[type[BaseModel] | None] = None

    # 执行工具调用，返回结果或错误
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
