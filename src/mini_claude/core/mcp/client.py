from __future__ import annotations

import asyncio
import base64
import json
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image

from mini_claude.core.tools.base import ToolContent

log = logging.getLogger(__name__)


class McpServerUnavailableError(Exception):
    pass


class McpToolError(Exception):
    """MCP server 返回的应用层错误（连接正常，但工具调用失败）"""
    pass


# 按声明格式校验图片和像素数据，避免将原始内容或解码器异常传给模型。
def _validate_image(media_type: str, data: str) -> None:
    fmt = media_type.removeprefix("image/").upper()
    try:
        raw = base64.b64decode(data, validate=True)
        # Pillow 可以读取尾块不完整的 PNG 或 GIF，需要单独检查结束标记。
        if fmt == "PNG":
            if not raw.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
                raise ValueError
            with Image.open(BytesIO(raw), formats=("PNG",)) as image:
                image.verify()
        if fmt == "GIF" and not raw.endswith(b"\x00;"):
            raise ValueError
        with Image.open(BytesIO(raw), formats=(fmt,)) as image:
            if max(image.size) > 8192:
                raise McpToolError("image exceeds the 8192 pixel limit")
            image.load()
    except (OSError, ValueError, SyntaxError, LookupError, EOFError, Image.DecompressionBombError):
        raise McpToolError("invalid or mismatched image data") from None


@dataclass
class McpToolDef:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)


