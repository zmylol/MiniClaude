from unittest.mock import AsyncMock

from textual.widgets import Static

from mini_claude.core.permissions.policy import param_preview
from mini_claude.core.transport.socket_client import SocketClient
from mini_claude.tui.app import MiniTuiApp, PermissionBlock, ToolCallBlock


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
        approval = app.query_one(PermissionBlock)
        assert title in approval.visual.plain
        assert "TextEdit" in approval.visual.plain
        assert "configured model" in approval.visual.plain
        assert "Always allow" in approval.visual.plain
        assert "all apps and windows" in approval.visual.plain
        assert "future sessions" in approval.visual.plain
        await pilot.press("enter")
        await pilot.pause()
        client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "allow_once"},
        )
        assert title in approval.visual.plain
        assert "allowed (once)" in approval.visual.plain
        output = f"Captured TextEdit window {title!r}."
        app._handle_event({"type": "tool.call_finished", "output": output, **event})
        block = app.query_one(ToolCallBlock)
        summary = block.query_one(".summary", Static)
        detail = block.query_one(".detail", Static)
        assert summary.visual.plain == "▸ done  read_window"
        assert not detail.display
        await pilot.click(summary)
        assert detail.display and title in detail.visual.plain
        assert output in detail.visual.plain
