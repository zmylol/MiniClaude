from __future__ import annotations

from typing import Any

from mini_claude.core.tools.base import image_summary


# 用文字摘要或传图错误替换图片结果，保留工具 ID 并保持原始消息不变。
def without_tool_images(message: dict[str, Any], *, error: str | None = None) -> dict[str, Any]:
    blocks = message.get("content")
    if message.get("role") != "user" or not isinstance(blocks, list):
        return message

    safe_blocks = blocks.copy()
    for index, block in enumerate(blocks):
        result = block.get("content")
        if block.get("type") != "tool_result" or not isinstance(result, list):
            continue
        summary = image_summary(result)
        if not summary:
            continue
        safe_blocks[index] = {**block, "content": summary}
        if error is not None:
            safe_blocks[index].update(content=error, is_error=True)
    return {**message, "content": safe_blocks}
