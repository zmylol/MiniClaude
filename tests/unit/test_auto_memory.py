from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.memory.auto import extract_memory, load_memory, memory_dir
from mini_claude.core.runner import RunOutcome
from mini_claude.core.session.manager import SessionManager
from mini_claude.core.session.store import SessionStore


@pytest.fixture(autouse=True)
# 将工作区和用户目录限制在临时目录，避免读写已有记忆。
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)


# 功能：验证四类知识分文件存储、按主题更新去重，且同名工作区不会串用记忆。
# 设计：两个组件的端口值可相同，只有相同主题才应覆盖，防止按值去重误删知识。
async def test_memory_files_and_workspace_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = tmp_path / "a" / "app"
    other = tmp_path / "b" / "app"
    first.mkdir(parents=True)
    other.mkdir(parents=True)
    monkeypatch.chdir(first)
    initial = {
        "preferences": {"语言": "用中文回答"},
        "corrections": {"安装": "安装依赖要用 uv"},
        "project": {"前端": "8000", "后端": "8001", "框架": "Textual"},
        "references": {"文档": "RUNBOOK.md"},
    }
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse("end_turn", text=json.dumps(initial))
    await extract_memory(provider, "a", "看看项目", "好的")
    assert load_memory() == initial
    root = memory_dir()
    assert root.is_relative_to(tmp_path / ".mini" / "memory")
    assert {p.name for p in root.iterdir()} == {f"{name}.json" for name in initial}
    for name, entries in initial.items():
        assert json.loads((root / f"{name}.json").read_text()) == entries

    provider.chat.return_value = LlmResponse(
        "end_turn", text='{"project":{"前端":"8001","后端":"8002","开发端口":"8002","框架":"Textual"}}',
    )
    await extract_memory(provider, "b", "更新端口", "好的")
    assert load_memory() == {
        **initial, "project": {"前端": "8001", "后端": "8002", "开发端口": "8002", "框架": "Textual"},
    }
    monkeypatch.chdir(other)
    assert load_memory() == {}
    assert not memory_dir().exists()


@pytest.mark.parametrize("reply", [
    RuntimeError("secret response"),
    LlmResponse("max_tokens", text='{"project":{"test":"partial"}}'),
    LlmResponse("end_turn", tool_calls=[ToolCallBlock("t", "bash", {})], text='{"project":{"a":"b"}}'),
    LlmResponse("end_turn", text="invalid"),
    LlmResponse("end_turn", text='{"../../other":{"a":"b"},"project":{"test":"bad"}}'),
    LlmResponse("end_turn", text='{"project":{"a":42}}'),
    LlmResponse("end_turn", text='{"preferences":{" ":"中文"}}'),
    LlmResponse("end_turn", text="{}"),
])
# 功能：无新增知识、模型异常和不合法的回顾都不产生文件或泄露原文。
# 设计：模拟截断、工具请求、路径穿越和错误类型，确保整份无效变更被丢弃。
async def test_unusable_review_is_ignored(reply: object, caplog: pytest.LogCaptureFixture) -> None:
    provider = AsyncMock()
    provider.chat.side_effect = [reply]
    await extract_memory(provider, "a", "private request", "private answer")
    assert not memory_dir().exists()
    assert "secret response" not in caplog.text and "private" not in caplog.text


# 功能：验证损坏的类别不会被覆盖，其他类别仍可更新，提示只读取有限的近期条目。
# 设计：在磁盘预置损坏文件和较长的历史，确认未注入的旧条目仍在磁盘上。
async def test_broken_file_and_prompt_budget() -> None:
    root = memory_dir()
    root.mkdir(parents=True)
    broken = root / "preferences.json"
    broken.write_bytes(b"\xff")
    project = root / "project.json"
    old = {str(i): f"fact {i}" for i in range(100)}
    project.write_text(json.dumps(old))
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse(
        "end_turn", text='{"preferences":{"语言":"中文"},"project":{"最新":"新约定"}}',
    )
    await extract_memory(provider, "a", "添加约定", "好的")
    assert broken.read_bytes() == b"\xff"
    assert json.loads(project.read_text()) == {**old, "最新": "新约定"}
    recent = load_memory()["project"]
    assert recent["最新"] == "新约定" and len(recent) < len(old)


# 功能：验证较早的纠正仍能在同类请求出现时被找回。
# 设计：把相关纠正放在最近条目范围外，同时检查中英文匹配和普通请求的上下文上限。
def test_recall_old_corrections() -> None:
    root = memory_dir()
    root.mkdir(parents=True)
    feedback = {"包管理": "安装依赖用 uv", "数据库": "先备份再运行 migrations"}
    feedback.update({f"主题{i}": f"约定{i}" for i in range(30)})
    (root / "corrections.json").write_text(json.dumps(feedback))
    assert "包管理" not in load_memory()["corrections"]
    recalled = load_memory("安装项目依赖，检查 MIGRATIONS")["corrections"]
    assert len(recalled) == 20
    assert recalled["包管理"] == "安装依赖用 uv"
    assert recalled["数据库"] == "先备份再运行 migrations"


