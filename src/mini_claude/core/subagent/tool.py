from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from mini_claude.core.agents.loader import AgentProfile, AgentProfileLoader
from mini_claude.core.bus.events import (
    SubagentFinishedEvent,
    SubagentStartedEvent,
    ToolCallFailedEvent,
)
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus, EventHandler
from mini_claude.core.events.writer import EventWriter
from mini_claude.core.loop import AgentLoop
from mini_claude.core.runs import new_run_id
from mini_claude.core.subagent.registry import BackgroundTaskRegistry
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.builtin.bash import BashTool
from mini_claude.core.tools.builtin.list_dir import ListDirTool
from mini_claude.core.tools.builtin.read_file import ReadFileTool
from mini_claude.core.tools.builtin.task_create import TaskCreateTool
from mini_claude.core.tools.builtin.task_get import TaskGetTool
from mini_claude.core.tools.builtin.task_list import TaskListTool
from mini_claude.core.tools.builtin.task_update import TaskUpdateTool
from mini_claude.core.tools.builtin.write_file import WriteFileTool
from mini_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from mini_claude.core.llm.base import LLMProvider
    from mini_claude.core.permissions.manager import PermissionManager

_profile_loader = AgentProfileLoader()


def _now() -> str:
    return datetime.now(UTC).isoformat()


# 前后台使用相同的终态，受阻或失败时保留说明并避免自动重跑子任务。
def _subagent_result(context: ExecutionContext) -> ToolResult:
    if context.status == "success":
        return ToolResult(content=context.result or "Subagent completed with no text output.")
    return ToolResult(
        content=context.result or f"Subagent {context.status} (reason={context.reason})",
        is_error=True,
        error_type="tool_error",
    )


class SpawnAgentParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str
    prompt: str
    run_in_background: bool = False
    subagent_type: str = ""


