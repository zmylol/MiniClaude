from __future__ import annotations

import asyncio

from mini_claude.core.context import ExecutionContext


# 每个父模型只管理自己直接派生的后台任务。
class BackgroundTaskRegistry:
    # 结果可重复读取，每段上下文只投递一次完成提醒。
    def __init__(self) -> None:
        self._tasks: dict[str, tuple[asyncio.Task[None], ExecutionContext]] = {}
        self._unannounced: set[str] = set()
        self._retrieved: set[str] = set()

    # 注册一个后台任务及其执行上下文
    def register(
        self,
        run_id: str,
        task: asyncio.Task[None],
        context: ExecutionContext,
    ) -> None:
        self._tasks[run_id] = (task, context)
        self._unannounced.add(run_id)

    # 已经主动取回的结果无需再次提醒。
    def acknowledge(self, run_id: str) -> None:
        self._unannounced.discard(run_id)
        self._retrieved.add(run_id)

    # 临时提醒被丢弃时恢复仍需领取的任务。
    def reset_reminders(self) -> None:
        self._unannounced = self._tasks.keys() - self._retrieved

    # 任务即使在推理期间完成，也应等下一次请求发出提醒再取。
    def awaiting_reminder(self, run_id: str) -> bool:
        return run_id in self._unannounced

    # 包含模型推理期间刚结束的任务，避免错过唤醒。
    def unannounced(self) -> dict[str, asyncio.Task[None]]:
        return {rid: self._tasks[rid][0] for rid in self._unannounced}

    # 只传递运行时生成的编号和终态，子任务正文留给 agent_result。
    def take_completions(self) -> dict[str, str]:
        completed = {}
        for run_id, (task, context) in self._tasks.items():
            if run_id not in self._unannounced or not task.done():
                continue
            if task.cancelled():
                status = "cancelled"
            elif task.exception() is not None:
                status = "failed"
            else:
                status = context.status
            completed[run_id] = status
            self._unannounced.remove(run_id)
        return completed

    # 父循环结束前回收所有直属任务，嵌套任务由各自的父循环回收。
    async def close(self) -> None:
        tasks = [task for task, _ in self._tasks.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # 查询后台任务及其上下文；不存在时返回 None
    def get(self, run_id: str) -> tuple[asyncio.Task[None], ExecutionContext] | None:
        return self._tasks.get(run_id)

    # 返回所有已注册的 (task, context) 对，用于 daemon 退出时批量清理
    def all(self) -> list[tuple[asyncio.Task[None], ExecutionContext]]:
        return list(self._tasks.values())
