import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from mini_claude.cli.commands import chat

REQUEST = {
    "type": "permission.requested", "tool_use_id": "u", "tool_name": "bash",
    "params": {"command": "ls -la", "cwd": "workspace/dir"},
    "reason": "首次读取 [red]目录[/red]", "scope": "仅限当前目录",
    "choices": ["allow_once", "allow_session", "always_allow", "deny_once", "always_deny"],
}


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
