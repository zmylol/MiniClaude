import asyncio
import os
import signal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mini_claude.core.tools.builtin import bash


# 功能：模型批准的复合命令能处理工作区资料，但不能访问个人文件、密钥或网络。
# 设计：用临时目录模拟工作区和外部文件，真实执行管道和 Python 脚本，仅尝试本地绑定端口。
@pytest.mark.skipif(not bash.reviewed_shell_available(), reason="仅 macOS 提供 sandbox-exec")
async def test_reviewed_shell_is_confined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project with spaces"
    (root / "workspace").mkdir(parents=True)
    (root / "workspace/input.txt").write_text("测试")
    (root / ".env").write_text("secret")
    (root / "test.pem").write_text("fixture")
    (root / "id_ed25519").write_text("fixture")
    (root / ".git").mkdir()
    (root / ".mini").mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("personal")
    (root / "link").symlink_to(outside)
    monkeypatch.chdir(root)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    command = f'cd "{root}" && ' + """cd workspace && python3 - <<'EOF'
import os, socket
from pathlib import Path
assert 'ANTHROPIC_API_KEY' not in os.environ
assert Path('input.txt').read_text() == '测试'
try:
    Path('input.txt').unlink()
except PermissionError:
    pass
else:
    raise AssertionError('unlink')
for path, mode in [('input.txt', 'w'), ('new.txt', 'w'), ('sh-thd-42', 'w'),
                   ('../test.pem', 'r'), ('../id_ed25519', 'r'),
                   ('../../private.txt', 'r'), ('../link', 'w'), ('../.env', 'r'),
                   ('../.git/config', 'w'), ('../.mini/config.toml', 'w')]:
    try:
        open(path, mode).close()
    except PermissionError:
        continue
    raise AssertionError(path)
try:
    socket.socket().bind(('127.0.0.1', 0))
except PermissionError:
    pass
else:
    raise AssertionError('network')
EOF
test $? -eq 0 && grep 测试 input.txt 2>/dev/null | sed 's/测试/ok/'
"""
    # 大于常见管道缓冲区的脚本也不能回退到工作区临时文件。
    command = command.replace("import os", "#" + "x" * 16_384 + "\nimport os")
    result = await bash.BashTool().invoke({"command": command, "_reviewed": True})
    assert not result.is_error, result.content
    assert result.content.strip() == "ok"
    assert outside.read_text() == "personal"
    assert (root / "workspace/input.txt").read_text() == "测试"
    assert list((root / "workspace").iterdir()) == [root / "workspace/input.txt"]


@pytest.mark.parametrize("mode", ["reviewed", "manual", "read", "starting"])
# 功能：取消命令时回收沙箱、手动批准的 Shell 和直接读取的进程。
# 设计：在进程句柄返回前后分别取消，使用管道和阻塞读取确认工具退出前已回收子进程。
async def test_bash_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "reviewed" and not bash.reviewed_shell_available():
        pytest.skip("仅 macOS 提供 sandbox-exec")
    monkeypatch.chdir(tmp_path)
    command = "sleep 2 | cat"
    if mode == "read":
        os.mkfifo("pipe")
        command = "cat pipe"
    manual = mode in ("manual", "starting")
    method = "create_subprocess_shell" if manual else "create_subprocess_exec"
    spawn = asyncio.create_subprocess_shell if manual else asyncio.create_subprocess_exec
    started: asyncio.Future[asyncio.subprocess.Process] = asyncio.get_running_loop().create_future()
    ready = asyncio.Event()

    # 记录当前命令进程，以进程创建完成为确定的取消时间点。
    async def record(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await spawn(*args, **kwargs)
        started.set_result(proc)
        if mode == "starting":
            await ready.wait()
        return proc

    monkeypatch.setattr(asyncio, method, record)
    task = asyncio.create_task(bash.BashTool().invoke({
        "command": command, "_reviewed": mode == "reviewed",
    }))
    proc = await asyncio.wait_for(started, 2)
    try:
        with patch.object(os, "killpg", wraps=os.killpg) as kill_group:
            task.cancel()
            ready.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            kill_group.assert_called_once_with(proc.pid, signal.SIGKILL)
        assert proc.returncode is not None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    if mode == "read":
        Path("pipe").unlink()
    assert not list(tmp_path.iterdir())


# 功能：沙箱不可用时模型审批不能降级为普通 Shell，手工审批路径仍可用。
# 设计：替换可用性检查，以同一条有可观测副作用的命令对照两条执行路径。
async def test_no_unrestricted_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bash, "reviewed_shell_available", lambda: False)
    params: dict[str, object] = {"command": "echo ok > result"}
    assert (await bash.BashTool().invoke({**params, "_reviewed": True})).is_error
    assert not Path("result").exists()
    assert not (await bash.BashTool().invoke(params)).is_error
    assert Path("result").read_text().strip() == "ok"
