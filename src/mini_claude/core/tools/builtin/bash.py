from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
from contextlib import suppress
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mini_claude.core.tools.base import BaseTool, ToolResult

_MAX_OUTPUT_BYTES = 64 * 1024  # 64 KB
_DEFAULT_TIMEOUT = 60
_READ_PROGRAMS = {
    "pwd": "/bin/pwd", "echo": "/bin/echo", "ls": "/bin/ls", "cat": "/bin/cat",
    "head": "/usr/bin/head", "tail": "/usr/bin/tail", "wc": "/usr/bin/wc",
}
_SANDBOX = "/usr/bin/sandbox-exec"
# 目录通过参数传入，避免路径中的引号被当作规则。默认拒绝网络和其他进程间通信。
_PROFILE = r"""
(version 1)
(deny default)
(allow process-fork sysctl-read)
(allow file-read-metadata (path-ancestors (param "WORKSPACE"))
    (path-ancestors "/Library/Developer/CommandLineTools") (literal "/usr")
    (literal "/System") (literal "/dev") (literal "/private/var/select/sh"))
(allow file-read* file-map-executable process-exec
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/System/Library") (subpath "/Library/Developer/CommandLineTools"))
(allow file-read* (literal "/dev/random") (literal "/dev/urandom") (literal "/"))
(allow file-read* file-write-data (literal "/dev/null"))
(allow file-read* (require-all (subpath (param "WORKSPACE"))
    (require-not (regex #"/\.|/id_(rsa|ed25519)|\.(pem|p12|key)"))))
"""


# 仅在系统支持且工作区不包含隐藏路径时，才允许模型审批复杂命令。
def reviewed_shell_available() -> bool:
    return (
        sys.platform == "darwin" and Path(_SANDBOX).is_file() and Path("/bin/dash").is_file()
        and not any(part.startswith(".") for part in Path.cwd().parts)
    )


# 解析工作区中的真实目录，拒绝越界、符号链接循环或不可用目录。
def resolve_bash_cwd(cwd: str) -> Path:
    try:
        directory = Path(cwd).resolve(strict=True)
        if directory.is_relative_to(Path.cwd()) and directory.is_dir():
            return directory
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("cwd must be an accessible directory in the workspace") from exc
    raise ValueError("cwd must be an existing directory in the workspace")


# 单次读取只展开明确的用户主目录前缀，不执行任意 Shell 表达式。
def _read_path(base: Path, value: str) -> Path:
    prefix, _, rest = value.partition("/")
    if prefix in ("~", "$HOME", "${HOME}"):
        return Path.home() / rest.lstrip("/")
    if "$" in value or "~" in value:
        raise ValueError("unsupported shell expansion")
    return base / value


# 可复用授权限于指定目录；单次审核可以指定其他目录，执行时固定为真实路径。
def simple_read(
    command: str, cwd: str = ".", *, once: bool = False,
) -> tuple[Path, list[str]] | None:
    match = re.fullmatch(r" *(?:cd +([\w./~${}][\w./~${}-]*) *&& *)?([\w. /~${}-]+)", command)
    if not match:
        return None
    if not once and ("~" in command or "$" in command):
        return None
    args = match[2].split()
    if not args or args[0] not in _READ_PROGRAMS:
        return None
    try:
        base = resolve_bash_cwd(cwd)
        if match[1]:
            if once:
                base = _read_path(base, match[1]).resolve(strict=True)
                if not base.is_dir():
                    return None
            else:
                prefix = Path(match[1])
                if prefix.is_absolute() or ".." in prefix.parts:
                    return None
                base = resolve_bash_cwd(str(base / prefix))
        # macOS 可能把首个文件名之后的选项当作文件，限定读取只接受前置选项。
        first_path = 1
        if args[0] in ("head", "tail") and len(args) > 1:
            if args[1] == "-n":
                if len(args) < 3 or not re.fullmatch(r"[0-9]+", args[2]):
                    return None
                first_path = 3
            elif re.fullmatch(r"-[0-9]+", args[1]):
                first_path = 2
        elif args[0] in ("ls", "wc"):
            option = r"-[alhtrS]+" if args[0] == "ls" else r"-[clmw]+"
            while first_path < len(args) and re.fullmatch(option, args[first_path]):
                first_path += 1
        for i, arg in enumerate(args[first_path:], first_path):
            if arg.startswith("-"):
                return None
            if once:
                if args[0] == "echo":
                    return None
                path = _read_path(base, arg)
                if args[0] == "ls" and path.is_symlink():
                    return None
                target = path.resolve(strict=True)
                if not (target.is_file() or target.is_dir()):
                    return None
                args[i] = str(target)
            elif (
                Path(arg).is_absolute() or ".." in Path(arg).parts
                or not (base / arg).resolve().is_relative_to(base)
            ):
                return None
    except (ValueError, OSError, RuntimeError):
        return None
    return base, [_READ_PROGRAMS[args[0]], *args[1:]]


