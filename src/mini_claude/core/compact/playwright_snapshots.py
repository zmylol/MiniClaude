from __future__ import annotations

import re
from typing import Any

# 固定版 Playwright MCP 仅为全页快照标注修订号，局部快照没有编号。
_SNAPSHOT = re.compile(r"^### Snapshot r\d+\n```yaml\n", re.M)
_PAGE = re.compile(r"^### Page\n- Page URL: (.+)$", re.M)
_OMITTED = "# Repeated lines omitted. Use the latest snapshot for element references."
_MIN_SAVINGS = 2048


# 从最新向前扫描，同一页仅省略与最新完整快照完全一致的开头和结尾。
def _compact(text: str, latest: dict[tuple[str, str], list[str]]) -> str:
    if "### Error" in text or text.count("### Snapshot") != 1:
        return text
    page = _PAGE.search(text)
    snapshot = _SNAPSHOT.search(text)
    if not page or not snapshot or page.end() >= snapshot.start():
        return text
    start = snapshot.end()
    end = text.find("\n```", start)
    if end <= start or not (end + 4 == len(text) or text.startswith("\n### ", end + 4)):
        return text
    # 单标签时 MCP 不输出 Open tabs，多标签时同时比对整个列表及当前选中项。
    tabs = text[:page.start()].partition("### Open tabs\n")[2]
    if "### Open tabs" in text and len(re.findall(r"^- \d+: \(current\) ", tabs, re.M)) != 1:
        return text
    lines = text[start:end].split("\n")
    newer = latest.setdefault((tabs, page[1]), lines)
    if newer is lines or end - start < _MIN_SAVINGS:
        return text
    limit = min(len(lines), len(newer))
    head = tail = 0
    while head < limit and lines[head] == newer[head]:
        head += 1
    while head + tail < limit and lines[-1 - tail] == newer[-1 - tail]:
        tail += 1
    shorter = "\n".join([_OMITTED, *lines[head:len(lines) - tail]])
    if end - start - len(shorter) < _MIN_SAVINGS:
        return text
    return text[:start] + shorter + text[end:]


# 按用户请求分段去重，按需复制工具结果，保留会话原文和本轮尚未读取的内容。
def compact_playwright_snapshots(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[tuple[str, str], list[str]] = {}
    request = messages
    for i in range(len(messages) - 1, 0, -1):
        message = messages[i]
        if message.get("role") != "user":
            continue
        blocks = message.get("content")
        if not isinstance(blocks, list) or any(
            not isinstance(block, dict) or block.get("type") != "tool_result" for block in blocks
        ):
            latest.clear()
            continue
        previous = messages[i - 1]
        calls = previous.get("content")
        if previous.get("role") != "assistant" or not isinstance(calls, list):
            continue
        tools = {
            c["id"]: c for c in calls if isinstance(c, dict)
            and c.get("type") == "tool_use" and isinstance(c.get("id"), str)
        }
        for j in reversed(range(len(blocks))):
            block = blocks[j]
            call = tools.get(str(block.get("tool_use_id")), {})
            tool = str(call.get("name", ""))
            text = block.get("content")
            if not tool.startswith("playwright__browser_") or not isinstance(text, str):
                continue
            # 标签编号会随新建或关闭标签发生变化，遇到管理操作后重新跟踪。
            if tool in ("playwright__browser_close", "playwright__browser_tabs") or (
                "- Current tab was closed:" in text
            ):
                latest.clear()
                continue
            if block.get("is_error"):
                continue
            compact = _compact(text, latest)
            if compact == text or i == len(messages) - 1:
                continue
            if request is messages:
                request = messages.copy()
            if request[i] is message:
                request[i] = {**message, "content": blocks.copy()}
            request[i]["content"][j] = {**block, "content": compact}
    return request
