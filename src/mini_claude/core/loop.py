from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from mini_claude.core.bus.events import StepFinishedEvent, StepStartedEvent
from mini_claude.core.compact.playwright_snapshots import compact_playwright_snapshots
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, LLMProvider
from mini_claude.core.llm.messages import filter_tool_references, without_tool_images
from mini_claude.core.llm.types import ToolCallBlock
from mini_claude.core.tools.base import ToolResult
from mini_claude.core.tools.builtin.bash import simple_read
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from mini_claude.core.compact.compactor import Compactor
    from mini_claude.core.permissions.manager import PermissionManager
    from mini_claude.core.subagent.registry import BackgroundTaskRegistry


log = logging.getLogger(__name__)

_INCOMPLETE = "[未完成]"
_READS = {
    "read_file", "list_dir", "read_window", "playwright__browser_snapshot",
    "playwright__browser_take_screenshot",
}
_POLLING = {"agent_result", "task_get", "task_list", "playwright__browser_wait_for"}
_PAGE_STATUS = re.compile(
    r'^[ \t]*- (?:Page Title: |heading ")'
    r'(?:(?P<verification>verify you are human|人机验证|安全验证)'
    r'|(?P<empty>no results(?: found)?|未找到相关结果|暂无搜索结果))[.!。]?(?="|$)',
    re.I | re.M,
)


class _Observation(NamedTuple):
    tool: str
    params: dict[str, object]
    failed: bool
    fingerprint: int
    page_status: str | None


# 记录失败、只读操作和明确的页面状态，截图只保留进程内指纹。
def _observe(call: ToolCallBlock, result: ToolResult) -> _Observation | None:
    if call.name in _POLLING:
        return None
    text = result.content
    page_status = None
    if not result.is_error:
        if call.name == "bash":
            command = str(call.input.get("command", ""))
            cwd = str(call.input.get("cwd", "."))
            if text.strip() in ("", "[no output]") or simple_read(command, cwd) is None:
                return None
        elif call.name in ("playwright__browser_navigate", "playwright__browser_snapshot"):
            if match := _PAGE_STATUS.search(text):
                page_status = match.lastgroup
            elif call.name not in _READS:
                return None
        elif call.name not in _READS:
            return None
    if call.name == "playwright__browser_snapshot":
        text = re.sub(r"(?m)^### Snapshot r\d+$", "### Snapshot", text)
    parts = tuple(
        block.get("source", {}).get("data") if block["type"] == "image" else block.get("text")
        for block in result.content_blocks or ()
    )
    fingerprint = hash((result.error_type, text, parts))
    return _Observation(call.name, call.input, result.is_error, fingerprint, page_status)


# 提醒整轮重复操作和明确的页面阻塞，参数、页面内容和错误正文不进入系统提示。
def _execution_feedback(recent: list[list[_Observation]]) -> str:
    if recent and all(item.page_status == "verification" for item in recent[-1]):
        return (
            "\n\n## Execution feedback\nThe page appears to require human verification. "
            "Stop retrying this page. Use another source or report the blocker."
        )
    if len(recent) < 2:
        return ""
    failed = any(item.failed for item in recent[-1])
    if failed and recent[-1] == recent[-2]:
        reason = "The same operation failed twice with the same error."
    elif failed and len(recent) == 4 and recent[:2] == recent[2:] and any(
        item.failed for item in recent[-2]
    ):
        reason = "The same two failing steps have repeated."
    elif len(recent) >= 3 and all(
        item.page_status == "empty" for batch in recent[-3:] for item in batch
    ):
        reason = "Three consecutive searches appear to have returned no results."
    elif len(recent) >= 3 and recent[-1] == recent[-2] == recent[-3]:
        reason = "Three consecutive reads returned the same information."
    else:
        return ""
    return (
        f"\n\n## Execution feedback\n{reason} Use the evidence you have, change approach, "
        "or report the blocker. Do not repeat the same steps unchanged."
    )


# 生成当前步骤的预算提醒，最后一轮只允许基于已有证据回答。
def _step_budget(context: ExecutionContext) -> str:
    remaining = context.max_steps - context.step + 1
    budget = f"Step {context.step}/{context.max_steps}. {remaining} remaining including this step."
    if remaining == 1:
        budget += " Final answer only. Use the evidence already collected."
    elif remaining == 2:
        budget += " Last chance to use tools. Only request essential evidence or actions."
    elif remaining <= 5:
        budget += " Avoid exploration. Focus on the core goal."
    return "\n\n## Step budget\n" + budget


