from __future__ import annotations

from pathlib import Path

import pytest

import mini_claude.core.tools.invocation as inv_mod
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import ToolCallBlock
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.builtin.bash import BashTool
from mini_claude.core.tools.errors import RateLimitedError
from mini_claude.core.tools.invocation import invoke_tool
from mini_claude.core.tools.registry import ToolRegistry

# --- stub tools --------------------------------------------------------------

class _FailNTimes(BaseTool):
    """Fails with runtime_error for the first n calls, then succeeds."""
    name = "fail_n"
    description = "Fails n times then succeeds"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    def __init__(self, n: int, *, error_type: str = "runtime_error") -> None:
        self._remaining = n
        self._error_type = error_type

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        if self._remaining > 0:
            self._remaining -= 1
            return ToolResult(content="transient error", is_error=True, error_type=self._error_type)
        return ToolResult(content="ok")


class _RaiseNTimes(BaseTool):
    name = "rate_n"
    description = "Rate-limits n times then succeeds"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    # 指定前几次失败及工具抛出的异常。
    def __init__(self, n: int, error: Exception) -> None:
        self._remaining = n
        self._error = error

    # 模拟失败后的下一次调用成功。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        if self._remaining > 0:
            self._remaining -= 1
            raise self._error
        return ToolResult(content="ok")


class _AlwaysFails(BaseTool):
    name = "always_fail"
    description = "Always fails"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    def __init__(self, error_type: str = "runtime_error") -> None:
        self._error_type = error_type

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content="permanent error", is_error=True, error_type=self._error_type)


# --- helper ------------------------------------------------------------------

def _call(name: str) -> ToolCallBlock:
    return ToolCallBlock(id="t1", name=name, input={})


async def _run(tool: BaseTool, *, monkeypatch: pytest.MonkeyPatch) -> tuple[ToolResult, list]:
    monkeypatch.setattr(inv_mod, "_RETRY_BASE_S", 0.0)
    registry = ToolRegistry()
    registry.register(tool)
    bus = EventBus()
    events: list = []

    async def _collect(e: object) -> None:
        events.append(e)

    bus.subscribe(_collect)
    result = await invoke_tool(registry, _call(tool.name), bus, run_id="r")
    return result, events


# --- tests -------------------------------------------------------------------


# 功能：工具错误字符串和未知异常均不能作为安全重试的依据。
# 设计：模拟第二次调用会成功的工具，首个错误必须原样返回给主循环。
@pytest.mark.parametrize("tool", [
    _FailNTimes(1), _FailNTimes(1, error_type="rate_limited"), _RaiseNTimes(1, RuntimeError("boom")),
])
async def test_uncertain_operation_is_not_retried(tool: BaseTool, monkeypatch: pytest.MonkeyPatch) -> None:
    result, events = await _run(tool, monkeypatch=monkeypatch)
    assert result.is_error
    failed_events = [e for e in events if e.type == "tool.call_failed"]  # type: ignore[attr-defined]
    assert len(failed_events) == 1
    assert failed_events[0].attempt == 1  # type: ignore[attr-defined]


# 功能：验证 rate_limited 异常触发重试，重试成功后返回正常结果
# 设计：抛 RateLimitedError 一次，第二次成功，检查 error_class 字段。
async def test_rate_limited_retries_and_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    result, events = await _run(_RaiseNTimes(1, RateLimitedError("429")), monkeypatch=monkeypatch)
    assert not result.is_error
    failed_events = [e for e in events if e.type == "tool.call_failed"]  # type: ignore[attr-defined]
    assert len(failed_events) == 1
    assert failed_events[0].error_class == "rate_limited"  # type: ignore[attr-defined]


# 功能：Bash 非零退出后不得重放可能已经生效的写入。
# 设计：在临时目录中追加一行后退出，同时检查副作用次数和错误事件。
async def test_failed_bash_runs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(inv_mod, "_RETRY_BASE_S", 0.0)
    registry = ToolRegistry()
    registry.register(BashTool())
    bus = EventBus()
    events = []

    # 记录工具的全部事件。
    async def collect(e: object) -> None:
        events.append(e)

    bus.subscribe(collect)
    call = ToolCallBlock(id="t1", name="bash", input={"command": "echo ran >> counter; exit 2"})
    result = await invoke_tool(registry, call, bus, run_id="r")
    assert (tmp_path / "counter").read_text() == "ran\n"
    assert result.is_error
    assert result.error_type == "command_failed"
    assert [e.attempt for e in events if e.type == "tool.call_failed"] == [1]


# 功能：验证 rate_limited 耗尽重试后最终返回失败，error_class 为 rate_limited
# 设计：始终抛出限流异常，断言 3 个 failed 事件且 error_class 统一。
async def test_rate_limited_exhausts_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    result, events = await _run(_RaiseNTimes(10, RateLimitedError("429")), monkeypatch=monkeypatch)
    assert result.is_error
    assert result.error_type == "rate_limited"
    failed_events = [e for e in events if e.type == "tool.call_failed"]  # type: ignore[attr-defined]
    assert [e.attempt for e in failed_events] == [1, 2, 3]
    assert all(e.error_class == "rate_limited" for e in failed_events)  # type: ignore[attr-defined]


# 功能：验证 schema_error 不触发重试，直接失败
# 设计：_AlwaysFails("schema_error") 首次即 schema 错误，断言只发一次 failed 事件且 attempt=1
async def test_schema_error_no_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    result, events = await _run(_AlwaysFails("schema_error"), monkeypatch=monkeypatch)
    assert result.is_error
    assert result.error_type == "schema_error"
    failed_events = [e for e in events if e.type == "tool.call_failed"]  # type: ignore[attr-defined]
    assert len(failed_events) == 1
    assert failed_events[0].attempt == 1  # type: ignore[attr-defined]


# 功能：验证 timeout_error 不触发重试，直接失败
# 设计：SlowTool 配合极短超时触发 TimeoutError；断言只发一次 failed 事件，不重试（重试会再次超时）
async def test_timeout_no_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    class _SlowTool(BaseTool):
        name = "slow"
        description = "sleeps"
        input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

        async def invoke(self, params: dict[str, object]) -> ToolResult:
            await asyncio.sleep(60)
            return ToolResult(content="done")

    monkeypatch.setattr(inv_mod, "_RETRY_BASE_S", 0.0)
    registry = ToolRegistry()
    registry.register(_SlowTool())
    bus = EventBus()
    events: list = []

    async def _collect(e: object) -> None:
        events.append(e)

    bus.subscribe(_collect)
    result = await invoke_tool(registry, _call("slow"), bus, run_id="r", timeout=0.05)

    assert result.is_error
    assert result.error_type == "timeout"
    failed_events = [e for e in events if e.type == "tool.call_failed"]  # type: ignore[attr-defined]
    assert len(failed_events) == 1


# 功能：显式标记可安全重试的临时错误支持恢复。
# 设计：模拟两次读取失败后成功，检查失败事件与最终结果。
async def test_safe_transient_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from mini_claude.core.tools.errors import RetryableToolError

    result, events = await _run(_RaiseNTimes(2, RetryableToolError("busy")), monkeypatch=monkeypatch)
    assert not result.is_error
    assert [e.attempt for e in events if e.type == "tool.call_failed"] == [1, 2]
