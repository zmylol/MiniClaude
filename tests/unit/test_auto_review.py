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
from mini_claude.core.tools.builtin import BashTool, WriteFileTool
from mini_claude.core.tools.builtin.bash import simple_read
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
        assert len(call["messages"]) == 1
        content = call["messages"][0]["content"]
        data = json.loads(content)
        assert data["user_request"] == "整理项目资料" and data["params"] == params
        assert data["tool"] == tool and data["workspace"] == str(Path.cwd())
        assert content == json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        assert ("read-only offline" in call["system"]) == (tool == "bash")
        assert ("requested new file" in call["system"]) == (tool == "write_file")
        assert ("signed in" in call["system"]) == tool.startswith("playwright__")
        if tool == "bash":
            assert "operation" not in data and "scope" not in data
        if tool == "write_file":
            assert data["operation"] == "create" and data["scope"] == str(Path.cwd() / "workspace")
    assert not Path("policy.toml").exists()


@pytest.mark.parametrize("command", [
    'cd "{root}" && find . -name README.md | sort',
    "grep 标题 {root}/README.md 2>/dev/null | head",
    "ls -la workspace/ 2>/dev/null | wc -l",
    "cd src && ls ../tests | head",
    "cd src && ls .. | head",
    'cd "src" && ls .. | head',
    "awk '{print $1 / $2}' data.txt",
    "cd ../ && grep 标题 README.md | head",
])
# 功能：项目绝对路径和丢弃标准错误不应跳过模型审批。
# 设计：复现子智能体常用的复合命令，确认模型收到原命令，用户不会收到审批卡。
async def test_workspace_shell_review(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    Path("src").mkdir()
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    params = {"command": command.replace("{root}", str(Path.cwd()))}
    if command.startswith("cd ../"):
        params["cwd"] = "src"
    assert await _check(PermissionManager(reviewer=reviewer), "bash", params) == ("model_allow", {})
    assert json.loads(reviewer.chat.await_args.kwargs["messages"][0]["content"])["params"] == params


@pytest.mark.parametrize("command", [
    "cat {root}/notes.txt", "cat ../notes.txt", "cd {root} && cat notes.txt",
    "cat ~/notes.txt", "head -n 1 $HOME/notes.txt", "tail -n 1 ../notes.txt",
])
# 功能：明确的外部只读命令可以由模型逐次批准，不能复用旧授权或依赖命令沙箱。
# 设计：在父目录放置测试文件，实际执行读取后要求模型转人工，核对范围和单次选项。
async def test_external_read_once(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    target = tmp_path / "notes.txt"
    target.write_text("outside data")
    Path("policy.toml").write_text('[always]\nbash = "allow"\n')
    reviewer = AsyncMock()
    reviewer.chat.side_effect = [
        LlmResponse("end_turn", text="ALLOW"), LlmResponse("end_turn", text="ASK 需要确认"),
    ]
    manager = PermissionManager(reviewer=reviewer, policy_file=Path("policy.toml"), timeout_s=0.1)
    registry = ToolRegistry()
    registry.register(BashTool())
    params = {"command": command.format(root=tmp_path)}
    result = await invoke_tool(
        registry, ToolCallBlock("id", "bash", params), EventBus(), "child", permission_manager=manager,
    )
    assert not result.is_error and result.content == "outside data"
    decision, event = await _check(manager, "bash", params)
    assert decision == "deny_once" and event["choices"] == ["allow_once", "deny_once"]
    assert reviewer.chat.await_count == 2 and str(target) in event["scope"]
    assert "需要确认" in event["reason"]


@pytest.mark.parametrize("command", [
    "head notes -n 1", "tail notes -n 1", "ls notes -l", "wc notes -c",
    "head -n", "tail -n notes",
])
# 功能：限定读取的选项必须在文件名前，-n 后必须有行数。
# 设计：macOS 会把文件名之后的选项当文件读取，检查两种授权均不跳过这些路径。
def test_simple_read_rejects_ambiguous_options(command: str) -> None:
    Path("notes").touch()
    assert simple_read(command) is None
    assert simple_read(command, once=True) is None


# 功能：沙箱不能访问同名前缀的相邻目录，单次读取也不能擅自跟随 ls 的链接。
# 设计：覆盖误把连字符当成路径边界、以及把链接改写成目录后泄露目录内容的情况。
async def test_shell_scope_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    (tmp_path / "alias").symlink_to(tmp_path)
    reviewer = AsyncMock()
    reviewer.chat.return_value = LlmResponse("end_turn", text="ALLOW")
    manager = PermissionManager(reviewer=reviewer)
    for command in (
        f"grep title {project}-copy/file | head", "ls -l ../alias",
        "ls .. | head", 'cd ".." && ls',
        "ls ../docs | head", "cd .. && ls | head", "ls 2>/dev/null-copy", "cat ../notes && rm ../notes",
    ):
        decision, event = await _check(manager, "bash", {"command": command})
        assert decision == "deny_once" and event["choices"] == ["allow_once", "deny_once"]
    reviewer.chat.assert_not_called()


# 功能：外部读取在审核期间切换目标必须作废，敏感链接不能交给模型批准。
# 设计：让父目录别名在模型回复前换成另一普通文件，再变为凭据，验证两次检查互不依赖。
async def test_external_read_rechecks_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    for name in ("a", "b", ".env"):
        (tmp_path / name).touch()
    alias = tmp_path / "alias"
    alias.symlink_to("a")

    # 模拟审核期间另一个进程修改符号链接。
    async def retarget(**kwargs: Any) -> LlmResponse:
        alias.unlink()
        alias.symlink_to("b")
        return LlmResponse("end_turn", text="ALLOW")

    reviewer = AsyncMock()
    reviewer.chat.side_effect = retarget
    manager = PermissionManager(reviewer=reviewer)
    params = {"command": "cat ../alias"}
    assert await _check(manager, "bash", params) == ("deny_once", {})
    alias.unlink()
    alias.symlink_to(".env")
    decision, event = await _check(manager, "bash", params)
    assert decision == "deny_once" and event["choices"] == ["allow_once", "deny_once"]
    reviewer.chat.assert_awaited_once()


# 功能：精简请求不能让原本需要人工确认的超长操作送交模型。
# 设计：构造完整审批数据刚超过上限、去掉空字段后低于上限的命令。
async def test_review_size_limit_before_compaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_claude.core.permissions.review.reviewed_shell_available", lambda: True)
    params = {"command": "grep 'x' file # "}
    data = {
        "user_request": user_request.get(), "tool": "bash", "params": params,
        "workspace": str(Path.cwd()), "operation": "", "scope": "",
    }
    params["command"] += "x" * (24_001 - len(json.dumps(data, ensure_ascii=False)))
    reviewer = AsyncMock()
    decision, event = await _check(PermissionManager(reviewer=reviewer), "bash", params)
    assert decision == "deny_once" and "过长" in event["reason"]
    reviewer.chat.assert_not_called()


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
        ("bash", {"command": "echo $OPENAI_API_KEY"}),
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
