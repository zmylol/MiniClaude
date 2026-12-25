from __future__ import annotations

import asyncio
import datetime
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC
from pathlib import Path
from typing import Any

from mini_claude.core.llm.base import LLMProvider
from mini_claude.core.permissions.policy import (
    DEFAULT_POLICIES,
    Assessment,
    PermissionDecision,
    ToolPolicy,
    assess,
    param_preview,
)
from mini_claude.core.permissions.review import one_shot_task, review, sensitive_scope
from mini_claude.core.permissions.storage import Grant, load_permissions, save_policy_file

logger = logging.getLogger(__name__)


# 生成审批事件的 UTC 时间戳。
def _now() -> str:
    return datetime.datetime.now(UTC).isoformat()


@dataclass
class _PendingRequest:
    session_id: str
    future: asyncio.Future[str] | None = None


# 管理工具调用权限：策略评估、用户审批挂起、session 级和持久化 always 缓存、超时
class PermissionManager:
    # 会话授权只保存在内存，工作区授权随策略文件加载。
    def __init__(
        self,
        policies: dict[str, ToolPolicy] | None = None,
        *,
        policy_file: Path | None = None,
        timeout_s: float = 60.0,
        reviewer: LLMProvider | None = None,
    ) -> None:
        self._reviewer = reviewer
        self._policies: dict[str, ToolPolicy] = policies or dict(DEFAULT_POLICIES)
        # tool_use_id → pending Future + metadata
        self._pending: dict[str, _PendingRequest] = {}
        self._session_grants: set[tuple[str, Grant]] = set()
        self._closed_sessions: set[str] = set()
        self._policy_file = policy_file.expanduser() if policy_file else None
        self._always: dict[str, str] = {}
        self._grants: set[Grant] = set()
        if self._policy_file:
            self._always, self._grants = load_permissions(self._policy_file)
        # 0 表示不超时
        self._timeout_s = timeout_s

    @property
    # 让执行模型根据当前审核方式选择合适的工具。
    def auto_review(self) -> bool:
        return self._reviewer is not None

    # 在审批和实际执行时使用同一策略，整工具拒绝优先。
    def assessment(
        self, tool_name: str, params: dict[str, Any], session_id: str = "",
    ) -> Assessment:
        parent = one_shot_task.get()
        if (
            session_id in self._closed_sessions or self._always.get(tool_name) == "deny"
            or (parent is not None and parent.cancelling())
        ):
            return Assessment(PermissionDecision.DENY)
        access = assess(tool_name, params, self._policies.get(tool_name))
        if self._reviewer is None or access.decision == PermissionDecision.DENY:
            return access
        scope = sensitive_scope(tool_name, params, access)
        if scope is not None:
            return replace(
                access, decision=PermissionDecision.ASK, requires_user=True, scope=scope,
                reason="涉及敏感文件或凭据" + (f"，{access.reason}" if access.reason else ""),
            )
        return access

    # 对工具名和参数执行静态评估，不挂起
    def evaluate(self, tool_name: str, params: dict[str, Any]) -> PermissionDecision:
        return self.assessment(tool_name, params).decision

    # 检查权限；如需 ask 则向客户端发事件并等待响应；返回 (allowed, decision_str)
    async def check_and_wait(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[bool, str]:
        access = self.assessment(tool_name, params, session_id)
        if tool_use_id in self._pending or access.decision == PermissionDecision.DENY:
            return False, "auto_deny"
        if access.decision == PermissionDecision.ALLOW:
            return True, "auto_allow"

        grant = Grant(str(Path.cwd()), tool_name, access.operation, access.scope)
        choices = ["allow_once", "deny_once"]
        if access.operation not in ("", "read_once") and not access.requires_user:
            # 旧整工具授权仅在可确认的简单只读 Bash 调用上沿用。
            if access.operation == "read" and self._always.get(tool_name) == "allow":
                return True, "auto_allow"
            if grant in self._grants or (session_id, grant) in self._session_grants:
                return True, "auto_allow"
            choices = ["allow_once", "always_allow", "deny_once", "always_deny"]
            if session_id:
                choices.insert(1, "allow_session")

        pending = _PendingRequest(session_id)
        self._pending[tool_use_id] = pending
        try:
            reason = access.reason
            if self._reviewer is not None and not access.requires_user:
                result = await review(self._reviewer, tool_use_id, tool_name, params, access)
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
                if (
                    self._pending.get(tool_use_id) is not pending
                    or self.assessment(tool_name, params, session_id) != access
                ):
                    return False, "deny_once"
                if result is None:
                    return True, "model_allow"
                reason = result
            if self._reviewer is not None and tool_name == "bash" and not access.operation:
                reason += "。人工允许后将在沙箱外执行"

            # 进入人工审批后才接受客户端响应，审核耗时不占用用户的答复时间。
            future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            pending.future = future
            await event_emitter({
                "type": "permission.requested",
                "tool_use_id": tool_use_id,
                "tool_name": tool_name,
                "params": params,
                "param_preview": param_preview(tool_name, params),
                "reason": reason,
                "scope": access.scope or "仅本次调用",
                "choices": choices,
                "session_id": session_id,
                "ts": _now(),
            })
            if self._timeout_s > 0:
                raw = await asyncio.wait_for(future, timeout=self._timeout_s)
            else:
                raw = await future
            # 客户端可能已经回复，但在本协程恢复前关闭了会话。
            if self._pending.get(tool_use_id) is not pending:
                return False, "deny_once"
        except TimeoutError:
            return False, "timeout"
        finally:
            if self._pending.get(tool_use_id) is pending:
                self._pending.pop(tool_use_id)

        # 老客户端可能仍提供整工具授权；只执行用户本次明确同意的调用。
        if raw not in choices:
            raw = "allow_once" if raw in ("always_allow", "allow_session") else "deny_once"
        if raw == "deny_once":
            return False, raw
        # 等待时文件可能被创建、被换成链接或由其他请求设为拒绝。
        if raw != "always_deny" and self.assessment(tool_name, params, session_id) != access:
            return False, "deny_once"
        if raw == "allow_session":
            self._session_grants.add((session_id, grant))
        if raw in ("always_allow", "always_deny"):
            if raw == "always_deny":
                self._always[tool_name] = "deny"
            grants = self._grants | {grant} if raw == "always_allow" else self._grants
            if self._policy_file:
                try:
                    save_policy_file(self._always, self._policy_file, grants=grants)
                except OSError:
                    logger.exception("permission: failed to save policy %s", self._policy_file)
                    if raw == "always_allow":
                        return True, "allow_once"
            self._grants = grants
        return raw != "always_deny", raw

    # 处理客户端返回的审批决策，返回请求是否仍然有效
    def respond(self, tool_use_id: str, decision: str) -> bool:
        req = self._pending.get(tool_use_id)
        if req is None:
            logger.warning("permission.respond: unknown tool_use_id=%s", tool_use_id)
            return False
        if req.future is not None and not req.future.done():
            req.future.set_result(decision)
            return True
        logger.warning("permission.respond: completed tool_use_id=%s", tool_use_id)
        return False

    # 客户端断连时拒绝该 session 所有待审批请求，防止 Future 永久挂起
    def cancel_session(self, session_id: str, reason: str = "client_disconnected") -> None:
        # 父会话结束后，尚未开始调用工具的后台子任务也不得获得新的授权。
        if reason == "session_closed" and self._reviewer is not None:
            self._closed_sessions.add(session_id)
        self._session_grants = {item for item in self._session_grants if item[0] != session_id}
        to_cancel = [
            uid for uid, req in self._pending.items()
            if req.session_id == session_id
        ]
        for uid in to_cancel:
            req = self._pending.pop(uid)
            if req.future is not None and not req.future.done():
                logger.debug(
                    "permission: cancel pending tool_use_id=%s reason=%s", uid, reason
                )
                req.future.set_result("deny_once")
