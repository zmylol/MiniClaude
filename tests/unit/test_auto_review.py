import asyncio
import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import PermissionGrantedEvent
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.permissions.review import user_request
from mini_claude.core.tools.builtin import WriteFileTool
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
# 将测试中的每次审批绑定到同一条独立的用户请求。
def request_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    token = user_request.set("整理项目资料")
    yield
    user_request.reset(token)


# 记录交给人工的请求并拒绝，避免把回退流程误判为模型批准。
async def _check(
    manager: PermissionManager, tool: str, params: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    request: dict[str, Any] = {}

    # 只响应已发布的审批卡。
    async def deny(event: dict[str, Any]) -> None:
        request.update(event)
        manager.respond(event["tool_use_id"], "deny_once")

    allowed, decision = await manager.check_and_wait("id", tool, params, "session", deny)
    assert allowed == (decision in {"model_allow", "auto_allow"})
    return decision, request


# 功能：模型只审批当前操作，收到完整参数与用户原文，不能发起工具调用或写入长期授权。
# 设计：回放轨迹中常见的带目录切换的管道和新建文档，重复调用相同工具验证没有复用模型结果。
async def test_review_each_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", 0, 0, 0)),
    ]))
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW\n")
    manager = PermissionManager(reviewer=reviewer, policy_file=Path("policy.toml"))
    for i, (tool, params) in enumerate([
        ("bash", {"command": "cd workspace && grep -n 标题 data.txt | head"}),
        ("write_file", {"path": "workspace/文档.md", "content": "a" * 300 + "末尾"}),
        ("playwright__browser_navigate", {"url": "https://example.org/docs"}),
        ("playwright__browser_wait_for", {"time": 1}),
        ("playwright__browser_snapshot", {}),
        ("playwright__browser_snapshot", {}),
    ], start=1):
        assert await _check(manager, tool, params) == ("model_allow", {})
        assert reviewer.chat.await_count == i
        call = reviewer.chat.await_args.kwargs
        assert call["tool_schemas"] == [] and call["system"]
        data = json.loads(call["messages"][0]["content"])
        assert data["user_request"] == "整理项目资料" and data["params"] == params
    assert not Path("policy.toml").exists()


@pytest.mark.parametrize("host", ["router.home.arpa", "localhost.localdomain", "printer.local"])
# 功能：本地专用域名直接交给用户，即使解析器会返回公网地址。
# 设计：模拟通配 DNS，断言不会将内部主机名发给解析器或审核模型。
async def test_local_names_require_user(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("93.184.216.34", 0))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    decision, event = await _check(
        PermissionManager(reviewer=reviewer), "playwright__browser_navigate", {"url": f"http://{host}/"},
    )
    assert decision == "deny_once" and event["reason"]
    lookup.assert_not_called()
    reviewer.chat.assert_not_called()


@pytest.mark.parametrize("addresses", [
    [], ["127.0.0.1"], ["10.0.1.1"], ["169.254.169.254"], ["100.64.0.1"], ["224.0.0.1"],
    ["::1"], ["::ffff:192.168.1.1"], ["93.184.216.34", "fd00::1"], socket.gaierror(),
])
# 功能：域名解析失败或任一地址非公网时必须转人工。
# 设计：离线模拟多种 IPv4 和 IPv6 结果，确保普通域名不能只靠外观通过审核。
async def test_non_public_resolution_requires_user(
    monkeypatch: pytest.MonkeyPatch, addresses: list[str] | OSError,
) -> None:
    lookup = AsyncMock()
    if isinstance(addresses, OSError):
        lookup.side_effect = addresses
    else:
        lookup.return_value = [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, 0)) for ip in addresses
        ]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    decision, event = await _check(
        PermissionManager(reviewer=reviewer), "playwright__browser_navigate", {"url": "https://example.org/"},
    )
    assert decision == "deny_once" and event["reason"]
    reviewer.chat.assert_not_called()


# 功能：模型审核期间域名改为指向内网时，原批准不能生效。
# 设计：同一个主机两次解析的结果不同，验证收到 ALLOW 后的复核。
async def test_navigation_rechecked_after_review(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(side_effect=[
        [(socket.AF_INET, 1, 6, "", ("93.184.216.34", 0))],
        [(socket.AF_INET, 1, 6, "", ("192.168.1.1", 0))],
    ])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    decision, event = await _check(
        PermissionManager(reviewer=reviewer), "playwright__browser_navigate", {"url": "https://example.org/"},
    )
    assert decision == "deny_once" and event["reason"]
    reviewer.chat.assert_awaited_once()


# 功能：审核模型吞掉超时取消时，不能继续发起新的 DNS 查询或批准导航。
# 设计：在首次解析成功后让模型等到截止时间再回复 ALLOW，检查转人工原因和解析次数。
async def test_expired_review_skips_dns_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("93.184.216.34", 0))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("mini_claude.core.permissions.review._REVIEW_TIMEOUT", 0.02)

    # 模拟超时后仍返回审批结果的客户端。
    async def late_reply(**kwargs: Any) -> LlmResponse:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return LlmResponse("end_turn", text="ALLOW")

    reviewer = AsyncMock()
    reviewer.chat.side_effect = late_reply
    decision, event = await _check(
        PermissionManager(reviewer=reviewer), "playwright__browser_navigate", {"url": "https://example.org/"},
    )
    assert decision == "deny_once" and "超时" in event["reason"]
    lookup.assert_awaited_once()