# 功能：模型意外返回凭据时丢弃相应条目，正常文档链接仍可使用。
# 设计：让同一回顾混合返回带访问令牌的链接、口令和公开文档，检查实际落盘范围。
async def test_skip_credentials() -> None:
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse("end_turn", text=json.dumps({
        "references": {"临时链接": "https://example.org/?token=private", "文档": "https://example.org"},
        "project": {"密码": "private", "凭据": "API_KEY=private"},
    }))
    await extract_memory(provider, "a", "使用文档", "好的")
    assert load_memory() == {"references": {"文档": "https://example.org"}}
    assert not (memory_dir() / "project.json").exists()


# 功能：验证回顾不阻塞当前答复或单次会话关闭，且多轮按完成顺序处理。
# 设计：暂停首轮回顾并在同一会话继续提问，随后核对辅助模型收到的原始技能命令和新增记忆。
async def test_reviews_are_async_and_ordered(tmp_path: Path) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    requests = []
    bus = EventBus()
    runner = AsyncMock()
    runner.run_and_capture.side_effect = [
        RunOutcome("success", "好的", None),
        RunOutcome("blocked", "[未完成] 请补充路径", "incomplete"),
        RunOutcome("failed", "截断的回答", "exceeded_max_steps"),
        RunOutcome("success", "单次回答", None),
    ]
    provider = AsyncMock()

    # 模拟第一轮模型延迟，后续请求只能在该轮写盘后开始。
    async def review(**kwargs: object) -> LlmResponse:
        requests.append(kwargs)
        if len(requests) == 1:
            started.set()
            await release.wait()
            return LlmResponse("end_turn", text='{"preferences":{"语言":"中文"}}')
        return LlmResponse("end_turn", text="{}")

    provider.chat.side_effect = review
    store = SessionStore(tmp_path / "sessions")
    manager = SessionManager(store, lambda: runner, bus, provider)
    session = await manager.create("chat")
    async with asyncio.timeout(3):
        run = await manager.send_message(session.id, "/review 用中文回答")
        await started.wait()
        await manager.send_message(session.id, "以下是日志" + "x" * 10000 + "以后不要用 pip")
        await manager.send_message(session.id, "运行失败")
        assert len(requests) == 1
        assert session.status == "waiting_for_input"
        release.set()
        await manager.close(session.id)
        once = await manager.create("one_shot")
        await manager.send_message(once.id, "新会话")
        assert once.status == "closed"
        await manager.finish_memory_tasks()

    assert len(requests) == 3
    assert requests[0]["run_id"] == f"{run}:memory"
    assert all(call["bus"] is not bus and call["tool_schemas"] == [] for call in requests)
    data = [json.loads(call["messages"][0]["content"]) for call in requests]
    assert data[0]["user"] == "/review 用中文回答" and data[2]["user"] == "新会话"
    long_turn = data[1]["user"]
    assert long_turn.startswith("以下是日志") and long_turn.endswith("以后不要用 pip")
    assert len(long_turn) < 8100
    assert data[1]["existing"] == {"preferences": {"语言": "中文"}}


# 功能：替换文件失败时保留原有记忆，临时文件不残留。
# 设计：让写临时文件成功、最后一步替换失败，检查磁盘上的原文件内容和目录清单。
async def test_failed_replace_preserves_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    root = memory_dir()
    root.mkdir(parents=True)
    path = root / "project.json"
    path.write_text('{"版本":"3.12"}')
    monkeypatch.setattr(Path, "replace", Mock(side_effect=PermissionError))
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse("end_turn", text='{"project":{"版本":"3.13"}}')
    await extract_memory(provider, "a", "升级", "好的")
    assert list(root.iterdir()) == [path]
    assert load_memory() == {"project": {"版本": "3.12"}}


@pytest.mark.parametrize("shutdown", [True, False])
# 功能：回顾超时或关机时取消请求，即使客户端返回迟到的答复也不保存。
# 设计：用事件确认模型已经启动，再让两个超时分支分别触发，避免用固定等待时间判断任务进度。
async def test_cancel_slow_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: bool,
) -> None:
    monkeypatch.setattr("mini_claude.core.session.manager._MEMORY_WAIT_S", 0.01 if shutdown else 1)
    monkeypatch.setattr("mini_claude.core.memory.auto._REVIEW_TIMEOUT_S", 1 if shutdown else 0.01)
    started, cancelled = asyncio.Event(), asyncio.Event()

    # 模拟客户端捕获取消后仍然返回模型答复。
    async def slow_review(**kwargs: object) -> LlmResponse:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
        return LlmResponse("end_turn", text='{"project":{"版本":"过期"}}')

    provider, runner = AsyncMock(), AsyncMock()
    provider.chat.side_effect = slow_review
    runner.run_and_capture.return_value = RunOutcome("success", "好的", None)
    manager = SessionManager(SessionStore(tmp_path / "sessions"), lambda: runner, EventBus(), provider)
    session = await manager.create("chat")
    async with asyncio.timeout(0.5):
        await manager.send_message(session.id, "记录版本")
        await started.wait()
        await manager.finish_memory_tasks()
    assert cancelled.is_set() and load_memory() == {}
