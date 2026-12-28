from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.bus.events import (
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
    SkillInvokedEvent,
)
from mini_claude.core.events.bus import EventBus
from mini_claude.core.memory.auto import extract_memory, review_excerpt
from mini_claude.core.permissions.review import run_task, user_request
from mini_claude.core.runs import new_run_id
from mini_claude.core.session.model import Session, SessionMode
from mini_claude.core.session.store import SessionStore
from mini_claude.core.skills.loader import SkillLoader

if TYPE_CHECKING:
    from mini_claude.core.llm.base import LLMProvider
    from mini_claude.core.runner import AgentRunner

SESSION_NOT_FOUND = -32010
SESSION_CLOSED = -32011
SESSION_BUSY = -32012
_MEMORY_WAIT_S = 2


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionManager:
    # 初始化会话管理器，辅助模型用于手动压缩和异步记忆回顾。
    def __init__(
        self,
        store: SessionStore,
        runner_factory: Callable[[], AgentRunner],
        bus: EventBus,
        provider: LLMProvider | None = None,
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._bus = bus
        self._provider = provider
        self._memory_tasks: set[asyncio.Task[None]] = set()
        self._memory_lock = asyncio.Lock()
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._skill_loader = SkillLoader()

    # 创建新 session 并写入 meta.json
    async def create(self, mode: SessionMode, title: str = "") -> Session:
        sid = f"sess-{uuid.uuid4().hex[:12]}"
        ts = _now()
        session = Session(
            id=sid,
            mode=mode,
            status="active",
            title=title,
            created_at=ts,
            updated_at=ts,
            run_ids=[],
        )
        self._sessions[sid] = session
        self._locks[sid] = asyncio.Lock()
        self._store.write_meta(session)
        await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
        return session

    # 处理用户消息，追加 thread 并启动一次 agent run
    async def send_message(self, sid: str, content: str, *, run_id: str | None = None) -> str:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")

            # 快速切换会话时给上一轮回顾留出短暂时间，同一会话已有完整历史。
            if not session.run_ids and self._memory_tasks:
                await asyncio.wait(self._memory_tasks, timeout=_MEMORY_WAIT_S)

            if session.status == "waiting_for_input":
                await self._bus.publish(SessionResumedEvent(session_id=sid, ts=_now()))

            self._store.append_message(sid, "user", content)
            await self._bus.publish(
                SessionMessageReceivedEvent(session_id=sid, content=content, ts=_now())
            )

            if not session.title:
                session.title = content[:40]

            run_id = run_id or new_run_id()
            session.run_ids.append(run_id)
            session.updated_at = _now()
            self._store.write_meta(session)

            # Skill 解析：检测 "/" 前缀，展开为系统提示覆盖和工具白名单
            goal = content
            system_prompt_override: str | None = None
            tool_whitelist: list[str] | None = None
            if content.startswith("/"):
                parts = content[1:].split(None, 1)
                skill_name = parts[0]
                arguments = parts[1] if len(parts) > 1 else ""
                skill = self._skill_loader.resolve(skill_name)
                if skill is not None:
                    goal = self._skill_loader.render_prompt(skill, arguments)
                    # 原始参数已在用户消息中，系统提示仅引用它，避免提升用户输入的指令权限。
                    system_prompt_override = self._skill_loader.render_prompt(
                        skill, "本轮用户消息中斜杠命令后的参数" if arguments else "",
                    )
                    tool_whitelist = skill.allowed_tools or None
                    await self._bus.publish(
                        SkillInvokedEvent(
                            skill_name=skill_name,
                            arguments=arguments,
                            run_id=run_id,
                            ts=_now(),
                        )
                    )

            runner = self._runner_factory()
            token = user_request.set(content)
            owner = run_task.set(asyncio.current_task())
            try:
                outcome = await runner.run_and_capture(
                    goal,
                    run_id=run_id,
                    session=session,
                    store=self._store,
                    system_prompt_override=system_prompt_override,
                    tool_whitelist=tool_whitelist,
                )
            finally:
                run_task.reset(owner)
                user_request.reset(token)
                # 后台子任务已继承本轮请求，父任务取消时也要撤销权限。
                if session.mode == "one_shot":
                    await self._close_locked(session)

            if self._provider is not None and outcome.status in ("success", "blocked"):
                task = asyncio.create_task(
                    self._remember(run_id, review_excerpt(content), review_excerpt(outcome.result))
                )
                self._memory_tasks.add(task)
                task.add_done_callback(self._memory_tasks.discard)

            if session.mode == "chat":
                session.updated_at = _now()
                session.status = "waiting_for_input"
                await self._bus.publish(
                    SessionWaitingForInputEvent(
                        session_id=sid,
                        last_run_id=run_id,
                        ts=session.updated_at,
                    )
                )
                self._store.write_meta(session)
            return run_id

    # 按回合结束顺序回顾，让后续纠正能看到并替换早先的约定。
    async def _remember(self, run_id: str, user: str, assistant: str) -> None:
        assert self._provider is not None
        async with self._memory_lock:
            await extract_memory(self._provider, run_id, user, assistant)

    # 退出时等待已提交的回顾落盘，超时后取消剩余任务。
    async def finish_memory_tasks(self) -> None:
        if self._memory_tasks:
            _, pending = await asyncio.wait(self._memory_tasks, timeout=_MEMORY_WAIT_S)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    # 持有会话锁时关闭会话，写入失败也要通知权限管理器。
    async def _close_locked(self, session: Session) -> None:
        session.status = "closed"
        session.updated_at = _now()
        try:
            self._store.write_meta(session)
        finally:
            await self._bus.publish(
                SessionClosedEvent(session_id=session.id, ts=session.updated_at)
            )

    # 关闭指定 session 并更新 meta.json
    async def close(self, sid: str) -> None:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            await self._close_locked(session)

    # 手动压缩指定 session 的 thread，将摘要持久化写入 thread.jsonl
    async def compact(self, sid: str, focus: str = "") -> Any:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        if self._provider is None:
            raise HandlerError(-32020, "provider not available for compaction")
        async with lock:
            from mini_claude.core.bus.commands import SessionCompactResult
            from mini_claude.core.compact.compactor import Compactor
            messages = self._store.read_messages(sid)
            session_dir = self._store.session_dir(sid)
            compactor = Compactor(self._bus, session_dir, sid)
            result = await compactor.compact_messages(messages, self._provider, focus=focus)
            if result is None:
                raise HandlerError(-32021, "compaction failed or not beneficial")
            self._store.write_compacted(sid, [
                {"role": "user", "content": result.summary_text},
                {"role": "assistant", "content": "Understood, I'll continue from this summary."},
            ])
            return SessionCompactResult(
                summary_tokens=result.summary_tokens,
                saved_tokens=max(0, result.original_token_estimate - result.summary_tokens),
            )

    # 读取指定 session 的完整 thread 历史
    async def get_history(self, sid: str) -> list[dict[str, Any]]:
        self._get_session(sid)
        return self._store.read_messages(sid)

    # 从内存索引取 session，不存在时抛 JSON-RPC 结构化错误
    def _get_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is None:
            raise HandlerError(SESSION_NOT_FOUND, "session not found")
        return session
