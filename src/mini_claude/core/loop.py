from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from mini_claude.core.bus.events import StepFinishedEvent, StepStartedEvent
from mini_claude.core.compact.playwright_snapshots import compact_playwright_snapshots
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, STEP_BUDGET_HEADER, LLMProvider
from mini_claude.core.llm.messages import without_tool_images
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from mini_claude.core.compact.compactor import Compactor
    from mini_claude.core.permissions.manager import PermissionManager


log = logging.getLogger(__name__)

_INCOMPLETE = "[未完成]"


# 在角色提示和记忆之后追加当前预算，最后一轮只允许基于已有证据回答。
def _system_prompt(context: ExecutionContext) -> str:
    remaining = context.max_steps - context.step + 1
    budget = f"Step {context.step}/{context.max_steps}. {remaining} remaining including this step. "
    if remaining == 1:
        budget += "Final answer only. Use the evidence already collected."
    elif remaining == 2:
        budget += "Last chance to use tools. Only request essential evidence or actions."
    elif remaining <= 5:
        budget += "Avoid exploration. Focus on the core goal and reserve one step to answer."
    else:
        budget += "Reserve one step for the final answer."
    budget += (
        f" If you stop before achieving the goal, start your final answer with {_INCOMPLETE} "
        "and explain what is done, what remains, and any blocker."
    )
    return context.system_prompt(DEFAULT_SYSTEM_PROMPT) + STEP_BUDGET_HEADER + budget


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentLoop:
    # 初始化循环所需依赖：LLM provider、工具注册表、事件总线，以及可选的权限管理器、压缩器和 session ID
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        bus: EventBus,
        *,
        permission_manager: PermissionManager | None = None,
        compactor: Compactor | None = None,
        compact_threshold: float = 0.80,
        session_id: str = "",
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus
        self._permission_manager = permission_manager
        self._compactor = compactor
        self._compact_threshold = compact_threshold
        self._session_id = session_id

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def run(self, context: ExecutionContext) -> None:
        while not context.is_done():
            context.step += 1
            final_step = context.step >= context.max_steps
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            # 413 重试会就地替换截图，调用前判断是否需要隐藏异常正文及异常链。
            request = compact_playwright_snapshots(context.messages)
            has_images = any(without_tool_images(msg) != msg for msg in request)
            try:
                response = await self._provider.chat(
                    messages=request,
                    tool_schemas=[] if final_step else self._registry.tool_schemas(),
                    bus=self._bus,
                    run_id=context.run_id,
                    step=context.step,
                    system=_system_prompt(context),
                )
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            except Exception as exc:
                log.error(
                    "LLM call failed run_id=%s step=%d error=%s status=%s request_id=%s",
                    context.run_id, context.step, type(exc).__name__,
                    getattr(exc, "status_code", None), getattr(exc, "request_id", None),
                    exc_info=not has_images,
                )
                context.mark_failed("llm_error")
                break
            finally:
                # 即使重试失败，也要同步最新的 413 错误或截图摘要，保留历史快照原文。
                context.messages[-1] = without_tool_images(request[-1])

            # [observe] append assistant content blocks to context
            # thinking blocks must come first and be preserved verbatim for extended thinking mode
            blocks: list[dict[str, object]] = list(response.thinking_blocks)
            if response.text and response.text.strip():
                blocks.append({"type": "text", "text": response.text})
            for tc in response.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                )
            if blocks:
                context.add_assistant_message(blocks)

            # [act] execute each requested tool; errors become tool results so loop continues
            received_images = False
            if final_step and response.tool_calls:
                # 即使模型忽略限制，也不执行操作，并为会话历史补齐工具结果。
                for tc in response.tool_calls:
                    context.add_tool_result(
                        tc.id, "Step limit reached. Tool skipped.", is_error=True
                    )
            elif response.stop_reason == "tool_use":
                for tc in response.tool_calls:
                    result = await invoke_tool(
                        self._registry, tc, self._bus, context.run_id,
                        permission_manager=self._permission_manager,
                        session_id=self._session_id,
                    )
                    if result.content_blocks:
                        received_images = True
                    context.add_tool_result(
                        tc.id, result.content_blocks or result.content, is_error=result.is_error
                    )
            elif response.stop_reason == "max_tokens" and response.tool_calls:
                # Output token limit hit mid-tool-call; input is incomplete.
                # Add synthetic error results so the conversation stays balanced.
                for tc in response.tool_calls:
                    context.add_tool_result(
                        tc.id,
                        "Error: output token limit reached before this tool call could be completed. "
                        "Please break the task into smaller steps and try again.",
                        is_error=True,
                    )

            answered = response.stop_reason == "end_turn" and not response.tool_calls
            if answered or final_step:
                context.result = response.text or ""
                text = context.result.strip()
                if final_step and (not answered or not text or text.startswith(_INCOMPLETE)):
                    context.mark_failed("exceeded_max_steps")
                elif not text:
                    context.mark_failed("empty_response")
                elif text.startswith(_INCOMPLETE):
                    context.mark_blocked()
                else:
                    context.mark_success()

            # 工具结果追加完毕（messages 末尾为 user）后检查压缩，仅在 run 继续时触发
            # 此时压缩结果 [user_summary, assistant_ack] 对下一次 LLM 调用是合法输入
            if (
                not context.is_done()
                and response.stop_reason == "tool_use"
                and not received_images
                and self._compactor is not None
                and self._compact_threshold > 0
                and response.usage is not None
                and response.usage.context_pct >= self._compact_threshold
            ):
                await self._compactor.compact(context, self._provider)

            await self._bus.publish(
                StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )
