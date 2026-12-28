from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from mini_claude.core.bus.events import (
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import ToolCallBlock
from mini_claude.core.tools.base import ToolResult
from mini_claude.core.tools.errors import RetryableToolError
from mini_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from mini_claude.core.permissions.manager import PermissionManager

_DEFAULT_TIMEOUT: float = 120.0
_MAX_RETRIES: int = 2
_RETRY_BASE_S: float = 2.0  # backoff base; tests can monkeypatch to 0


def _now() -> str:
    return datetime.now(UTC).isoformat()


# 发布 ToolCallFailedEvent 并返回对应 ToolResult
async def _fail(
    bus: EventBus,
    run_id: str,
    tool_call: ToolCallBlock,
    error_class: str,
    error_message: str,
    elapsed_ms: int,
    *,
    attempt: int = 1,
) -> ToolResult:
    await bus.publish(
        ToolCallFailedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            error_class=error_class,
            error_message=error_message,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
            ts=_now(),
        )
    )
    return ToolResult(content=error_message, is_error=True, error_type=error_class)


# 校验参数、检查权限、限时调用工具、发布进度事件，失败时指数退避重试，返回 ToolResult（不抛异常）
async def invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float | None = None,
    *,
    permission_manager: PermissionManager | None = None,
    session_id: str = "",
) -> ToolResult:
    t0 = time.monotonic()

    await bus.publish(
        ToolCallStartedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            ts=_now(),
        )
    )

    def elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    tool = registry.get(tool_call.name)
    if tool is None:
        return await _fail(
            bus, run_id, tool_call,
            "runtime_error", f"unknown tool: {tool_call.name}", elapsed(),
        )

    params = dict(tool_call.input)
    if tool.params_model is not None:
        try:
            # 审批和执行使用同一份校验后的显式参数，固定 cwd 等规范化路径。
            params = tool.params_model.model_validate(params).model_dump(exclude_unset=True)
        except ValidationError as exc:
            return await _fail(
                bus, run_id, tool_call,
                "schema_error", str(exc), elapsed(),
            )

    if permission_manager is not None:
        approved = permission_manager.assessment(tool_call.name, params, session_id)
        requested = False
        terminal_sent = False

        # 将审批请求关联到本次运行。
        async def _emit_permission(raw: dict[str, Any]) -> None:
            nonlocal requested
            requested = True
            await bus.publish(PermissionRequestedEvent(**raw, run_id=run_id))

        # 终态事件必须在取消传播前送入事件总线，避免客户端永久保留审批卡。
        async def _publish_terminal(event: PermissionGrantedEvent | PermissionDeniedEvent) -> None:
            nonlocal terminal_sent
            if terminal_sent:
                return
            task = asyncio.create_task(bus.publish(event))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                terminal_sent = True
                raise
            terminal_sent = True

        try:
            allowed, decision = await permission_manager.check_and_wait(
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                params=params,
                session_id=session_id,
                event_emitter=_emit_permission,
            )
            if allowed:
                if decision not in ("auto_allow",):
                    await _publish_terminal(
                        PermissionGrantedEvent(
                            run_id=run_id,
                            tool_use_id=tool_call.id,
                            decision=decision,
                            ts=_now(),
                        )
                    )
            else:
                if decision != "auto_deny":
                    await _publish_terminal(
                        PermissionDeniedEvent(
                            run_id=run_id,
                            tool_use_id=tool_call.id,
                            decision=decision,
                            ts=_now(),
                        )
                    )
                return await _fail(
                    bus, run_id, tool_call,
                    "permission_denied",
                    "Permission denied by user. You may not execute this command. "
                    "Try an alternative approach or ask the user what to do.",
                    elapsed(),
                )
        except asyncio.CancelledError:
            # 外层取消也要关闭已发出的审批卡和批次状态。
            if requested and not terminal_sent:
                await _publish_terminal(PermissionDeniedEvent(
                    run_id=run_id, tool_use_id=tool_call.id, decision="cancelled", ts=_now(),
                ))
            if tool.name == "run_workers":
                await _fail(bus, run_id, tool_call, "cancelled", "批次已取消", elapsed())
            raise

    # 并行批次的每个 worker 已有独立步数和审批时限，外层只响应显式超时和取消。
    batch = tool.name == "run_workers" or (
        tool.name == "spawn_agent" and params.get("subagent_type") == "coordinator"
    )
    if timeout is None and not batch:
        timeout = _DEFAULT_TIMEOUT
    attempt = 1
    while True:
        try:
            # 事件处理器和并发任务可能改变实际目标，每次执行前复核，禁止只读降级到 Shell。
            invocation = dict(params)
            if permission_manager is not None:
                if permission_manager.assessment(tool_call.name, params, session_id) != approved:
                    return await _fail(
                        bus, run_id, tool_call, "permission_denied",
                        "Target or permission changed. Request approval again.", elapsed(),
                    )
                if approved.operation == "create":
                    invocation["_create_only"] = True
                if approved.operation == "read_once":
                    invocation["_read_once"] = approved.scope
                if tool_call.name == "bash" and decision == "model_allow":
                    invocation["_reviewed"] = True
            async with asyncio.timeout(timeout):
                result = await tool.invoke(invocation)
        except asyncio.CancelledError:
            if tool.name == "run_workers":
                await _fail(bus, run_id, tool_call, "cancelled", "批次已取消", elapsed())
            raise
        except RetryableToolError as exc:
            failure = await _fail(
                bus, run_id, tool_call, exc.error_type, str(exc), elapsed(), attempt=attempt,
            )
            if attempt > _MAX_RETRIES:
                return failure
            await asyncio.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
            attempt += 1
            continue
        except TimeoutError:
            return await _fail(
                bus, run_id, tool_call,
                "timeout", f"tool timed out after {timeout}s", elapsed(),
                attempt=attempt,
            )
        except Exception as exc:
            return await _fail(
                bus, run_id, tool_call, "runtime_error", str(exc), elapsed(), attempt=attempt,
            )

        if result.is_error:
            return await _fail(
                bus, run_id, tool_call, result.error_type or "runtime_error",
                result.content, elapsed(), attempt=attempt,
            )

        await bus.publish(
            ToolCallFinishedEvent(
                run_id=run_id,
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                elapsed_ms=elapsed(),
                output=result.content,
                ts=_now(),
            )
        )
        return result
