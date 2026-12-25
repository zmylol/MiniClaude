from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from mini_claude.core.compact.compactor import Compactor
from mini_claude.core.compact.playwright_snapshots import compact_playwright_snapshots
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.messages import without_tool_images
from mini_claude.core.llm.types import LlmResponse
from mini_claude.core.loop import AgentLoop
from mini_claude.core.tools.registry import ToolRegistry

_ROWS = "".join(f'- button "item {i}" [ref=e{i}]\n' for i in range(160))


# 模拟固定版本 MCP 在操作后返回的完整内联快照和独立事件。
def _snapshot(revision: int, tabs: str = "") -> str:
    return (
        "### Result\n- Action done\n" + tabs
        + "### Page\n- Page URL: https://example.org/\n"
        + f"### Snapshot r{revision}\n```yaml\n{_ROWS}"
        + f'- heading "price {revision}" [ref=e200]\n```\n### Events\n- Downloaded file'
    )


# 生成和 AgentLoop 一致的工具调用与结果对。
def _pair(i: int, text: str, tool: str = "playwright__browser_click") -> list[dict[str, Any]]:
    call = {"type": "tool_use", "name": tool, "id": str(i), "input": {}}
    result = {"type": "tool_result", "tool_use_id": str(i), "content": text}
    return [{"role": "assistant", "content": [call]}, {"role": "user", "content": [result]}]


# 功能：旧快照仅省略重复结构，保留独有文字、操作结果、事件及最新元素引用。
# 设计：连续十次操作后比较请求与原始历史，核实压缩幅度并排除原地改写。
def test_compact_repeated_snapshots() -> None:
    messages = [msg for i in range(1, 11) for msg in _pair(i, _snapshot(i))]
    before = deepcopy(messages)
    request = compact_playwright_snapshots(messages)
    assert messages == before
    assert request[-1] == before[-1]
    assert len(str(request)) < len(str(before)) // 3
    for i in range(1, 10):
        text = request[2 * i - 1]["content"][0]["content"]
        assert _ROWS not in text and f'heading "price {i}"' in text
        assert "Action done" in text and "Downloaded file" in text
        assert "https://example.org/" in text


@pytest.mark.parametrize("retry_failed", [False, True])
# 功能：主循环和压缩器发给模型的请求都只保留一份重复结构，不改写原始结果。
# 设计：同时模拟 413 后替换最新截图，保证复制旧快照时仍能保留图片发送失败的记录。
async def test_snapshot_request_and_fallback(tmp_path: Path, retry_failed: bool) -> None:
    ctx = ExecutionContext("run", "goal", 3)
    ctx.messages.extend(_pair(1, _snapshot(1)) + _pair(2, _snapshot(2)))
    ctx.messages[-2]["content"].append({"type": "tool_use", "id": "shot", "name": "read_window"})
    ctx.add_tool_result("shot", [{"type": "image", "source": {"media_type": "image/png", "data": "test"}}])
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse(stop_reason="end_turn", text="summary")
    await Compactor(EventBus(), tmp_path, "session").compact_messages(ctx.messages, provider)
    summary_request = provider.chat.call_args.kwargs["messages"][0]["content"]
    assert summary_request.count("item 100") == 1

    # 模拟 provider 在重试时替换最后一条消息。
    async def reply(messages: list[dict[str, Any]], **kwargs: Any) -> LlmResponse:
        messages[-1] = without_tool_images(messages[-1], error="413")
        if retry_failed:
            raise RuntimeError("retry failed")
        return LlmResponse(stop_reason="end_turn", text="done")

    provider.chat.side_effect = reply
    await AgentLoop(provider, ToolRegistry(), EventBus()).run(ctx)
    assert ctx.status == ("failed" if retry_failed else "success")
    request = provider.chat.call_args.kwargs["messages"]
    assert "item 100" not in request[2]["content"][0]["content"]
    assert request[4]["content"][0]["content"] == _snapshot(2)
    assert ctx.messages[2]["content"][0]["content"] == _snapshot(1)
    assert ctx.messages[4]["content"][1]["is_error"]
    assert ctx.messages[4]["content"][1]["content"] == "413"
    assert "## Step budget" not in str(ctx.messages)


