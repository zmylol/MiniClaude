from __future__ import annotations

import asyncio
import sys
from typing import Any

from mini_claude.core.config import MiniConfig
from mini_claude.core.transport.socket_client import IpcError, SocketClient

_DECISION_MAP: dict[str, str] = {
    "y": "allow_once",
    "s": "allow_session",
    "a": "always_allow",
    "n": "deny_once",
    "d": "always_deny",
}


class ChatPrinter:
    # 初始化 chat 模式的流式输出状态和待审批权限请求
    def __init__(self) -> None:
        self._inline = False
        self.session_id: str | None = None
        self.pending: dict[str, dict[str, Any]] = {}
        self.ready = asyncio.Event()

    # 若当前 LLM token 尚未换行，则补一个换行
    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    # 按事件类型打印 chat 输出、等待提示和权限审批请求
    async def handle(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")
        if t == "llm.token":
            if event.get("replace"):
                self._ensure_newline()
                print("[retry] ", end="")
            print(event.get("token", ""), end="", flush=True)
            self._inline = True
        elif t == "tool.call_started":
            self._ensure_newline()
            print(f"[tool] {event.get('tool_name', '')}")
        elif t == "permission.requested":
            if event.get("session_id", self.session_id) == self.session_id:
                self._ensure_newline()
                self.pending[event["tool_use_id"]] = event
                self.ready.set()
        elif t in ("permission.granted", "permission.denied"):
            self.pending.pop(event["tool_use_id"], None)
        elif t == "session.waiting_for_input":
            self._ensure_newline()
            print("[waiting for input]")
        elif t == "session.closed":
            self._ensure_newline()
            print("session closed.")


# 在线程池中读取 stdin，避免阻塞 socket event loop
async def _readline(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, prompt)


# 等待本轮消息完成期间依次处理审批，避免阻塞接收核心事件的协程。
async def _send_message(client: SocketClient, printer: ChatPrinter, content: str) -> None:
    sending = asyncio.create_task(client.send_command(
        "session.send_message", {"session_id": printer.session_id, "content": content},
    ))
    sending.add_done_callback(lambda _: printer.ready.set())
    try:
        while not sending.done():
            if not printer.pending:
                printer.ready.clear()
                await printer.ready.wait()
                continue
            uid, event = next(iter(printer.pending.items()))
            params = event.get("params") or {}
            preview = event.get("param_preview", "")
            if event["tool_name"] == "bash":
                preview = f"cwd={params.get('cwd') or '.'!r}  $ {params.get('command', preview)!r}"
            print(f"[permission] {event['tool_name']}  {preview}")
            for field in ("reason", "scope"):
                if event.get(field):
                    print(f"  {field}  {event[field]!r}")
            choices = event.get("choices") or [
                "allow_once", "always_allow", "deny_once", "always_deny",
            ]
            keys = {k: d for k, d in _DECISION_MAP.items() if d in choices}
            labels = {d: d.replace("_", " ") for d in choices}
            if event.get("choices"):
                labels["always_allow"] = "allow in workspace"
                labels["always_deny"] = "deny tool globally"
            print("  ".join(f"{k}={labels[d]}" for k, d in keys.items()))
            decision = keys.get((await _readline("> ")).strip().lower())
            if decision and printer.pending.pop(uid, None):
                await client.send_command(
                    "permission.respond", {"tool_use_id": uid, "decision": decision},
                )
        await sending
    finally:
        sending.cancel()


# 异步核心：创建 chat session，循环读取用户输入并发送到 daemon；权限请求时优先处理审批
async def _chat_async(config: MiniConfig) -> int:
    client = SocketClient(config.host, config.port)
    try:
        await client.connect()
    except (ConnectionRefusedError, OSError):
        print(f"error: core not running ({config.host}:{config.port})", file=sys.stderr)
        return 1

    printer = ChatPrinter()
    client.on_event(printer.handle)
    loop_task = asyncio.create_task(client.run_event_loop())

    try:
        await client.send_command(
            "event.subscribe",
            {
                "topics": ["session.*", "run.*", "tool.*", "llm.token", "permission.*"],
                "scope": "global",
            },
        )
        created = await client.send_command("session.create", {"mode": "chat"})
        session_id = str(created["session_id"])
        printer.session_id = session_id
        print(f"[session: {session_id}]")

        while True:
            try:
                content = (await _readline("> ")).strip()
                if content:
                    await _send_message(client, printer, content)
            except (EOFError, KeyboardInterrupt):
                break

        await client.send_command("session.close", {"session_id": session_id})
    except IpcError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        loop_task.cancel()
        try:
            await loop_task
        except asyncio.CancelledError:
            pass
        await client.close()
    return 0


# 执行 mini chat 命令
def cmd_chat(config: MiniConfig) -> None:
    try:
        exit_code = asyncio.run(_chat_async(config))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)
