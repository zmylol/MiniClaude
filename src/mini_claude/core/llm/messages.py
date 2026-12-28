from __future__ import annotations

from typing import Any

from mini_claude.core.tools.base import image_summary


# 切换模型或工具目录后，仅在回放副本中剔除失效引用，保留调用与结果的配对。
def filter_tool_references(message: dict[str, Any], available: set[str]) -> dict[str, Any]:
    blocks = message.get("content")
    if message.get("role") != "user" or not isinstance(blocks, list):
        return message

    filtered = blocks.copy()
    for index, block in enumerate(blocks):
        result = block.get("content")
        if block.get("type") != "tool_result" or not isinstance(result, list):
            continue
        kept = [
            item for item in result
            if item["type"] != "tool_reference" or item["tool_name"] in available
        ]
        if len(kept) != len(result):
            filtered[index] = {**block, "content": kept or "No matching tools available to load."}
    return {**message, "content": filtered}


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


# 请求过大时只替换本轮的图片结果，回写错误以便重试和后续会话都能看到。
def drop_oversize_images(messages: list[dict[str, Any]]) -> bool:
    if not messages:
        return False
    last = without_tool_images(
        messages[-1],
        error="Images could not be delivered: the request exceeded the size limit. "
        "Ask the user to reduce the window size or request one image at a time.",
    )
    if last == messages[-1]:
        return False
    messages[-1] = last
    return True
