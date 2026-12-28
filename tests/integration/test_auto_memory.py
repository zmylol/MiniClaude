from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session.manager import SessionManager
from mini_claude.core.session.store import SessionStore


# 功能：新会话继承四类记忆和手写上下文，后续纠正替换旧做法且重启后仍生效。
# 设计：仅替换两路模型响应，立即切换会话并检查真实请求，区分记忆注入与历史回放。
async def test_memory_across_sessions_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    monkeypatch.setenv("HOME", str(tmp_path))
    for root, text in [(tmp_path, "全局约定"), (project, "项目约定")]:
        (root / ".mini").mkdir(parents=True)
        (root / ".mini/context.md").write_text(text, encoding="utf-8")
    monkeypatch.chdir(project)
    main, auxiliary = AsyncMock(), AsyncMock()
    main.chat.side_effect = [
        LlmResponse("end_turn", text="第一轮原始回答", thinking_blocks=[
            {"type": "thinking", "thinking": "内部推理", "signature": "sig"},
        ]),
        LlmResponse("end_turn", text="已经更新"),
        LlmResponse("end_turn", text="收到"),
    ]
    auxiliary.chat.side_effect = [
        LlmResponse("end_turn", text=json.dumps({
            "preferences": {"语言": "中文"}, "corrections": {"依赖管理": "使用 Poetry"},
            "project": {"版本": "3.12"}, "references": {"手册": "RUNBOOK.md"},
        })),
        LlmResponse("end_turn", text='{"corrections":{"依赖管理":"使用 uv"}}'),
        LlmResponse("end_turn", text="{}"),
    ]

    # 重建管理器和存储对象，确保重启后只依赖落盘内容。
    def start() -> SessionManager:
        store = SessionStore(tmp_path / ".mini/sessions")
        return SessionManager(
            store, lambda: AgentRunner(MiniConfig(), provider=main), EventBus(), provider=auxiliary,
        )

    manager = start()
    first = await manager.create("chat")
    await manager.send_message(first.id, "中文回答。版本 3.12，手册 RUNBOOK.md。依赖请改用 Poetry。")
    second = await manager.create("chat")
    await manager.send_message(second.id, "依赖管理现在改用 uv。")
    request = main.chat.await_args.kwargs
    shared = ["全局约定", "项目约定", "中文", "3.12", "RUNBOOK.md"]
    for item in [*shared, "使用 Poetry"]:
        assert item in request["system"]
    assert len(request["messages"]) == 1
    assert "第一轮原始回答" not in request["system"] and "内部推理" not in request["system"]
    await manager.finish_memory_tasks()
    review = json.loads(auxiliary.chat.await_args_list[0].kwargs["messages"][0]["content"])
    assert "内部推理" not in str(review)

    manager = start()
    third = await manager.create("one_shot")
    await manager.send_message(third.id, "如何安装依赖？")
    await manager.finish_memory_tasks()
    system = main.chat.await_args.kwargs["system"]
    for item in [*shared, "使用 uv"]:
        assert item in system
    assert "Poetry" not in system
