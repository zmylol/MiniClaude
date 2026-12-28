from __future__ import annotations

import asyncio
import json
import threading
import unicodedata
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mini_claude.core.subagent.tool import SpawnAgentParams, SpawnAgentTool
from mini_claude.core.subagent.worktree import (
    apply_patch,
    base_commit,
    check_clean,
    make_patch,
    worktree,
)
from mini_claude.core.tools.base import BaseTool, ToolResult


class WorkerTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    files: list[str] = Field(min_length=1, description="Exclusive repository-relative file paths")


class RunWorkersParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[WorkerTask] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    # 在审批前拒绝路径别名、文件与目录重叠，以及大小写不敏感文件系统上的冲突。
    def exclusive_files(self) -> Self:
        owners: set[Path] = set()
        for task in self.tasks:
            for name in task.files:
                path = Path(name)
                key = Path(unicodedata.normalize("NFC", name).casefold())
                if (
                    not path.parts or path.is_absolute() or str(path) != name
                    or ".." in path.parts or ".git" in key.parts or "\0" in name
                ):
                    raise ValueError(f"Invalid worker path: {name!r}")
                if key in owners:
                    raise ValueError(f"Overlapping file assignments: {name!r}")
                owners.add(key)
        for key in owners:
            if any(parent in owners for parent in key.parents):
                raise ValueError(f"Overlapping file assignments: {key}")
        return self


# 取消协程不会停止 Git 线程，必须等它完成才能安全释放已注册的工作树。
async def _git_step[T](action: Callable[[], T], cancel: threading.Event | None = None) -> T:
    task = asyncio.create_task(asyncio.to_thread(action))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cancel is not None:
            cancel.set()
        await asyncio.gather(task, return_exceptions=True)
        raise


class RunWorkersTool(BaseTool):
    name = "run_workers"
    description = (
        "Run independent coding tasks in parallel, each in a private Git worktree at HEAD. "
        "Give each worker a complete prompt and an exclusive list of exact file paths. "
        "Workers can read, list and write text files only. Successful batches apply together "
        "to the current workspace without staging or committing. Returns all worker reports."
    )
    params_model = RunWorkersParams
    input_schema = RunWorkersParams.model_json_schema()

    # 复用原有子任务执行器，协调者不能直接调用该执行器。
    def __init__(self, spawner: SpawnAgentTool) -> None:
        self._spawner = spawner

    # 在独立检出目录中运行一个 worker，只提取其负责文件的差异。
    async def _run(self, root: Path, base: str, task: WorkerTask) -> tuple[ToolResult, bytes]:
        stack = ExitStack()
        try:
            tree = await _git_step(lambda: stack.enter_context(worktree(root, base)))
            params = SpawnAgentParams(
                description=task.description,
                subagent_type="executor",
                prompt=(
                    f"{task.prompt}\n\n你在独立的 Git worktree 中，只能写以下相对路径："
                    f"{json.dumps(task.files, ensure_ascii=False)}。"
                    "请先检查已有文件。汇报实际改动及未验证项，受阻时以 [未完成] 开头。"
                ),
            )
            result = await self._spawner.spawn(params, worker_root=tree, writable=set(task.files))
            if result.is_error:
                return result, b""
            patch = await _git_step(lambda: make_patch(tree, base, task.files))
            return result, patch
        finally:
            await _git_step(stack.close)

    # 整批从同一提交启动，按分工顺序汇总，任一失败都不回写。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        tasks = RunWorkersParams.model_validate(params).tasks
        files = [name for task in tasks for name in task.files]
        root = Path.cwd()
        base = await asyncio.to_thread(base_commit, root)
        await asyncio.to_thread(check_clean, root, base, files)
        results = await asyncio.gather(
            *(self._run(root, base, task) for task in tasks), return_exceptions=True,
        )
        reports = []
        patches = []
        for task, outcome in zip(tasks, results, strict=True):
            if isinstance(outcome, BaseException):
                status, text = "failed", str(outcome)
            else:
                result, patch = outcome
                status, text = "failed", result.content
                if not result.is_error:
                    patches.append(patch)
                    status = "changed" if patch else "unchanged"
            reports.append(f"{task.description} {task.files} ({status})\n{text}")

        summary = "\n\n".join(reports)
        if len(patches) != len(tasks):
            return ToolResult(f"未写回，部分任务失败。\n{summary}", True, "tool_error")
        if not any(patches):
            return ToolResult(f"本批没有文件变更。\n{summary}")
        cancel = threading.Event()
        try:
            await _git_step(
                lambda: apply_patch(root, base, files, b"".join(patches), cancel), cancel,
            )
        except (OSError, RuntimeError) as exc:
            return ToolResult(f"写回失败，{exc}\n{summary}", True, "tool_error")
        return ToolResult(f"已写回本批变更，未暂存或提交。\n{summary}")
