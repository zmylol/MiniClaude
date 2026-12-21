from unittest.mock import AsyncMock

import pytest
from textual.widgets import Static

from mini_claude.tui.app import MiniTuiApp, PermissionBlock, PermissionSelect, ToolCallBlock

REQUEST = {
    "type": "permission.requested", "tool_use_id": "u", "tool_name": "bash",
    "params": {"command": "ls -la", "cwd": "workspace/dir"},
    "reason": "首次读取 [red]目录[/red]", "scope": "仅限当前目录",
    "choices": ["allow_once", "allow_session", "always_allow", "deny_once", "always_deny"],
}


@pytest.mark.parametrize("session", ["other", "chat"])
# 功能：聊天输入时收到其他会话或后台审批，只有主动进入审批后才能使用授权快捷键。
# 设计：在输入 list 途中插入请求，检查 s 留在草稿中，并在审批结束后恢复编辑焦点。
async def test_approval_does_not_capture_typing(monkeypatch, session):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    app._session_id = "chat"
    async with app.run_test(size=(40, 14)) as pilot:
        app._handle_event({"type": "session.waiting_for_input", "session_id": "chat"})
        await pilot.press("l", "i")
        app._handle_event(dict(REQUEST, session_id=session))
        await pilot.pause()
        await pilot.press("s", "t")
        prompt = app.query_one("#prompt")
        assert prompt.has_focus and prompt.text == "list"
        app._client.send_command.assert_not_awaited()
        assert "Ctrl+G" in app.query_one(PermissionBlock).query_one(Static).render().plain
        await pilot.press("ctrl+g", "s")
        app._client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "allow_session"},
        )
        app._handle_event({"type": "permission.granted", "tool_use_id": "u", "decision": "allow_session"})
        await pilot.pause()
        assert prompt.has_focus and prompt.text == "list"


@pytest.mark.parametrize("key, event, decision, label", [
    ("s", "permission.denied", "deny_once", "已拒绝本次操作"),
    ("a", "permission.granted", "allow_once", "已允许本次操作"),
    ("y", "permission.denied", "timeout", "审批超时"),
    ("y", "permission.denied", "cancelled", "审批已取消"),
])
# 功能：审批摘要只使用核心返回的最终决策，等待期间不重复发送，也不切换到下一条。
# 设计：让核心在回复 RPC 后另行给出拒绝、降级、超时或取消事件，并在两者之间连续按键。
async def test_approval_waits_for_core(monkeypatch, key, event, decision, label):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    async with app.run_test() as pilot:
        app._handle_event(REQUEST)
        app._handle_event(dict(REQUEST, tool_use_id="next"))
        await pilot.pause()
        first, second = app.query(PermissionBlock)
        await pilot.press(key, "enter")
        app._client.send_command.assert_awaited_once()
        assert "需要确认" in first.query_one(Static).render().plain
        assert not second.display
        app._handle_event({"type": event, "tool_use_id": "u", "decision": decision})
        await pilot.pause()
        assert label in first.query_one(Static).render().plain
        assert second.display and app.query_one(PermissionSelect).has_focus


# 功能：审批发送失败后保留原请求并允许重试。
# 设计：首次发送抛出连接错误，改按拒绝后核对两次真实发送的请求编号和最后的摘要。
async def test_approval_send_failure_allows_retry(monkeypatch):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    app._client.send_command.side_effect = [OSError("disconnected"), {}]
    async with app.run_test() as pilot:
        app._handle_event(REQUEST)
        await pilot.pause()
        await pilot.press("s", "n")
        assert app._client.send_command.await_count == 2
        app._client.send_command.assert_awaited_with(
            "permission.respond", {"tool_use_id": "u", "decision": "deny_once"},
        )
        app._handle_event({"type": "permission.denied", "tool_use_id": "u", "decision": "deny_once"})
        await pilot.pause()
        assert "已拒绝" in app.query_one(PermissionBlock).query_one(Static).render().plain