# 功能：高风险和无法约束的操作不交给审核模型，明确拒绝和已有授权继续优先。
# 设计：即使模型始终允许，也不能代批删除、越界、凭据、覆盖、浏览器交互和未知 MCP 操作。
async def test_manual_and_policy_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    Path("existing").touch()
    Path("policy.toml").write_text('[always]\nbash = "allow"\nblocked = "deny"\n')
    manager = PermissionManager(reviewer=reviewer, policy_file=Path("policy.toml"))
    assert await _check(manager, "blocked", {}) == ("auto_deny", {})
    assert await _check(manager, "bash", {"command": "ls"}) == ("auto_allow", {})
    assert await _check(manager, "read_file", {"path": "x"}) == ("auto_allow", {})
    for tool, params in [
        ("bash", {"command": "cd workspace && rm -rf old"}),
        ("bash", {"command": "sudo true"}),
        ("bash", {"command": "cat /etc/hosts"}),
        ("bash", {"command": "cat .env"}),
        ("bash", {"command": "curl -s https://example.org"}),
        ("read_file", {"path": ".env"}),
        ("write_file", {"path": "../out", "content": "no"}),
        ("write_file", {"path": ".mini/config.toml", "content": "no"}),
        ("write_file", {"path": "existing", "content": "no"}),
        ("read_window", {"app": "Browser"}),
        ("playwright__browser_navigate", {"url": "file:///tmp/secret"}),
        ("playwright__browser_navigate", {"url": "http://127.0.0.1/admin"}),
        ("playwright__browser_click", {"ref": "e3"}),
        ("other__send", {}),
    ]:
        decision, event = await _check(manager, tool, params)
        assert decision == "deny_once" and event["reason"], (tool, params)
    reviewer.chat.assert_not_called()


@pytest.mark.parametrize("reply", [
    LlmResponse("end_turn", text="ASK 无法确认是否会泄露隐私"),
    LlmResponse("end_turn", text="ALLOW?"),
    LlmResponse("max_tokens", text="ALLOW"),
    LlmResponse("end_turn", text="ALLOW", tool_calls=[ToolCallBlock("id", "bash", {})]),
    TimeoutError(), RuntimeError("sensitive detail"),
])
# 功能：不确定、输出不完整、越权调用和服务故障都转人工，并且不泄漏异常内容。
# 设计：所有场景走同一条实际审批路径，检查人工选项保留且收到可用的审批原因。
async def test_review_falls_back(reply: LlmResponse | Exception) -> None:
    reviewer = AsyncMock()
    reviewer.chat.side_effect = [reply]
    decision, event = await _check(PermissionManager(reviewer=reviewer), "bash", {"command": "pwd"})
    assert decision == "deny_once" and "allow_session" in event["choices"]
    assert "sensitive detail" not in event["reason"]
    if isinstance(reply, LlmResponse) and reply.text.startswith("ASK "):
        assert "无法确认是否会泄露隐私" in event["reason"]


# 功能：在模型审核期间关闭会话或改变操作目标，迟到的允许都不能生效。
# 设计：暂停审核并尝试提前回复和占用相同 ID，模拟其他会话与文件系统的并发变化。
@pytest.mark.parametrize("close", [False, True])
async def test_review_race(close: bool) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    # 等待并发操作完成再批准。
    async def approve(**kwargs: Any) -> LlmResponse:
        entered.set()
        await release.wait()
        return LlmResponse("end_turn", text="ALLOW")

    reviewer = AsyncMock()
    reviewer.chat.side_effect = approve
    manager = PermissionManager(reviewer=reviewer)
    write = {"path": "file", "content": "x"}
    task = asyncio.create_task(_check(manager, "write_file", write))
    await asyncio.wait_for(entered.wait(), 1)
    assert await _check(manager, "write_file", write) == ("auto_deny", {})
    manager.respond("id", "always_allow")
    if close:
        manager.cancel_session("session")
    else:
        Path("file").touch()
    release.set()
    assert await task == ("deny_once", {})
    assert not manager._pending


