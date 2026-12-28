from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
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
    # 仅用于错误分类，工具须显式抛出 RetryableToolError 才允许自动重试。
    error_type: str | None = None
    # 图文结果或工具引用使用结构化块，content 保留为可展示的简短说明。
    content_blocks: list[dict[str, Any]] | None = None


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]
    params_model: ClassVar[type[BaseModel] | None] = None

    # 执行工具调用，返回结果或错误
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...


class FileTool(BaseTool):
    # 仅隔离任务绑定根目录，普通调用仍沿用原有的路径与审批规则。
    def __init__(self, *, root: Path | None = None) -> None:
        self._root = root

    # 审批使用主工作区相对路径，执行时固定到独立工作树，不跟随链接或访问 Git 元数据。
    def _path(self, name: str) -> Path:
        path = Path(name)
        if ".." in path.parts:
            raise PermissionError(f"path traversal not allowed: {name}")
        if self._root is None:
            return path
        target = self._root / path
        if (
            path.is_absolute() or any(part.casefold() == ".git" for part in path.parts)
            or target.resolve() != target
        ):
            raise PermissionError(f"unsafe worktree path: {name}")
        return target