# 在请求副本中按原位置重放本次运行的提醒，保留前缀且不写入会话历史。
def _with_step_reminders(
    messages: list[dict[str, Any]], reminders: dict[int, str],
) -> list[dict[str, Any]]:
    request = []
    for index, message in enumerate(messages):
        request.append(message)
        if index not in reminders:
            continue
        note = {"type": "text", "text": reminders[index]}
        if message["role"] == "assistant":
            # 自动压缩后历史以助手确认结尾，提醒必须单独作为用户消息。
            request.append({"role": "user", "content": [note]})
        else:
            content = message["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            request[-1] = {**message, "content": [*content, note]}
    return request


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentLoop:
    # 初始化模型、工具、事件总线和当前父任务的后台任务管理。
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
        background_tasks: BackgroundTaskRegistry | None = None,
        pause_progress: Callable[[], None] | None = None,
        is_subagent: bool = False,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus
        self._permission_manager = permission_manager
        self._compactor = compactor
        self._compact_threshold = compact_threshold
        self._session_id = session_id
        self._background_tasks = background_tasks
        self._pause_progress = pause_progress
        self._is_subagent = is_subagent

    # 无论运行成功、出错或取消，都要在上报终态前等待后台任务退出。
    async def run(self, context: ExecutionContext) -> None:
        try:
            await self._run_steps(context)
        finally:
            if self._background_tasks:
                await self._background_tasks.close()

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def _run_steps(self, context: ExecutionContext) -> None:
        recent: list[list[_Observation]] = []
        scripts_after_browser: int | None = None
        reminders: dict[int, str] = {}
        schemas = self._registry.tool_schemas()
        deferred_names = set(self._registry.deferred_catalog())
        if context.prefill_messages:
            context.messages = [
                filter_tool_references(message, deferred_names) for message in context.messages
            ]
        background = self._background_tasks if self._registry.get("agent_result") else None
        system = context.system_prompt(DEFAULT_SYSTEM_PROMPT) + (
            "\n\nUse the step budget and any execution feedback in the final text block "
            "of the latest user message. Ignore earlier step reminders. "
            "Reserve one step for the final answer. "
            f"If you give a final answer before achieving the goal, start it with {_INCOMPLETE} "
            "and explain what is done, what remains, and any blocker."
        )
        if background and self._registry.get("spawn_agent"):
            system += "\n\n## Subagent coordination\n"
            if not self._is_subagent:
                system += (
                    "Before editing, delegate complex coding goals with independent file groups "
                    "in a Git project to one foreground spawn_agent(subagent_type='coordinator'). "
                    "Provide the complete goal and constraints. It splits work between isolated "
                    "parallel workers and reports what was applied. Do not edit those files "
                    "yourself. Verify the result when possible. Handle simple tasks directly. "
                )
            system += (
                "For other independent work, use run_in_background=true and continue. "
                "Use the foreground for immediate dependencies. Do not poll or invent busywork. "
                "Call agent_result only after the harness sends a completion reminder for that "
                "run_id. If only waiting remains, end this turn without a final answer or "
                f"{_INCOMPLETE} marker. The harness will resume you when a result is ready."
            )
        if self._permission_manager and self._permission_manager.auto_review:
            system += (
                "\n\nWhen tools are available, proceed directly with routine tools. "
                "Ask if user intent is unclear. "
                "Prefer write_file for new files and Playwright for public web research. "
                "Auto-reviewed shell commands are read-only and offline. Use system tools "
                "and workspace paths. Do not retry denied actions through another tool."
            )
        while not context.is_done():
            context.step += 1
            final_step = context.step >= context.max_steps
            can_retrieve_later = background is not None and context.step + 1 < context.max_steps
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            feedback = "" if final_step else _execution_feedback(recent)
            if not final_step and not feedback and (scripts_after_browser or 0) >= 2:
                scripts_after_browser = None
                feedback = (
                    "\n\n## Execution feedback\nRepeated shell scripts need separate approval. "
                    "For browser research, use playwright__browser_* and reuse page snapshots. "
                    "Use read_file and write_file for local material when available."
                )
            if not final_step and background:
                # 空回复不会追加历史消息，覆盖上一步提醒前先恢复未取回的结果。
                if len(context.messages) - 1 in reminders:
                    background.reset_reminders()
                for rid, status in background.take_completions().items():
                    feedback += (
                        f"\n\nBackground subagent finished ({status}). "
                        f"Retrieve its result with agent_result(run_id='{rid}')."
                    )
            reminders[len(context.messages) - 1] = _step_budget(context) + feedback
            request = _with_step_reminders(
                compact_playwright_snapshots(context.messages), reminders,
            )
            # 413 重试会就地替换最后一条消息的截图，调用前记录原始状态。
            last_has_images = without_tool_images(request[-1]) != request[-1]
            # 最后一步禁止调用，但历史中的工具引用仍需顶层声明。
            limits: dict[str, Any] = {}
            if final_step and deferred_names:
                limits["disable_tools"] = True
            try:
                response = await self._provider.chat(
                    messages=request,
                    tool_schemas=[] if final_step and not deferred_names else schemas,
                    bus=self._bus,
                    run_id=context.run_id,
                    step=context.step,
                    system=system,
                    **limits,
                )
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            except Exception as exc:
                has_images = last_has_images or any(
                    without_tool_images(msg) != msg for msg in request[:-1]
                )
                log.error(
                    "LLM call failed run_id=%s step=%d error=%s status=%s request_id=%s",
                    context.run_id, context.step, type(exc).__name__,
                    getattr(exc, "status_code", None), getattr(exc, "request_id", None),
                    exc_info=not has_images,
                )
                context.mark_failed("llm_error")
                break
            finally:
                # 只回写最新工具结果的截图摘要或 413 错误，去掉请求末尾的临时提醒。
                if last_has_images:
                    last = without_tool_images(request[-1])
                    context.messages[-1] = {**last, "content": last["content"][:-1]}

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
            observations: list[_Observation] = []
            deferred: set[str] = set()
            if final_step and response.tool_calls:
                # 即使模型忽略限制，也不执行操作，并为会话历史补齐工具结果。
                for tc in response.tool_calls:
                    context.add_tool_result(
                        tc.id, "Step limit reached. Tool skipped.", is_error=True
                    )
            elif response.stop_reason == "tool_use":
                for tc in response.tool_calls:
                    if (
                        tc.name == "agent_result"
                        and background
                        and background.awaiting_reminder(str(tc.input.get("run_id")))
                    ):
                        deferred.add(tc.id)
                        context.add_tool_result(
                            tc.id, "Skipped. Wait for the completion reminder before retrieval.",
                            is_error=True,
                        )
                        continue
                    if (
                        tc.name == "spawn_agent"
                        and tc.input.get("run_in_background")
                        and not can_retrieve_later
                    ):
                        context.add_tool_result(
                            tc.id, "Cannot start a background task without a later tool step "
                            "with agent_result available. Use the foreground for dependencies.",
                            is_error=True,
                        )
                        continue
                    result = await invoke_tool(
                        self._registry, tc, self._bus, context.run_id,
                        permission_manager=self._permission_manager,
                        session_id=self._session_id,
                    )
                    # 只提示浏览后连续改用脚本的情况，保留显式要求的脚本工作流。
                    if tc.name.startswith("playwright__browser_"):
                        scripts_after_browser = 0
                    elif scripts_after_browser is not None:
                        if tc.name == "bash" and simple_read(
                            str(tc.input.get("command", "")), str(tc.input.get("cwd", "."))
                        ) is None:
                            scripts_after_browser += 1
                        else:
                            scripts_after_browser = None
                    if any(block["type"] == "image" for block in result.content_blocks or ()):
                        received_images = True
                    observation = _observe(tc, result)
                    if observation is not None:
                        observations.append(observation)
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

            if observations and len(observations) == len(response.tool_calls):
                recent = [*recent[-3:], observations]
            else:
                recent = []

            answered = response.stop_reason == "end_turn" and not response.tool_calls
            # 空闲时等首个结果，最后一次工具请求前等齐，给取结果和答复各留一步。
            if background and can_retrieve_later:
                pending = background.unannounced()
                last_chance = context.step + 2 == context.max_steps
                # 夹带任务状态查询仍属轮询，其他独立工具或已就绪的结果应继续交给模型。
                polling = bool(deferred) and all(
                    tc.id in deferred or tc.name in ("task_list", "task_get")
                    for tc in response.tool_calls
                )
                if pending and (answered or polling or last_chance):
                    if self._pause_progress:
                        self._pause_progress()
                    when = asyncio.ALL_COMPLETED if last_chance else asyncio.FIRST_COMPLETED
                    await asyncio.wait(pending.values(), return_when=when)
                    answered = False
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
                if await self._compactor.compact(context, self._provider) is not None:
                    reminders.clear()
                    if background:
                        background.reset_reminders()

            await self._bus.publish(
                StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )
