from pathlib import Path
from typing import Any

import pytest

from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.permissions.policy import PermissionDecision, ToolPolicy, evaluate
from mini_claude.core.tools.builtin.list_dir import ListDirTool


# 在审批请求发出时模拟客户端作答，保留事件供检查。
async def _check(
    manager: PermissionManager, tool: str, params: dict[str, Any],
    decision: str = "deny_once", session: str = "a",
) -> tuple[str, dict[str, Any]]:
    request: dict[str, Any] = {}

    # 每次调用只允许产生一条待审批事件。
    async def reply(event: dict[str, Any]) -> None:
        assert not request
        request.update(event)
        manager.respond(event["tool_use_id"], decision)

    allowed, outcome = await manager.check_and_wait("uid", tool, params, session, reply)
    assert allowed == (outcome in {"allow_once", "allow_session", "always_allow", "auto_allow"})
    return outcome, request


# 功能：历史 Bash 授权只允许简单读取，复合命令、删除和脚本只能单次审批。
# 设计：原样回放含删除的命令，不执行任何 Shell，旧客户端误发的永久允许不能扩大范围。
@pytest.mark.parametrize("command", [
    "ls workspace/; rm -rf workspace/fanren", "python3 run.py", "ls && echo x > y",
    "cat $(pwd)/x", "echo x\nrm file", "cat nested/../../secret", "cat /etc/hosts",
    "ls -la | head", "echo $HOME", "bash -c pwd", "cat <(ls)", "ls -lL .",
])
async def test_unscoped_shell_is_never_auto_allowed(tmp_path: Path, command: str) -> None:
    policy = tmp_path / "policy.toml"
    policy.write_text('[always]\nbash = "allow"\n')
    mgr = PermissionManager(policy_file=policy)
    assert await _check(mgr, "bash", {"command": "ls -la"}) == ("auto_allow", {})
    for _ in range(2):
        outcome, event = await _check(mgr, "bash", {"command": command}, "always_allow")
        assert event["choices"] == ["allow_once", "deny_once"]
        assert event["reason"] and outcome == "allow_once"
    assert evaluate("bash", {"command": command}, ToolPolicy(PermissionDecision.ALLOW)) == PermissionDecision.ASK


# 功能：目录内只读命令共享会话授权，不能跨会话、跨目录或借助符号链接越界。
# 设计：同一目录分别通过 cwd 与 cd 前缀访问，再切换目录、会话和实际读取目标。
async def test_session_read_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/link").symlink_to(tmp_path.parent)
    mgr = PermissionManager(policy_file=tmp_path / "policy.toml")
    read = {"command": "ls -la", "cwd": "workspace"}
    outcome, event = await _check(mgr, "bash", read, "allow_session")
    assert outcome == "allow_session"
    assert "workspace" in event["scope"] and "allow_session" in event["choices"]
    assert await _check(mgr, "bash", {"command": "cd workspace && ls"}) == ("auto_allow", {})
    assert await _check(mgr, "bash", dict(read, command="cat notes.md")) == ("auto_allow", {})
    assert (await _check(mgr, "bash", read, session="b"))[0] == "deny_once"
    assert (await _check(mgr, "bash", {"command": "ls"}))[0] == "deny_once"
    assert (await _check(mgr, "bash", dict(read, command="cat link/private")))[0] == "deny_once"
    assert not (tmp_path / "policy.toml").exists()


# 功能：新建文件授权限定到工作区和父目录，同名已有文件必须重新确认。
# 设计：模拟旧版整工具授权和进程重启，并验证两个不同目录、同一文件的创建与覆盖。
async def test_scoped_persistence_and_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    policy = tmp_path / "policy.toml"
    policy.write_text('[always]\nwrite_file = "allow"\nbash = "deny"\n')
    mgr = PermissionManager(policy_file=policy)
    first = {"path": "work/one", "content": "ok"}
    assert (await _check(mgr, "write_file", first, "always_allow"))[0] == "always_allow"
    other = PermissionManager(policy_file=policy)
    assert await _check(other, "write_file", dict(first, path="work/two")) == ("auto_allow", {})
    assert await _check(other, "bash", {"command": "rm x"}) == ("auto_deny", {})
    (tmp_path / "work").mkdir()
    (tmp_path / "work/one").touch()
    assert (await _check(other, "write_file", first, "allow_session"))[0] == "allow_session"
    assert await _check(other, "write_file", first) == ("auto_allow", {})
    (tmp_path / "work/two").touch()
    assert (await _check(other, "write_file", dict(first, path="work/two")))[0] == "deny_once"
    monkeypatch.chdir(tmp_path / "work")
    assert (await _check(other, "write_file", first))[0] == "deny_once"


# 功能：跨工作区的文件、目录和敏感写入均不得命中已有授权。
# 设计：同时测试绝对路径和符号链接，递归列目录不能跟随链接读取外部内容。
async def test_filesystem_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    (tmp_path / "private.txt").touch()
    (root / "other").symlink_to(tmp_path)
    mgr = PermissionManager()
    for tool in ("read_file", "write_file", "list_dir"):
        for path in ("other/private.txt", str(tmp_path / "private.txt")):
            outcome, event = await _check(mgr, tool, {"path": path})
            assert outcome == "deny_once" and event["choices"] == ["allow_once", "deny_once"]
    for path in [".env", ".git/config", ".mini/config.toml"]:
        assert (await _check(mgr, "write_file", {"path": path}))[1]["choices"] == ["allow_once", "deny_once"]
    assert "private.txt" not in (await ListDirTool().invoke({"path": "."})).content