# 功能：核心确认审批已失效时，TUI 应结束等待状态并恢复审批队列。
# 设计：RPC 返回 ok=False 且不再发送最终事件，模拟核心已清理 pending 请求的竞态。
async def test_stale_permission_response_does_not_leave_tui_waiting(monkeypatch):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    app._client.send_command.return_value = {"ok": False, "reason": "unknown_tool_use_id"}
    async with app.run_test() as pilot:
        app._handle_event(REQUEST)
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()

        block = app.query_one(PermissionBlock)
        assert "审批已取消" in block.query_one(Static).render().plain
        assert not app.query(PermissionSelect)
        assert not app.screen.has_class("approval")


# 功能：窄屏显示审批原因、范围和实际目录，通过快捷键仅授权当前会话。
# 设计：在带 Rich 标记的请求中检查纯文本和选项区域，核对发送给核心的决策。
async def test_tui_scoped_approval(monkeypatch):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    async with app.run_test(size=(40, 14)) as pilot:
        app._handle_event(dict(REQUEST, session_id="other", params={
            "command": "ls -la\x1b[2J", "cwd": "workspace/dir",
        }))
        await pilot.pause()
        approval = app.query_one(PermissionBlock)
        details = approval.query_one(Static).render().plain
        assert "其他会话  other" in details
        assert "\x1b" not in details and "\\x1b[2J" in details
        assert all(value in details for value in ("[red]目录[/red]", "仅限当前目录", "workspace/dir", "ls -la"))
        await pilot.press("s", "enter")
        app._client.send_command.assert_not_awaited()
        await pilot.press("ctrl+g")
        options = app.query_one(PermissionSelect)
        assert approval.region.bottom == options.region.y
        assert options.region.bottom <= 14
        assert "会话" in options._render_ui() and "工作区" in options._render_ui()
        await pilot.press("s")
        app._client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "allow_session"},
        )
        app._handle_event({"type": "permission.granted", "tool_use_id": "u", "decision": "allow_session"})
        await pilot.pause()
        assert "已在本会话允许" in approval.query_one(Static).render().plain


# 功能：高风险操作仅提供单次选择，隐藏的键位不可提交，旧事件仍可用原快捷键。
# 设计：排队两个不同范围的请求，在首个请求尝试跨范围快捷键，再用方向键及旧快捷键完成审批。
async def test_tui_one_time_choices_and_legacy_approval(monkeypatch):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    app._client = AsyncMock()
    async with app.run_test() as pilot:
        app._handle_event(dict(REQUEST, choices=["allow_once", "deny_once"]))
        app._handle_event(dict(REQUEST, tool_use_id="legacy", choices=[]))
        await pilot.pause()
        assert "始终" not in app.query_one(PermissionSelect)._render_ui()
        await pilot.press("a", "2", "s", "5", "d", "4")
        app._client.send_command.assert_not_awaited()
        await pilot.press("down", "enter")
        app._client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "deny_once"},
        )
        app._handle_event({"type": "permission.denied", "tool_use_id": "u", "decision": "deny_once"})
        await pilot.pause()
        await pilot.press("s", "2")
        app._client.send_command.assert_awaited_with(
            "permission.respond", {"tool_use_id": "legacy", "decision": "always_allow"},
        )


# 功能：模型批准只更新对应工具的摘要，执行结束后保留标记，不干扰人工审批。
# 设计：人工选项已获得焦点时插入另一个工具的自动审批，验证卡片数量、焦点和完成前后的摘要。
async def test_tui_model_approval_preserves_pending_request(monkeypatch):
    app = MiniTuiApp("127.0.0.1", 0)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    async with app.run_test() as pilot:
        app._handle_event(REQUEST)
        app._handle_event(dict(REQUEST, type="tool.call_started", tool_use_id="auto"))
        await pilot.pause()
        select = app.query_one(PermissionSelect)
        summary = app.query_one(ToolCallBlock).query_one(".summary", Static)
        assert "模型已批准" not in summary.render().plain
        app._handle_event({"type": "permission.granted", "tool_use_id": "auto", "decision": "model_allow"})
        await pilot.pause()
        assert "模型已批准" in summary.render().plain
        app._handle_event({"type": "tool.call_finished", "tool_use_id": "auto"})
        await pilot.pause()
        assert "模型已批准" in summary.render().plain
        assert "执行中" not in summary.render().plain
        assert len(app.query(PermissionBlock)) == 1 and app.focused is select
