from __future__ import annotations

from unittest.mock import AsyncMock, patch

from rich.markdown import Markdown
from textual.widget import Widget

from mini_claude.tui.app import (
    LLMStreamBlock,
    MiniTuiApp,
    ToolCallBlock,
    _preview,
)


# 功能：验证 _preview 超出长度时截断并追加省略号
# 设计：不依赖任何 TUI 组件，纯函数测试
def test_preview_truncates() -> None:
    assert _preview("abcde", 3) == "abc…"
    assert _preview("ab", 5) == "ab"


# 功能：窄屏首屏不滚动，连接状态和输入框可见，放宽窗口后恢复显示会话编号。
# 设计：在同一会话里调整终端宽度，检查实际布局，防止长编号挤掉状态或截断快捷键。
async def test_welcome_fits_narrow_terminal_and_resizes() -> None:
    app = MiniTuiApp("127.0.0.1", 7437)
    app._session_id = "sess-4c856890b73a"
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(40, 14)) as pilot:
            app._handle_event({"type": "session.waiting_for_input", "session_id": app._session_id})
            await pilot.pause()
            assert app.query_one("#banner").display
            assert app.query_one("#log-view").max_scroll_y == 0
            assert not app.query_one("#session").display
            assert app.query_one("#state").region.right <= 40
            assert app.query_one("#prompt").region.bottom < 14
            await pilot.resize_terminal(79, 14)
            assert app.query_one("#log-view").max_scroll_y == 0
            await pilot.resize_terminal(80, 24)
            session = app.query_one("#session")
            assert session.display and app._session_id in session.visual.plain
            assert session.region.right <= app.query_one("#state").region.x


# 功能：回放或外部任务的首条记录也能让欢迎区退场，不占用聊天记录的空间。
# 设计：跳过本地输入，直接注入任务事件，检查首条记录在短窗口中的位置。
async def test_first_run_replaces_welcome() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(48, 12)) as pilot:
            app._handle_event({"type": "run.started", "run_id": "r", "goal": "查看文件"})
            await pilot.pause()
            assert not app.query_one("#banner").display
            assert app.query_one("#log-view").max_scroll_y == 0
            assert app.query_one(".run-header").region.bottom <= app.query_one("#prompt").region.y


# 功能：工具默认只显示单行摘要，点击三角可展开运行参数、查看错误并再次收起
# 设计：在小终端末行展开运行中的工具，模拟长错误返回，再分别点击详情与摘要验证折叠范围
async def test_tool_triangle_toggles_details_while_running() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 16)) as pilot:
            name = "mcp_server_" + "x" * 80
            block = ToolCallBlock(name, {"command": "echo hello"})
            app._append(block)
            await pilot.pause()
            summary = block.query_one(".summary")
            detail = block.query_one(".detail")
            assert block.size.height == 1 and not detail.display
            assert summary.visual.plain == f"▸ running  {name}"

            await pilot.click(summary)
            assert detail.display and "echo hello" in detail.visual.plain
            assert summary.visual.plain == f"▾ running  {name}"
            block.set_result("oops\n" * 25, 42, is_error=True)
            await pilot.pause()
            assert summary.visual.plain == f"▾ failed  {name}"
            assert "oops" in detail.visual.plain and "42ms" in detail.visual.plain
            await pilot.click(detail)
            assert detail.display
            await pilot.click(summary)
            assert block.size.height == 1 and not detail.display
            assert summary.visual.plain == f"▸ failed  {name}"


# 功能：验证 llm.token 事件累积到 LLMStreamBlock，不连续 token 各自新开一块
# 设计：monkey-patch _append 收集追加的 widgets，断言 token 追加到同一块；
#       发送非 token 事件后新 block 被重置，下一个 token 开启新块
def test_llm_tokens_accumulate_in_block() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "Hello", "run_id": "r", "ts": "t"})
    app._handle_event({"type": "llm.token", "token": " world", "run_id": "r", "ts": "t"})

    assert len(appended) == 1  # same block reused
    assert isinstance(appended[0], LLMStreamBlock)
    assert appended[0]._text == "Hello world"  # type: ignore[attr-defined]


# 功能：后台进度单独显示为纯文本，不中断主模型的流式正文或改变用量。
# 设计：在同一任务的两段正文之间插入含标记的汇报，检查实际渲染、文本块和状态行。
async def test_run_progress_keeps_stream_and_usage_intact() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test():
            app._handle_event({"type": "llm.token", "run_id": "r", "token": "Hello"})
            usage = app.query_one("#usage").visual.plain
            message = "正在检查 [red]测试[/red] 结果。"
            app._handle_event({"type": "run.progress", "run_id": "r", "message": message})
            assert app.query_one("#log-view .run-progress").visual.plain == message
            assert app.query_one("#usage").visual.plain == usage
            app._handle_event({"type": "llm.token", "run_id": "r", "token": " world"})
            assert app.query_exactly_one(LLMStreamBlock).content == "Hello world"