# 功能：再次对话时复用旧任务内部的去重效果，两个目标各自保留最新快照。
# 设计：在两次连续点击后发起新的用户请求，第三张同页面快照不可替代上一任务的最后一张。
def test_previous_turn_keeps_its_own_latest_snapshot() -> None:
    messages = _pair(1, _snapshot(1)) + _pair(2, _snapshot(2))
    messages.append({"role": "user", "content": "Next task"})
    messages.extend(_pair(3, _snapshot(3)))
    request = compact_playwright_snapshots(messages)
    assert _ROWS not in request[1]["content"][0]["content"]
    assert request[2:] == messages[2:]


# 功能：相同 URL 的不同标签页各自保留最新完整快照。
# 设计：交错两页并回到首页，避免仅按地址或全局最后一次快照判断。
def test_compact_only_same_tab() -> None:
    first = "### Open tabs\n- 0: (current) [A](https://example.org/)\n- 1: [B](https://example.org/)\n"
    other = "### Open tabs\n- 0: [A](https://example.org/)\n- 1: (current) [B](https://example.org/)\n"
    messages = _pair(1, _snapshot(1, first)) + _pair(2, _snapshot(2, other)) + _pair(3, _snapshot(3, first))
    request = compact_playwright_snapshots(messages)
    assert _ROWS not in request[1]["content"][0]["content"]
    assert request[2:] == messages[2:]


@pytest.mark.parametrize("newer", [
    _snapshot(2).replace("Snapshot r2", "Snapshot"),
    _snapshot(2).split("\n```\n")[0],
    _snapshot(2).replace("example.org", "example.net"),
    _snapshot(2, "### Open tabs\n???\n"),
    _snapshot(2).replace("button", "link"),
    _snapshot(2).replace(_ROWS, "\n".join(reversed(_ROWS.splitlines())) + "\n"),
], ids=["partial", "truncated", "different URL", "ambiguous tabs", "different content", "reordered"])
# 功能：不能用不完整或不相关的新结果替换旧页面信息。
# 设计：分别提供局部、截断、跨页、标签不明、内容变化及次序变化的快照。
def test_keep_ambiguous_snapshots(newer: str) -> None:
    history = _pair(1, _snapshot(1)) + _pair(2, newer)
    assert compact_playwright_snapshots(history) == history


@pytest.mark.parametrize("older", [
    _pair(1, _snapshot(1), "bash"),
    _pair(1, _snapshot(1)) + _pair(3, "Closed", "playwright__browser_close"),
    _pair(1, _snapshot(1)) + [{"role": "user", "content": "Continue"}],
    _pair(1, _snapshot(1).replace(_ROWS, _ROWS[:80])),
])
# 功能：普通工具、旧任务、已关闭标签和短文本都不改写。
# 设计：让新旧文本高度相似，确认每个边界条件独立生效。
def test_keep_other_contexts(older: list[dict[str, Any]]) -> None:
    history = older + _pair(2, _snapshot(2))
    assert compact_playwright_snapshots(history) == history


# 功能：同一轮内其他工具的结果、错误和未配对的结果不参与快照压缩。
# 设计：用混合工具结果测试按 ID 配对和按需复制，防止整条消息被覆盖。
def test_compact_only_successful_matched_results() -> None:
    old = _pair(1, _snapshot(1))
    error = _pair(2, _snapshot(1))
    error[1]["content"][0]["is_error"] = True
    old[0]["content"].extend(error[0]["content"])
    old[1]["content"].extend(error[1]["content"] + _pair(3, _snapshot(1))[1]["content"])
    request = compact_playwright_snapshots(old + _pair(4, _snapshot(2)))
    assert _ROWS not in request[1]["content"][0]["content"]
    assert request[1]["content"][1:] == old[1]["content"][1:]


@pytest.mark.parametrize("missing", ["id", "name", "input"])
# 功能：旧会话中工具调用字段不完整时不影响本轮请求。
# 设计：分别省略必要字段，模拟从损坏或旧版会话加载的块。
def test_incomplete_call(missing: str) -> None:
    history = _pair(1, _snapshot(1)) + _pair(2, "Closed", "playwright__browser_tabs")
    del history[2]["content"][0][missing]
    assert compact_playwright_snapshots(history) == history
