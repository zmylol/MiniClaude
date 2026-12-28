from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

from mini_claude.core.tools.base import FileTool, ToolResult

_MAX_BYTES = 1 * 1024 * 1024  # 1 MB


class WriteFileParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str
    content: str


class WriteFileTool(FileTool):
    params_model = WriteFileParams
    name = "write_file"
    description = (
        "Write text content to a file, creating it (and any parent directories) if it "
        "does not exist, or overwriting it if it does. "
        "Path must be relative to the current working directory. "
        "Content size is limited to 1 MB."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the file (relative to current working directory).",
            },
            "content": {
                "type": "string",
                "description": "Text content to write.",
            },
        },
        "required": ["path", "content"],
    }

    # 每个 worker 只能写分配的文件，记录自己新建的草稿以便后续修订。
    def __init__(self, *, root: Path | None = None, writable: set[str] | None = None) -> None:
        super().__init__(root=root)
        self._writable = writable or set()
        self._drafts: set[Path] = set()

    # 写入文件内容；超 1MB 拒绝；禁止 .. 路径遍历；自动创建父目录
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = WriteFileParams.model_validate(params)
        path_str = p.path
        content = p.content

        path = self._path(path_str)
        if self._root is not None and str(Path(path_str)) not in self._writable:
            raise PermissionError(f"file not assigned to this worker: {path_str}")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_BYTES:
            return ToolResult(
                content=f"content too large: {len(encoded)} bytes (limit 1 MB)",
                is_error=True,
                error_type="runtime_error",
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        # 核心在参数校验后标记新建授权，排他打开以免并发写入变成覆盖。
        create = params.get("_create_only") and path not in self._drafts
        with path.open("x" if create else "w", encoding="utf-8") as file:
            file.write(content)
        if self._root is not None and create:
            self._drafts.add(path)

        return ToolResult(content=f"wrote {len(encoded)} bytes to {path_str}")