# 功能：重试改写只替换当前任务的半句话，保留同时输出的其他任务。
# 设计：交错显示两个任务，在另一任务结束前后分别替换和追加，检查两个文本块。
def test_llm_retry_replaces_partial_text() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = appended.append  # type: ignore[method-assign]
    app._handle_event({"type": "llm.token", "run_id": "a", "token": "partial"})
    app._handle_event({"type": "llm.token", "run_id": "b", "token": "other"})
    app._handle_event({"type": "llm.token", "run_id": "a", "token": "new", "replace": True})
    app._handle_event({"type": "step.finished", "run_id": "b"})
    app._handle_event({"type": "llm.token", "run_id": "a", "token": " answer"})
    assert len(appended) == 2
    assert isinstance(appended[0], LLMStreamBlock)
    assert appended[0].content == "new answer"
    assert isinstance(appended[1], LLMStreamBlock)
    assert appended[1]._text == "other" and appended[1]._finalized


# 功能：验证 LLMStreamBlock 结束时会把累积文本渲染为 Rich Markdown
# 设计：直接调用 finalize_markdown，断言 renderable 类型，覆盖 Markdown polish 的核心行为
def test_llm_block_finalize_renders_markdown() -> None:
    block = LLMStreamBlock()
    block.append_token("## Title\n\n- one\n\n```python\nprint('hi')\n```")
    block.finalize_markdown()
    assert isinstance(block.content, Markdown)


# 功能：验证非 token 事件结束当前任务的文本块，下一个 token 开启新块
# 设计：插入 step.started 中断流，验证之前的 block 被 finalize，之后的 llm.token 创建新 LLMStreamBlock
def test_llm_block_resets_after_non_token_event() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "A", "run_id": "r", "ts": "t"})
    app._handle_event({"type": "step.started", "run_id": "r", "step": 2, "ts": "t"})
    app._handle_event({"type": "llm.token", "token": "B", "run_id": "r", "ts": "t"})

    llm_blocks = [w for w in appended if isinstance(w, LLMStreamBlock)]
    assert len(llm_blocks) == 2
    assert llm_blocks[0]._finalized  # type: ignore[attr-defined]


# 功能：验证 run.started 事件追加 Static widget 且包含 run_id 和 goal
# 设计：monkey-patch _append，断言追加的 widget 的 renderable 包含关键字段
def test_run_started_appends_widget_with_content() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.started", "run_id": "run-abc", "goal": "do the thing", "ts": "t"
    })

    assert len(appended) == 1
    rendered = appended[0].content
    assert "run-abc" in rendered
    assert "do the thing" in rendered


# 功能：验证 run.finished success 追加包含 "completed" 的 widget
# 设计：monkey-patch _append，检查 rendered 内容包含 completed 和 green
def test_run_finished_success_shows_completed() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "success", "steps": 3, "ts": "t"
    })

    rendered = appended[0].content
    assert "completed" in rendered
    assert "green" in rendered


# 功能：主任务和子任务受阻时分别显示黄色 blocked 状态
# 设计：直接投递两类结束事件，防止受阻被显示为已完成或执行失败
def test_blocked_run_and_subagent_show_blocked() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = appended.append  # type: ignore[method-assign]
    for event in ("subagent.finished", "run.finished"):
        app._handle_event({"type": event, "run_id": "r", "status": "blocked", "steps": 2})
    assert len(appended) == 2
    for block in appended:
        assert "blocked" in block.content and "yellow" in block.content


# 功能：验证 run.finished failed 追加包含 "failed" 和 red 的 widget
# 设计：与 success 对称，检查颜色标记差异
def test_run_finished_failed_shows_red() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "failed",
        "steps": 1, "reason": "llm_error", "ts": "t"
    })

    rendered = appended[0].content
    assert "failed" in rendered
    assert "red" in rendered


# 功能：验证 tool.call_started 追加 ToolCallBlock，call_finished 更新其结果
# 设计：直接调用 _handle_event 两次，通过 _pending_tool_blocks 验证状态流转
def test_tool_call_started_and_finished() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "params": {"command": "echo hi"},
        "run_id": "r", "ts": "t",
    })
    assert "uid-1" in app._pending_tool_blocks  # type: ignore[attr-defined]

    app._handle_event({
        "type": "tool.call_finished",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "elapsed_ms": 42,
        "output": "hi",
        "run_id": "r", "ts": "t",
    })
    assert "uid-1" not in app._pending_tool_blocks  # type: ignore[attr-defined]
    block = appended[0]
    assert isinstance(block, ToolCallBlock)
    assert block._finished  # type: ignore[attr-defined]
    assert block._output == "hi"  # type: ignore[attr-defined]


