import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.widgets import Static

from mini_claude.cli.commands import chat
from mini_claude.tui.app import MiniTuiApp, PermissionBlock, PermissionSelect

REQUEST = {
    "type": "permission.requested", "tool_use_id": "u", "tool_name": "bash",
    "params": {"command": "ls -la", "cwd": "workspace/dir"},
    "reason": "首次读取 [red]目录[/red]", "scope": "仅限当前目录",
    "choices": ["allow_once", "allow_session", "always_allow", "deny_once", "always_deny"],
}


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
        options = app.query_one(PermissionSelect)
        assert approval.region.bottom == options.region.y
        assert options.region.bottom <= 14
        assert "会话" in options._render_ui() and "工作区" in options._render_ui()
        await pilot.press("s")
        app._client.send_command.assert_awaited_once_with(
            "permission.respond", {"tool_use_id": "u", "decision": "allow_session"},
        )
        assert "会话" in approval.query_one(Static).render().plain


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
        await pilot.press("s", "2")
        app._client.send_command.assert_awaited_with(
            "permission.respond", {"tool_use_id": "legacy", "decision": "always_allow"},
        )


@pytest.mark.parametrize("choices,keys,decision", [
    (["allow_once", "deny_once"], ["a", "s", "n"], "deny_once"),
    (REQUEST["choices"], ["s"], "allow_session"),
])
# 功能：CLI 只接受核心提供的决策，输出权限范围和实际命令。
# 设计：模拟审批请求和标准输入，断言隐藏的快捷键不被发送，且当前请求保持可处理。
async def test_chat_permissions(choices, keys, decision, monkeypatch, capsys):
    client = AsyncMock(spec=chat.SocketClient)
    monkeypatch.setattr(chat, "SocketClient", MagicMock(return_value=client))
    monkeypatch.setattr(chat, "_readline", AsyncMock(side_effect=["检查目录", *keys, EOFError]))
    replied = asyncio.Event()

    # 和真实核心一样，只有收到审批回复后才让当前消息的 RPC 返回。
    async def send_command(method, params):
        if method == "session.send_message":
            await client.on_event.call_args.args[0](dict(REQUEST, session_id="chat", choices=choices))
            await asyncio.wait_for(replied.wait(), timeout=1)
        elif method == "permission.respond":
            replied.set()
        return {"session_id": "chat"}

    client.send_command.side_effect = send_command
    assert await chat._chat_async(MagicMock()) == 0
    client.send_command.assert_any_await(
        "permission.respond", {"tool_use_id": "u", "decision": decision},
    )
    output = capsys.readouterr().out
    assert all(value in output for value in ("首次读取", "仅限当前目录", "workspace/dir", "ls -la"))
    assert ("a=" in output) == ("always_allow" in choices)