# 在隔离的冷启动上下文中派生子 agent，支持前台阻塞和后台并行两种模式
class SpawnAgentTool(BaseTool):
    name = "spawn_agent"
    description = (
        "Spawn an isolated sub-agent to handle a self-contained sub-task. "
        "The sub-agent starts with a clean context containing only the provided prompt — "
        "it does not inherit the current conversation history. "
        "Run in the foreground if your next action depends on the result. "
        "For independent work use run_in_background=true and continue your own work. "
        "You will be notified when the result is ready. Do not poll."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "3-5 word task description shown in progress display",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Complete task description including all context the sub-agent needs. "
                    "The sub-agent cannot see the parent conversation, so be explicit."
                ),
            },
            "run_in_background": {
                "type": "boolean",
                "description": "Return immediately and receive a reminder on completion.",
            },
            "subagent_type": {
                "type": "string",
                "description": (
                    "Agent role (planner/executor/reviewer). Only the root agent may choose "
                    "coordinator for parallel coding across independent files in a Git repository."
                ),
            },
        },
        "required": ["description", "prompt"],
    }
    params_model = SpawnAgentParams

    # 构造 SpawnAgentTool；depth=0 表示根 agent，最大允许嵌套深度为 2
    def __init__(
        self,
        provider: LLMProvider,
        parent_bus: EventBus,
        parent_run_id: str,
        permission_manager: PermissionManager | None,
        max_steps: int,
        task_registry: BackgroundTaskRegistry,
        runs_dir: Path,
        session_id: str,
        depth: int = 0,
        foreground_observer: EventHandler | None = None,
    ) -> None:
        self._provider = provider
        self._parent_bus = parent_bus
        self._foreground_observer = foreground_observer
        self._parent_run_id = parent_run_id
        self._permission_manager = permission_manager
        self._max_steps = max_steps
        self._task_registry = task_registry
        self._runs_dir = runs_dir
        self._session_id = session_id
        self._depth = depth

    # 派生子 agent，前台时阻塞直到完成并返回结果，后台时立即返回 run_id
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return await self.spawn(SpawnAgentParams.model_validate(params))

    # 批量工作复用子任务的会话、审批和事件生命周期，工作树只能由运行时注入。
    async def spawn(
        self, p: SpawnAgentParams, *, worker_root: Path | None = None,
        writable: set[str] | None = None,
    ) -> ToolResult:
        if self._depth >= 2:
            return ToolResult(
                content="Subagent nesting limit (2) reached; cannot spawn further subagents.",
                is_error=True,
                error_type="runtime_error",
            )

        profile: AgentProfile | None = None
        if p.subagent_type:
            profile = _profile_loader.load(p.subagent_type)
        if p.subagent_type == "coordinator" and (self._depth or profile is None):
            return ToolResult(
                "Coordinator requires a valid profile and a top-level parent.",
                is_error=True, error_type="tool_error",
            )

        child_run_id = new_run_id()
        child_context = ExecutionContext(
            run_id=child_run_id,
            goal=p.prompt,
            max_steps=self._max_steps,
            system_prompt_override=profile.system_prompt if profile else None,
        )

        child_bus = EventBus()
        observer = None if p.run_in_background else self._foreground_observer
        write_failure: str | None = None

        # 只通知直接子任务的事件，避免嵌套的后台任务通过父总线影响主任务。
        async def _observe(event: BaseModel) -> None:
            nonlocal write_failure
            if (
                worker_root is not None and isinstance(event, ToolCallFailedEvent)
                and event.tool_name == "write_file"
            ):
                write_failure = event.error_message
            if observer is not None and getattr(event, "run_id", None) == child_run_id:
                await observer(event)

        child_bus.subscribe(_observe)
        child_bus.subscribe(self._parent_bus.publish)

        child_tasks = BackgroundTaskRegistry()
        child_registry = self._build_child_registry(
            child_bus, child_run_id, profile, observer, child_tasks, worker_root, writable,
        )
        child_loop = AgentLoop(
            self._provider,
            child_registry,
            child_bus,
            permission_manager=self._permission_manager,
            session_id=self._session_id,
            background_tasks=child_tasks,
            is_subagent=True,
        )

        # 前后台在真正启动后成对发布事件，异常或取消也要结束运行状态。
        async def _run_child() -> None:
            async with EventWriter(self._runs_dir / child_run_id / "events.jsonl") as writer:
                writer.subscribe(child_bus)
                status = "failed"
                try:
                    await child_bus.publish(SubagentStartedEvent(
                        run_id=child_run_id, parent_run_id=self._parent_run_id,
                        description=p.description, ts=_now(),
                    ))
                    await child_loop.run(child_context)
                    if write_failure:
                        child_context.mark_blocked()
                        child_context.result = f"Worker write failed: {write_failure}"
                    status = child_context.status
                finally:
                    await child_bus.publish(SubagentFinishedEvent(
                        run_id=child_run_id, parent_run_id=self._parent_run_id,
                        status=status, ts=_now(),
                    ))

        if p.run_in_background:
            task = asyncio.create_task(_run_child())
            self._task_registry.register(child_run_id, task, child_context)
            return ToolResult(
                content=(
                    f"Subagent started in background. run_id={child_run_id}. "
                    "Continue independent work. Do not poll. When no other work remains, "
                    "end your turn. The harness will resume you when a result is ready."
                )
            )

        await _run_child()
        return _subagent_result(child_context)

    # 构造子 registry；基于角色配置过滤工具，深度允许时注册嵌套 SpawnAgentTool
    def _build_child_registry(
        self,
        child_bus: EventBus,
        child_run_id: str,
        profile: AgentProfile | None,
        foreground_observer: EventHandler | None,
        child_tasks: BackgroundTaskRegistry,
        worker_root: Path | None = None,
        writable: set[str] | None = None,
    ) -> ToolRegistry:
        from mini_claude.core.task.manager import TaskManager

        allowed: set[str] | None = (
            set(profile.allowed_tools) if profile and profile.allowed_tools else None
        )
        coordinator = profile is not None and profile.name == "coordinator"
        if coordinator:
            # 即使项目覆盖角色配置，协调者也不能获得编码或任意派生工具。
            limit = {"read_file", "list_dir", "run_workers"}
            allowed = limit if allowed is None else allowed & limit

        def _allowed(name: str) -> bool:
            return allowed is None or name in allowed

        registry = ToolRegistry()
        for file_tool in [
            ReadFileTool(root=worker_root),
            WriteFileTool(root=worker_root, writable=writable),
            ListDirTool(root=worker_root),
        ]:
            if _allowed(file_tool.name):
                registry.register(file_tool)
        # 文件归属无法约束任意 Shell 命令，worker 不提供命令执行或继续派生的入口。
        if worker_root is not None:
            return registry

        child_task_manager = TaskManager(self._runs_dir / child_run_id / ".tasks")
        for t in [
            BashTool(),
            TaskCreateTool(child_task_manager),
            TaskUpdateTool(child_task_manager),
            TaskListTool(child_task_manager),
            TaskGetTool(child_task_manager),
        ]:
            if _allowed(t.name):
                registry.register(t)

        if self._depth < 1:
            nested = SpawnAgentTool(
                provider=self._provider,
                parent_bus=child_bus,
                foreground_observer=foreground_observer,
                parent_run_id=child_run_id,
                permission_manager=self._permission_manager,
                max_steps=self._max_steps,
                task_registry=child_tasks,
                runs_dir=self._runs_dir,
                session_id=self._session_id,
                depth=self._depth + 1,
            )
            if _allowed("spawn_agent"):
                registry.register(nested)
            if _allowed("agent_result"):
                registry.register(AgentResultTool(child_tasks))
            if coordinator and _allowed("run_workers"):
                from mini_claude.core.subagent.workers import RunWorkersTool

                registry.register(RunWorkersTool(nested))

        return registry


class AgentResultParams(BaseModel):
    run_id: str


# 查询后台 subagent 的执行状态和最终结果
class AgentResultTool(BaseTool):
    name = "agent_result"
    description = (
        "Retrieve a background sub-agent's result after its completion reminder. Do not poll."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run_id": {
                "type": "string",
                "description": "The run_id returned by spawn_agent(run_in_background=true)",
            },
        },
        "required": ["run_id"],
    }
    params_model = AgentResultParams

    # 初始化，持有共享的后台任务注册表
    def __init__(self, task_registry: BackgroundTaskRegistry) -> None:
        self._task_registry = task_registry

    # 查询指定 run_id 的后台任务状态，返回结果或错误
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = AgentResultParams.model_validate(params)
        entry = self._task_registry.get(p.run_id)
        if entry is None:
            return ToolResult(
                content=f"Unknown run_id: {p.run_id}. Only background subagents can be queried.",
                is_error=True,
                error_type="runtime_error",
            )
        task, context = entry
        if not task.done():
            return ToolResult(content="still running")
        self._task_registry.acknowledge(p.run_id)
        if task.cancelled():
            return ToolResult(
                content="Subagent was cancelled.", is_error=True, error_type="runtime_error"
            )
        exc = task.exception()
        if exc is not None:
            return ToolResult(
                content=f"Subagent raised an exception: {exc}",
                is_error=True,
                error_type="runtime_error",
            )
        return _subagent_result(context)