# 功能：验证 note_save 成功完成时工具块摘要显示 remembered
# 设计：直接操作 ToolCallBlock，覆盖 note_save 的特殊低噪声展示策略
def test_note_save_tool_block_shows_remembered() -> None:
    block = ToolCallBlock("note_save", {"content": "Python 3.12"})
    block.set_result("saved", 3)
    assert "remembered" in block._summary()  # type: ignore[attr-defined]


# 功能：验证提交用户输入时会追加 user turn，并进入 busy 状态
# 设计：用 fake client 替代 SocketClient，直接调用 on_chat_text_area_submitted，
#       覆盖 TextArea 清空内容 + 设置 busy 占位符的核心状态迁移
async def test_input_submit_appends_user_turn_and_disables_prompt() -> None:
    class _FakeArea:
        def __init__(self) -> None:
            self.disabled = False
            self.border_title = ""
            self.text = "hello"

    class _FakeEvent:
        def __init__(self, area: _FakeArea) -> None:
            self.value = area.text
            self.text_area = area

    class _FakeClient:
        async def send_command(self, method: str, params: dict) -> dict:
            return {"run_id": "run-1"}

    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]
    app._update_header = lambda state: None  # type: ignore[method-assign]
    app._client = _FakeClient()  # type: ignore[assignment]
    app._session_id = "sess-1"

    area = _FakeArea()
    event = _FakeEvent(area)
    await app.on_chat_text_area_submitted(event)  # type: ignore[arg-type]

    assert app._busy  # type: ignore[attr-defined]
    assert area.disabled
    assert area.text == ""
    assert "agent is working" in area.border_title.lower()
    assert str(appended[0].content) == "> hello"


# 功能：本地输入的长问题只显示一次，任务标题保留编号，其他来源的目标照常显示。
# 设计：在提交和回显之间插入另一任务，再投递同名外部任务，验证按完整内容去重且只生效一次。
async def test_local_question_is_not_repeated_in_run_header() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._session_id = "chat"
    app._client = AsyncMock()
    question = "比较两篇文章的论点和依据。" * 10
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            app._handle_event({"type": "session.waiting_for_input", "session_id": "chat"})
            app._prompt().text = question
            await pilot.press("enter")
            for run, goal in [("other", "其他任务"), ("local", question), ("later", question)]:
                app._handle_event({"type": "run.started", "run_id": run, "goal": goal})
            await pilot.pause()
            assert app.query_one(".user-turn").visual.plain == "> " + question
            headers = [widget.visual.plain for widget in app.query(".run-header")]
            assert "其他任务" in headers[0]
            assert headers[1] == "run  local"
            assert question[:96] in headers[2]


# 功能：其他会话结束或等待输入时，当前聊天的输入框和忙碌状态保持不变。
# 设计：挂载真实 TUI，交错投递本会话、一次性任务和另一聊天的状态事件。
async def test_only_current_session_controls_prompt() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._session_id = "chat"
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test():
            prompt = app._prompt()
            assert prompt is not None
            app._handle_event({"type": "session.waiting_for_input", "session_id": "chat"})
            assert not prompt.disabled
            app._handle_event({"type": "session.closed", "session_id": "one-shot"})
            assert not prompt.disabled

            app._busy = True
            prompt.disabled = True
            app._handle_event({"type": "session.waiting_for_input", "session_id": "other"})
            assert app._busy and prompt.disabled
            app._handle_event({"type": "session.waiting_for_input", "session_id": "chat"})
            assert not app._busy and not prompt.disabled
            app._handle_event({"type": "session.closed", "session_id": "chat"})
            assert prompt.disabled and prompt.border_title == "session closed"


# 功能：验证未知事件类型不抛异常也不追加任何 widget
# 设计：发送 type 为 unknown 的事件，断言 appended 为空
def test_unknown_event_silently_ignored() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "some.unknown.type", "run_id": "r", "ts": "t"})
    assert appended == []