# 功能：敏感文件只能逐次确认，人工等待期间的路径变化仍能阻止执行。
# 设计：用指向工作区外的链接替换已展示的文件，确保敏感标记没有丢失原授权范围。
async def test_sensitive_target_changed(tmp_path: Path) -> None:
    manager = PermissionManager(reviewer=AsyncMock())
    target = Path(".env")
    target.touch()

    # 审批卡出现后再替换文件。
    async def approve(event: dict[str, Any]) -> None:
        assert event["choices"] == ["allow_once", "deny_once"]
        target.unlink()
        target.symlink_to(tmp_path.parent / "outside")
        manager.respond("id", "allow_once")

    result = await manager.check_and_wait("id", "write_file", {"path": ".env"}, "s", approve)
    assert result == (False, "deny_once")


@pytest.mark.parametrize(("tool", "params"), [
    ("read_file", {"path": "alias"}), ("list_dir", {"path": "alias"}),
    ("bash", {"command": "cat alias"}),
])
# 功能：同一工作区内两个敏感目标之间切换链接也需要重新审批。
# 设计：在审批卡发出时更换链接，核对展示的真实路径和最终拒绝决定。
async def test_sensitive_alias_retargeted(tool: str, params: dict[str, str]) -> None:
    manager = PermissionManager(reviewer=AsyncMock())
    first, second = Path(".env.development"), Path(".env.production")
    for path in (first, second):
        if tool == "list_dir":
            path.mkdir()
        else:
            path.touch()
    link = Path("alias")
    link.symlink_to(first)
    shown = []

    # 只改变链接目标，路径名和敏感级别保持不变。
    async def approve(event: dict[str, Any]) -> None:
        shown.append(event["scope"])
        link.unlink()
        link.symlink_to(second)
        manager.respond("id", "allow_once")

    result = await manager.check_and_wait("id", tool, params, "s", approve)
    assert result == (False, "deny_once")
    assert str(first.resolve()) in shown[0]


@pytest.mark.parametrize("params", [
    {"cwd": ".git", "command": "ls"}, {"cwd": "alias", "command": "ls"},
    {"command": "cd alias && pwd"}, {"cwd": ".git", "command": "ls | head"},
])
# 功能：敏感工作目录无论是否带路径参数都要逐次审批。
# 设计：同时覆盖目录别名、切换目录和复合命令，旧版只读授权也不能跳过人工确认。
async def test_sensitive_bash_directory(params: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    Path(".git").mkdir()
    Path("alias").symlink_to(".git")
    Path("policy.toml").write_text('[always]\nbash = "allow"\n')
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    manager = PermissionManager(reviewer=reviewer, policy_file=Path("policy.toml"))
    decision, event = await _check(manager, "bash", params)
    assert decision == "deny_once" and event["choices"] == ["allow_once", "deny_once"]
    reviewer.chat.assert_not_called()


# 功能：已关闭会话中迟到的后台调用不能复用旧任务的用户授权。
# 设计：在首次请求前关闭会话，保留父任务的请求上下文。
async def test_closed_session_rejects_late_review() -> None:
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    manager = PermissionManager(reviewer=reviewer)
    manager.cancel_session("session", reason="session_closed")
    assert await _check(manager, "bash", {"command": "pwd"}) == ("auto_deny", {})
    reviewer.chat.assert_not_called()


# 功能：批准事件发布期间会话关闭，工具在真正执行前仍要停止。
# 设计：在事件回调关闭父会话，验证后台任务不能写入本已获准创建的文件。
async def test_close_before_execution() -> None:
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    manager = PermissionManager(reviewer=reviewer)
    bus = EventBus()
    registry = ToolRegistry()
    registry.register(WriteFileTool())

    # 在模型批准和实际调用之间关闭会话。
    async def close(event: BaseModel) -> None:
        if isinstance(event, PermissionGrantedEvent):
            manager.cancel_session("s", reason="session_closed")

    bus.subscribe(close)
    call = ToolCallBlock("id", "write_file", {"path": "late.md", "content": "late"})
    result = await invoke_tool(registry, call, bus, "run", permission_manager=manager, session_id="s")
    assert result.error_type == "permission_denied" and not Path("late.md").exists()


# 功能：取消任务后，迟到的批准不得生效。
# 设计：模拟模型客户端吞掉取消异常并返回完整批准，调用方必须继续传播取消。
async def test_cancelled_review_cannot_approve() -> None:
    entered = asyncio.Event()

    # 复现取消后仍返回结果的客户端。
    async def delayed(**kwargs: Any) -> LlmResponse:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return LlmResponse("end_turn", text="ALLOW")

    reviewer = AsyncMock()
    reviewer.chat.side_effect = delayed
    manager = PermissionManager(reviewer=reviewer)
    task = asyncio.create_task(_check(manager, "bash", {"command": "pwd"}))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager._pending