# 单次授权包含工作目录和每个读取目标，不包含系统程序、选项或行数。
def read_scope(read: tuple[Path, list[str]]) -> str:
    base, argv = read
    return "\n".join([str(base), *(arg for arg in argv[1:] if arg.startswith("/"))])


class BashParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    command: str
    cwd: str = "."
    timeout: int = Field(default=_DEFAULT_TIMEOUT, ge=1, le=120)

    @field_validator("cwd")
    @classmethod
    # 在审批前固定子进程的工作目录。
    def validate_cwd(cls, value: str) -> str:
        return str(resolve_bash_cwd(value))


class BashTool(BaseTool):
    params_model = BashParams
    name = "bash"
    description = (
        "Execute a shell command and return its output (stdout + stderr combined). "
        "Non-interactive only — commands requiring user input will hang and time out. "
        "Prefer short, focused commands. Output is truncated at 64 KB."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute.",
            },
            "cwd": {
                "type": "string",
                "description": "Existing directory inside the workspace. Prefer this over cd.",
            },
            "timeout": {
                "type": "integer",
                "description": f"Maximum seconds to wait (default {_DEFAULT_TIMEOUT}, max 120).",
            },
        },
        "required": ["command"],
    }

    # 在子进程中执行 shell 命令，合并 stdout/stderr，超时或非零退出码时返回错误
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = BashParams.model_validate(params)
        command = p.command
        timeout = p.timeout

        try:
            # 限定读取直接启动系统程序，不让 PATH、CDPATH 或 Shell 改变审批目标。
            scope = params.get("_read_once")
            read = simple_read(command, p.cwd, once=scope is not None)
            if scope is not None and (not read or read_scope(read) != scope):
                raise PermissionError("Read target changed after approval")
            sandboxed = read is None and bool(params.get("_reviewed"))
            if read:
                directory, argv = read
                spawn = asyncio.create_subprocess_exec(
                    *argv, cwd=directory, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            elif sandboxed:
                if not reviewed_shell_available():
                    raise PermissionError("Model-approved shell requires macOS sandbox-exec")
                # macOS 的 dash 用管道传递 here-document，无需授予任何临时文件写权限。
                spawn = asyncio.create_subprocess_exec(
                    _SANDBOX, "-D", f"WORKSPACE={Path.cwd()}", "-p", _PROFILE,
                    "/bin/dash", "-c", command, start_new_session=True,
                    cwd=p.cwd, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    env={
                        "PATH": "/Library/Developer/CommandLineTools/usr/bin:/usr/bin:/bin",
                        "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
                    },
                )
            else:
                spawn = asyncio.create_subprocess_shell(
                    command, cwd=p.cwd, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            # 管道建立期间也可能收到取消，等到取得进程号才能回收整个进程组。
            starting = asyncio.create_task(spawn)
            try:
                proc = await asyncio.shield(starting)
                stdout_bytes, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except (TimeoutError, asyncio.CancelledError) as exc:
                try:
                    proc = await starting
                except Exception:
                    raise exc
                # 同时结束管道中的进程，避免取消工具后命令仍在执行。
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.communicate()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return ToolResult(
                    content=f"[timeout after {timeout}s]",
                    is_error=True,
                    error_type="timeout",
                )
        except Exception as exc:
            return ToolResult(content=str(exc), is_error=True, error_type="runtime_error")

        output = stdout_bytes.decode("utf-8", errors="replace")
        truncated = len(stdout_bytes) > _MAX_OUTPUT_BYTES
        if truncated:
            output = output[:_MAX_OUTPUT_BYTES] + "\n[truncated]"

        returncode = proc.returncode or 0
        if returncode != 0:
            return ToolResult(
                content=f"[exit {returncode}]\n{output}",
                is_error=True,
                error_type="command_failed",
            )
        return ToolResult(content=output or "[no output]")