# 功能：推理、正文和多步工具调用共用输入框上方的一行用量，结算时替换估算值。
# 设计：交错投递快照和正文，核对输入缓存、当前窗口占比、累计输出以及真实挂载位置。
async def test_live_usage_reuses_one_line_across_steps() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 18)) as pilot:
            line = app.query_one("#usage")
            assert not line.display
            app._handle_event({"type": "run.started", "run_id": "r"})
            counts = dict(run_id="r", input_tokens=100, cache_read_input_tokens=80,
                          cache_creation_input_tokens=20)
            progress = dict(type="llm.progress", context_window=1000, **counts)
            app._handle_event({**progress, "estimated_output_tokens": 10})
            await pilot.pause()
            assert line.display and line.size.height == 1
            assert app.query_one("#log-view").region.bottom == line.region.y
            assert line.region.bottom <= app.query_one("#prompt").region.y
            assert "out ≈10" in line.visual.plain and "ctx ≈21.00%" in line.visual.plain
            app._handle_event({"type": "llm.token", "run_id": "r", "token": "Hello"})
            app._handle_event({**progress, "estimated_output_tokens": 30})
            app._handle_event({"type": "llm.token", "run_id": "r", "token": " world"})
            assert "out ≈30" in line.visual.plain and "ctx ≈23.00%" in line.visual.plain
            assert app.query_one(LLMStreamBlock).content == "Hello world"
            app._handle_event(dict(type="llm.usage", output_tokens=25, context_pct=0.2, **counts))
            assert "≈" not in line.visual.plain
            assert "in 200" in line.visual.plain and "out 25" in line.visual.plain
            assert "cache 80" in line.visual.plain and "ctx 22.50%" in line.visual.plain

            app._handle_event({"type": "step.started", "run_id": "r", "step": 2})
            app._handle_event({**progress, "input_tokens": 300, "estimated_output_tokens": 2})
            assert "out ≈27" in line.visual.plain and "ctx ≈40.20%" in line.visual.plain
            app._handle_event({**counts, "type": "llm.usage", "input_tokens": 300,
                               "output_tokens": 3, "context_pct": 0.4})
            app._handle_event({"type": "run.finished", "run_id": "r", "status": "success"})
            await pilot.pause()
            assert "in 600" in line.visual.plain and "out 28" in line.visual.plain
            assert "cache 160" in line.visual.plain and "ctx 40.30%" in line.visual.plain
            assert list(app.query(".usage")) == [line]
            assert not app.query("#log-view .usage")
            app._handle_event({"type": "run.started", "run_id": "next"})
            assert not line.display


# 功能：旧版流式回复改写、子任务和交错运行的用量互不干扰，压缩后清除旧窗口读数。
# 设计：模拟没有进度事件的历史记录，混入另一个运行和子任务，核对唯一状态行变化。
async def test_usage_without_progress_and_interleaved_runs() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test():
            line = app.query_one("#usage")
            token = dict(type="llm.token", run_id="r", token="abcdefgh")
            app._handle_event(token)
            assert "out ≈2" in line.visual.plain
            app._handle_event({**token, "replace": True, "token": "好"})
            assert "out ≈1" in line.visual.plain
            usage = dict(type="llm.usage", run_id="r", input_tokens=200, output_tokens=4,
                         context_pct=0.1)
            app._handle_event(usage)
            assert "out 4" in line.visual.plain and "ctx 10.00%" in line.visual.plain
            settled = line.visual.plain
            app._handle_event({"type": "subagent.started", "run_id": "child"})
            app._handle_event({**token, "run_id": "child"})
            app._handle_event({**usage, "type": "llm.progress", "run_id": "child",
                               "estimated_output_tokens": 100, "context_window": 1000})
            app._handle_event({**usage, "run_id": "child", "output_tokens": 100})
            assert line.visual.plain == settled
            app._handle_event({**usage, "run_id": "other", "output_tokens": 99})
            assert "out 99" in line.visual.plain
            app._handle_event(usage)
            assert "out 8" in line.visual.plain
            app._handle_event({"type": "context.compacted", "run_id": "r"})
            assert not line.display
            app._handle_event(token)
            assert "ctx" not in line.visual.plain and "out ≈10" in line.visual.plain


# 功能：小终端中，首次显示用量和正文增高时跟随末行，手动上翻后不抢回滚动位置。
# 设计：等待 scroll_end 所在的刷新回调执行，再检查密集分片和异步汇报到达后的滚动位置。
async def test_usage_and_stream_keep_latest_line_visible() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 13)):
            log = app.query_one("#log-view")
            app._handle_event({"type": "step.started", "run_id": "r", "step": 1})
            await log.wait_for_refresh()
            assert log.is_vertical_scroll_end
            app._handle_event({"type": "llm.progress", "run_id": "r", "input_tokens": 100,
                               "estimated_output_tokens": 1, "context_window": 1000})
            await log.wait_for_refresh()
            assert log.is_vertical_scroll_end
            token = {"type": "llm.token", "run_id": "r", "token": "new line\n" * 10}
            app._handle_event(token)
            await log.wait_for_refresh()
            assert log.is_vertical_scroll_end
            for _ in range(10):
                app._handle_event(token)
            await log.wait_for_refresh()
            assert log.is_vertical_scroll_end
            log.scroll_home(animate=False)
            await log.wait_for_refresh()
            app._handle_event(token)
            await log.wait_for_refresh()
            assert log.scroll_y == 0
            app._handle_event({"type": "run.progress", "run_id": "r", "message": "正在检查文件。"})
            await log.wait_for_refresh()
            assert log.scroll_y == 0
