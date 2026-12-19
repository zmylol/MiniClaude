from unittest.mock import AsyncMock

import pytest
from textual.widgets import Static

from mini_claude.core.permissions.policy import param_preview
from mini_claude.core.transport.socket_client import SocketClient
from mini_claude.tui.app import MiniTuiApp, PermissionBlock, PermissionSelect, ToolCallBlock


@pytest.mark.parametrize("width, resolution", [(80, "enter"), (40, "timeout"), (80, "external")])
# 功能：小窗口中完整显示截图审批说明，审批结束后恢复输入框和用量栏。
# 设计：在用量已显示时检查审批块的实际可见区域，覆盖本地按键、超时和其他客户端批准。
async def test_short_terminal_shows_entire_approval(monkeypatch, width, resolution):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock(spec=SocketClient)
    params = {"app": "Notes", "window_title": "Meeting Agenda"}
    event = {"run_id": "r", "tool_name": "read_window", "tool_use_id": "u"}
    async with app.run_test(size=(width, 14)) as pilot:
        app._session_id = "chat"
        app._busy = True
        app._handle_event({"type": "run.started", "run_id": "r"})
        app._handle_event({"type": "llm.token", "run_id": "r", "token": "准备读取窗口。"})
        app._handle_event({"type": "llm.usage", "run_id": "r", "input_tokens": 80, "output_tokens": 10})
        app._handle_event({"type": "tool.call_started", "params": params, **event})
        app._handle_event({
            "type": "permission.requested", "param_preview": param_preview("read_window", params),
            **event,
        })
        await pilot.pause()
        await pilot.pause()
        log = app.query_one("#log-view").region
        approval = app.query_one(PermissionBlock).region
        assert log.y <= approval.y < approval.bottom <= log.bottom
        assert app.query_one(PermissionSelect).has_focus
        if resolution == "enter":
            await pilot.press("enter")
            app._client.send_command.assert_awaited_once()
        if resolution == "timeout":
            app._handle_event({"type": "permission.denied", "decision": "timeout", **event})
        else:
            app._handle_event({"type": "permission.granted", "decision": "allow_once", **event})
        await pilot.pause()
        assert not app.query(PermissionSelect)
        prompt = app.query_one("#prompt")
        assert prompt.display and prompt.disabled and app.query_one("#usage").display
        app._handle_event({"type": "session.waiting_for_input", "session_id": "chat"})
        assert not prompt.disabled


# 功能：读屏审批显示完整目标和图片去向，展开结果时窗口标题保持原样。
# 设计：真实挂载终端界面，使用超长含标记标题，验证按键审批前后最终渲染的文字。
async def test_read_window_approval_and_result(monkeypatch):
    title = "[Draft][/red] " + "名" * 70 + " [final]"
    params = {"app": "TextEdit", "window_title": title}
    event = {"run_id": "test", "tool_name": "read_window", "tool_use_id": "u"}
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    client = AsyncMock(spec=SocketClient)
    app._client = client
    async with app.run_test(size=(100, 36)) as pilot:
        app._handle_event({"type": "tool.call_started", "params": params, **event})
        app._handle_event({
            "type": "permission.requested", "param_preview": param_preview("read_window", params),
            **event,
        })
        await pilot.pause()
        approval = app.query_one(PermissionBlock).query_one(Static)
        assert title in approval.render().plain
        assert "TextEdit" in approval.render().plain
        assert "configured model" in approval.render().plain
        assert "Always allow" in approval.render().plain
        assert "all apps and windows" in approval.render().plain
        assert "future sessions" in approval.render().plain
        await pilot.press("enter")
        await pilot.pause()
        client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "allow_once"},
        )
        app._handle_event({"type": "permission.granted", "decision": "allow_once", **event})
        await pilot.pause()
        assert title in approval.render().plain
        assert "已允许本次操作" in approval.render().plain
        output = f"Captured TextEdit window {title!r}."
        app._handle_event({"type": "tool.call_finished", "output": output, **event})
        block = app.query_one(ToolCallBlock)
        summary = block.query_one(".summary", Static)
        detail = block.query_one(".detail", Static)
        assert summary.render().plain == "▸ Window  TextEdit"
        assert not detail.display
        await pilot.click(".summary")
        assert detail.display and title in detail.render().plain
        assert output in detail.render().plain