# 通过 stdio 或 TCP 与 MCP server 通信的 JSON-RPC 2.0 客户端
class McpClient:
    def __init__(self) -> None:
        self._id = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._discarding_line = False
        self._writer: asyncio.StreamWriter | None = None
        self._transport = ""
        self._lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None

    _STREAM_LIMIT = 64 * 1024 * 1024  # 64 MB，防止大响应触发 LimitOverrunError

    # 启动 stdio 子进程并完成 MCP initialize 握手
    async def connect_stdio(
        self,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
    ) -> None:
        import os
        merged_env = {**os.environ, **(env or {})}
        self._proc = await asyncio.create_subprocess_exec(
            command, *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=merged_env,
            limit=self._STREAM_LIMIT,
        )
        self._reader = self._proc.stdout
        self._writer_proc = self._proc.stdin
        self._transport = "stdio"
        # 后台持续读取 stderr，防止管道缓冲区满导致子进程阻塞
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await self._initialize()
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise

    # 通过 TCP 连接到 MCP server 并完成 initialize 握手
    async def connect_tcp(self, host: str, port: int) -> None:
        self._reader, tcp_writer = await asyncio.open_connection(host, port, limit=self._STREAM_LIMIT)
        self._tcp_writer = tcp_writer
        self._transport = "tcp"
        await self._initialize()

    # 发送 initialize 请求完成 MCP 握手
    async def _initialize(self) -> None:
        self._discarding_line = False
        await self._call("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "mini-claude", "version": "0.1"},
        })
        await self._notify("notifications/initialized", {})

    # 列出 MCP server 提供的工具定义
    async def list_tools(self) -> list[McpToolDef]:
        response = await self._call("tools/list", {})
        tools = []
        for t in response.get("tools", []):
            tools.append(McpToolDef(
                name=t.get("name", ""),
                description=t.get("description", ""),
                input_schema=t.get("inputSchema", {}),
            ))
        return tools

    # 纯文本结果沿用字符串；含图结果按原顺序转成 Messages API 内容块。
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolContent:
        try:
            response = await self._call("tools/call", {"name": name, "arguments": arguments})
        except (McpServerUnavailableError, OSError) as exc:
            # 连接中断时无法确认操作是否已生效，避免自动重放点击等操作。
            raise McpToolError(
                f"{exc}. Action may have completed. Check its effect before retrying."
            ) from exc
        items = response.get("content", [])
        if not any(item.get("type") == "image" for item in items):
            text = "\n".join(str(item["text"]) for item in items if item.get("type") == "text")
            if response.get("isError"):
                raise McpToolError(text or "tool execution failed")
            return text
        if response.get("isError"):
            raise McpToolError("tool execution failed with image content")

        parts: list[dict[str, Any]] = []
        for item in items:
            if item.get("type") == "text":
                parts.append({"type": "text", "text": str(item["text"])})
            elif item.get("type") == "image":
                media_type = item.get("mimeType")
                data = item.get("data")
                if media_type not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                    raise McpToolError("unsupported image MIME type")
                if not isinstance(data, str) or not data:
                    raise McpToolError("missing base64 image data")
                await asyncio.to_thread(_validate_image, media_type, data)
                parts.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": data},
                })
        return parts

    # 后台任务：持续读取 stderr 并记录日志，防止管道缓冲区满
    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                stderr_line = line.decode(errors="replace").rstrip()
                if stderr_line:
                    log.debug("mcp stderr: %s", stderr_line)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.debug("mcp stderr drain stopped", exc_info=True)

    # 关闭连接并终止 stdio 子进程
    async def close(self) -> None:
        if self._transport == "stdio" and self._proc is not None:
            proc = self._proc
            # 先让 npx 下的 Playwright 收到 EOF，主动断开扩展以便关组。
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                # 后代进程可能仍持有管道，强制终止后也要限制等待时间。
                for stop, timeout in ((None, 3.0), (proc.terminate, 1.0), (proc.kill, 1.0)):
                    if stop is not None:
                        with suppress(ProcessLookupError):
                            stop()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=timeout)
                        return
                    except TimeoutError:
                        continue
                log.warning("mcp: timeout closing process %s", proc.pid)
            except asyncio.CancelledError:
                # 取消可能发生在任一等待阶段，先回收子进程再传播取消。
                with suppress(ProcessLookupError):
                    proc.kill()
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                raise
            finally:
                if proc.returncode is not None:
                    self._proc = None
                if self._stderr_task is not None:
                    self._stderr_task.cancel()
                    await asyncio.gather(self._stderr_task, return_exceptions=True)
                    self._stderr_task = None
        elif self._transport == "tcp":
            writer = getattr(self, "_tcp_writer", None)
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

    # 发送 JSON-RPC 请求并等待响应；id 比较用字符串兼容服务端返回字符串 id 的情况
    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        req_id = self._id
        req_id_str = str(req_id)
        request = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        # Playwright 首次操作可能先等 90 秒授权，再用 20 秒导航。外层工具限时 120 秒。
        browser_call = method == "tools/call" and params["name"].startswith("browser_")
        async with self._lock:
            await self._write_line(json.dumps(request))
            while True:
                line = await self._read_line(115 if browser_call else 30)
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("mcp: ignoring non-JSON line")
                    continue
                msg_id = msg.get("id")
                if msg_id is None:
                    # server-initiated notification，忽略
                    log.debug("mcp: received server notification: %s", msg.get("method"))
                    continue
                if str(msg_id) == req_id_str:
                    if "error" in msg:
                        err = msg["error"]
                        raise McpToolError(
                            f"{err.get('message', str(err))} (code={err.get('code')})"
                        )
                    result: dict[str, Any] = msg.get("result", {})
                    return result

    # 发送 JSON-RPC 通知（无响应）
    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        notification = {"jsonrpc": "2.0", "method": method, "params": params}
        await self._write_line(json.dumps(notification))

    # 向 MCP server 写入一行 JSON
    async def _write_line(self, line: str) -> None:
        data = (line + "\n").encode()
        if self._transport == "stdio":
            w = self._proc.stdin if self._proc else None
            if w is None:
                raise McpServerUnavailableError("stdio writer unavailable")
            w.write(data)
            await w.drain()
        elif self._transport == "tcp":
            w = getattr(self, "_tcp_writer", None)
            if w is None:
                raise McpServerUnavailableError("tcp writer unavailable")
            w.write(data)
            await w.drain()

    # 读取一条消息；超长行只报错一次，后续读取会丢弃该行直到换行符。
    async def _read_line(self, timeout_s: float) -> str:
        reader = self._reader
        if reader is None:
            raise McpServerUnavailableError("reader unavailable")
        try:
            async with asyncio.timeout(timeout_s):
                while True:
                    try:
                        data = await reader.readuntil(b"\n")
                    except asyncio.LimitOverrunError as exc:
                        await reader.readexactly(exc.consumed)
                        if not self._discarding_line:
                            self._discarding_line = True
                            raise McpToolError("MCP response too large for the transport") from exc
                        continue
                    except asyncio.IncompleteReadError as exc:
                        data = exc.partial
                    if not data:
                        raise McpServerUnavailableError("MCP server closed connection")
                    if self._discarding_line:
                        self._discarding_line = False
                        continue
                    line = data.decode(errors="replace").strip()
                    if line:
                        return line
        except TimeoutError as exc:
            raise McpServerUnavailableError("MCP server read timeout") from exc