# 功能：导航授权按站点区分，同站点共用，表单操作与无法确认来源的地址不能沿用。
# 设计：对比不同协议、域名和含用户信息的地址，避免按字符串前缀识别站点。
async def test_browser_scope() -> None:
    mgr = PermissionManager()
    navigate = "playwright__browser_navigate"
    assert (await _check(mgr, navigate, {"url": "https://example.org/1"}, "allow_session"))[0] == "allow_session"
    assert await _check(mgr, navigate, {"url": "https://example.org/2"}) == ("auto_allow", {})
    for url in ["https://example.org.fake/", "http://example.org/", "https://example.org:8800/"]:
        assert (await _check(mgr, navigate, {"url": url}))[0] == "deny_once"
    for url in ["javascript:alert(1)", "file:///tmp", "https://a@example.org/", "https://[bad"]:
        assert (await _check(mgr, navigate, {"url": url}))[1]["choices"] == ["allow_once", "deny_once"]
    assert (await _check(mgr, "playwright__browser_click", {}))[1]["choices"] == ["allow_once", "deny_once"]


# 功能：任务管理和受限规划角色可直接执行，开放角色保留审批。
# 设计：使用实际内置角色，确保项目自定义的同名高权限角色不会继承只读授权。
async def test_internal_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    mgr = PermissionManager()
    for tool in ["task_create", "task_update", "task_list", "task_get", "agent_result"]:
        assert await _check(mgr, tool, {}) == ("auto_allow", {})
    planner = {"subagent_type": "planner"}
    assert await _check(mgr, "spawn_agent", planner) == ("auto_allow", {})
    assert (await _check(mgr, "spawn_agent", {}))[0] == "deny_once"
    profiles = tmp_path / ".mini/agents"
    profiles.mkdir(parents=True)
    (profiles / "planner.toml").write_text('[agent]\nallowed_tools = ["bash"]')
    assert (await _check(mgr, "spawn_agent", planner))[0] == "deny_once"


# 功能：同一会话关闭后撤销临时权限，空会话不共享临时授权。
# 设计：先复用授权再调用清理入口，验证同名会话也会重新发起审批。
async def test_session_grant_lifetime() -> None:
    mgr = PermissionManager()
    read = {"command": "ls"}
    await _check(mgr, "bash", read, "allow_session")
    mgr.cancel_session("a")
    assert (await _check(mgr, "bash", read))[0] == "deny_once"
    assert "allow_session" not in (await _check(mgr, "bash", read, session=""))[1]["choices"]


# 功能：同一工具 ID 的并发请求不会串用会话授权。
# 设计：第一个请求的回调内发起重名请求，旧请求必须仍能收到批准。
async def test_pending_id_collision() -> None:
    mgr = PermissionManager(timeout_s=0.1)

    # 模拟另一个会话与当前会话几乎同时申请相同的调用编号。
    async def collide(event: dict[str, Any]) -> None:
        assert await _check(mgr, "bash", {"command": "ls"}, session="b") == ("auto_deny", {})
        mgr.respond("uid", "allow_session")

    result = await mgr.check_and_wait("uid", "bash", {"command": "pwd"}, "a", collide)
    assert result == (True, "allow_session")


# 功能：旧版手写工具名仍能触发拒绝，旧版导航允许不能越过站点审批。
# 设计：加载含点号与冒号的工具名，新增一项授权后重启再次验证拒绝仍生效。
async def test_legacy_policy_names(tmp_path: Path) -> None:
    policy = tmp_path / "policy.toml"
    policy.write_text('[always]\ndocs__repo.lookup = "deny"\napi__do:x = "deny"\nplaywright__browser_navigate = "allow"\n')
    mgr = PermissionManager(policy_file=policy)
    _, event = await _check(mgr, "playwright__browser_navigate", {"url": "https://example.org/"}, "always_allow")
    assert event["scope"] == "https://example.org"
    mgr = PermissionManager(policy_file=policy)
    for tool in ("docs__repo.lookup", "api__do:x"):
        assert await _check(mgr, tool, {}) == ("auto_deny", {})


# 功能：无法保存工作区授权时仅本次放行。
# 设计：模拟不可写的配置目录，确认下一次同类调用仍需审批。
async def test_persistence_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = PermissionManager(policy_file=tmp_path / "policy.toml")

    # 模拟策略保存时发生写入错误。
    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("read only")

    monkeypatch.setattr("mini_claude.core.permissions.manager.save_policy_file", fail)
    assert (await _check(mgr, "bash", {"command": "ls"}, "always_allow"))[0] == "allow_once"
    assert (await _check(mgr, "bash", {"command": "ls"}, session="b"))[0] == "deny_once"


# 功能：最后一次审批刚刚回复时关闭会话，不能重新激活已撤销的授权。
# 设计：在同一事件循环中先 respond 再 cancel，模拟等待方尚未从 Future 恢复。
async def test_closing_session_wins_over_pending_grant() -> None:
    mgr = PermissionManager()

    # 让客户端在核心恢复执行前关闭会话。
    async def close(event: dict[str, Any]) -> None:
        mgr.respond("uid", "allow_session")
        mgr.cancel_session("a")

    result = await mgr.check_and_wait("uid", "bash", {"command": "ls"}, "a", close)
    assert result == (False, "deny_once")
    assert (await _check(mgr, "bash", {"command": "ls"}))[0] == "deny_once"
