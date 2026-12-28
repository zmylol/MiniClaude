from __future__ import annotations

from unittest.mock import AsyncMock, patch

from rich.markdown import Markdown
from textual.widget import Widget
from textual.widgets import Static

from mini_claude.tui.app import (
    LLMStreamBlock,
    MiniTuiApp,
    ToolCallBlock,
    _preview,
)


# 兼容不同 Textual 版本的原始内容属性，未挂载组件无法直接调用 render。
def _content(widget: Static):
    return widget.content if hasattr(widget, "content") else widget.renderable


# 功能：验证 _preview 超出长度时截断并追加省略号
# 设计：不依赖任何 TUI 组件，纯函数测试
def test_preview_truncates() -> None:
    assert _preview("abcde", 3) == "abc…"
    assert _preview("ab", 5) == "ab"


# 功能：窄屏首屏不滚动，连接状态和输入框可见，放宽窗口后可查看快捷键和会话编号。
# 设计：在同一会话里调整终端宽度，验证页脚布局和详细信息开关。
async def test_welcome_fits_narrow_terminal_and_resizes() -> None:
    app = MiniTuiApp("127.0.0.1", 7437)
    app._session_id = "sess-4c856890b73a"
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(40, 14)) as pilot:
            app._handle_event({"type": "session.waiting_for_input", "session_id": app._session_id})
            await pilot.pause()
            assert app.query_one("#banner").display
            assert app.query_one("#log-view").max_scroll_y == 0
            assert not app.query_one("#hints").display
            assert app.query_one("#state").region.right <= 40
            assert "就绪" in app.query_one("#state").render().plain
            assert app.query_one("#prompt").region.bottom < 14
            await pilot.resize_terminal(79, 14)
            assert app.query_one("#log-view").max_scroll_y == 0
            await pilot.resize_terminal(80, 24)
            assert app.query_one("#hints").display
            assert "✳ MiniClaude" in app.query_one("#brand").render().plain
            assert app.screen.styles.background.hex == "#171717"
            assert app.query_one("#brand").styles.color.hex == "#E8A278"
            assert not app.query_one("#details").display
            await pilot.press("ctrl+o")
            assert app.query_one("#details").display
            assert app._session_id in app.query_one("#connection").render().plain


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


# 功能：模型、上下文与助手圆点按实际事件显示，帮助和命令菜单可从输入区呼出。
# 设计：用真实按键操作单栏输入框，再注入交错事件验证子任务不会改写主模型。
async def test_conversation_footer_and_prompt() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._session_id = "chat"
    app._client = AsyncMock()
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 24)) as pilot:
            app._handle_event(dict(type="session.waiting_for_input", session_id="chat"))
            await pilot.press("question_mark")
            assert app.query_one("#help").display
            app._handle_event(dict(type="permission.requested", tool_use_id="help", tool_name="bash"))
            await pilot.pause()
            await pilot.press("ctrl+g")
            assert not app.query_one("#help").display
            await pilot.press("n")
            app._handle_event(dict(type="permission.denied", tool_use_id="help", decision="deny_once"))
            await pilot.pause()
            assert app.query_one("#help").display
            await pilot.press("escape", "slash")
            assert not app.query_one("#help").display
            assert "compact" in app.query_one("SlashCompleteWidget").render().plain
            await pilot.press("escape", "backspace", "a", "ctrl+j", "b")
            assert app._prompt().text == "a\nb"
            app._handle_event(dict(type="run.started", run_id="main", goal="检查权限"))
            app._handle_event(dict(type="llm.model_selected", run_id="main", model="claude-sonnet-4-6"))
            app._handle_event(dict(type="subagent.started", run_id="child"))
            app._handle_event(dict(type="llm.model_selected", run_id="child", model="other"))
            app._handle_event(dict(type="llm.token", run_id="main", token="已检查。"))
            app._handle_event(dict(type="llm.usage", run_id="main", output_tokens=10, context_pct=0.12))
            await pilot.pause()
            assert app.query_one(".reply Label").render().plain.strip() == "●"
            assert "Sonnet" in app.query_one("#model").render().plain
            assert "上下文 12%" in app.query_one("#context").render().plain
            assert app.query_one("#footer").region.bottom == 24
            await pilot.resize_terminal(40, 14)
            assert not app.query_one("#separator").display
            assert app.query_one("#state").region.right <= 40
            app._handle_event(dict(type="context.compacted", run_id="main"))
            assert not app.query_one("#context").display


# 功能：小窗口只展示当前可见的命令，执行时不把展开后的模板当作用户问题。
# 设计：让候选超过窗口可用行数，通过键盘跳到末项并模拟技能执行的两个相邻事件。
async def test_narrow_slash_menu_and_skill_turn() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._client = AsyncMock()
    app._session_id = "chat"
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(40, 14)) as pilot:
            app._handle_event(dict(type="session.waiting_for_input", session_id="chat"))
            app._slash_items = [(f"skill{i}", "多行说明" * 20) for i in range(10)]
            await pilot.press("slash", "up")
            assert app.query_one("#footer").region.bottom == 14
            assert "skill9" in app.query_one("SlashCompleteWidget").render().plain
            await pilot.resize_terminal(80, 24)
            await pilot.resize_terminal(40, 14)
            await pilot.pause()
            assert app.query_one("#footer").region.bottom == 14
            assert app.query_one("#prompt").region.y < 14
            await pilot.press("tab", "enter")
            app._handle_event(dict(type="skill.invoked", run_id="r", skill_name="skill9"))
            app._handle_event(dict(type="run.started", run_id="r", goal="展开的模板"))
            await pilot.pause()
            assert app.query_one(".user-turn").render().plain == "❯ /skill9"
            assert not app.query(".run-header")


# 功能：并发审批逐条展示，缩小窗口时命令和当前选项保持相邻。
# 设计：交错注入两条请求和后台消息，通过按键与外部决策分别完成它们，核对审批对象。
async def test_pending_commands_remain_paired_on_resize() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._client = AsyncMock()
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 24)) as pilot:
            for uid in ("first", "second"):
                app._handle_event(dict(type="permission.requested", tool_use_id=uid,
                                       tool_name="bash", params={"command": f"echo {uid}"},
                                       param_preview="echo…"))
            app._handle_event(dict(type="run.progress", message="后台任务\n" * 15))
            await pilot.resize_terminal(40, 14)
            await pilot.pause()
            assert len(app.query("PermissionSelect")) == 1
            approval = next(w for w in app.query("PermissionBlock") if w.display)
            assert "echo first" in approval.query_one(Static).render().plain
            assert approval.region.bottom == app.query_one("PermissionSelect").region.y
            assert not app.query_one("#composer").display
            await pilot.press("n")
            app._client.send_command.assert_awaited_once_with(
                "permission.respond", {"tool_use_id": "first", "decision": "deny_once"}
            )
            app._handle_event(dict(type="permission.denied", tool_use_id="first", decision="deny_once"))
            await pilot.pause()
            assert "echo second" in app.query_one("PermissionBlock.pending Static").render().plain
            app._handle_event(dict(type="permission.denied", tool_use_id="second", decision="timeout"))
            await pilot.pause()
            assert app.query_one("#composer").display
            assert not app.query("PermissionSelect")


# 功能：窄屏可翻页检查多行命令末尾，审批选择仍保留焦点。
# 设计：用超过日志高度的命令和截断预览，验证显示完整参数且可通过键盘抵达最后一行。
async def test_approval_pages_through_long_commands() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._client = AsyncMock()
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(40, 14)) as pilot:
            command = "echo begin\n" * 10 + "echo end"
            app._handle_event(dict(type="permission.requested", tool_use_id="a", tool_name="bash",
                                   params={"command": command}, param_preview="echo…"))
            await pilot.pause()
            approval = app.query_one("PermissionBlock")
            assert approval.max_scroll_y > 0
            await pilot.press("pagedown")
            assert approval.is_vertical_scroll_end
            assert app.query_one("PermissionSelect").has_focus
            await pilot.press("pageup")
            assert approval.scroll_y == 0
            await pilot.press("pagedown", "n")
            app._handle_event(dict(type="permission.denied", tool_use_id="a", decision="deny_once"))
            await pilot.pause()
            assert approval.scroll_y == 0
            assert "已拒绝" in approval.query_one(Static).render().plain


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
            assert summary.render().plain == f"▸ 执行中  {name}"

            await pilot.click(".summary")
            assert detail.display and "echo hello" in detail.render().plain
            assert summary.render().plain == f"▾ 执行中  {name}"
            block.set_result("oops\n" * 25, 42, is_error=True)
            await pilot.pause()
            assert summary.render().plain == f"▾ 失败  {name}"
            assert "oops" in detail.render().plain and "42ms" in detail.render().plain
            await pilot.click(".detail")
            assert detail.display
            await pilot.click(".summary")
            assert block.size.height == 1 and not detail.display
            assert summary.render().plain == f"▸ 失败  {name}"


# 功能：文件工具只预览实际目标，原样保留中文路径中的标记，不泄露文件内容。
# 设计：用同一路径检查读、写两种工具，并用多行内容和未指定路径的目录列表覆盖默认值。
def test_tool_file_summaries() -> None:
    path = "src/[red]示例.py"
    for name, label in [("read_file", "Read"), ("write_file", "Write")]:
        block = ToolCallBlock(name, {"path": path, "content": "private\ntext"})
        block.set_result("private\ntext", 4)
        assert block._summary().plain.split() == ["▸", label, path]
    directory = ToolCallBlock("list_dir", {})
    directory.set_result("private", 3)
    assert directory._summary().plain.split() == ["▸", "List", "."]


# 功能：命令行默认只显示命令，点击展开结果后可切换详情查看完整参数和耗时。
# 设计：模拟结果先于组件挂载到达，检查多行命令不会挤占其他行，原始数据仍能展开查看。
async def test_tool_bash_result_preview() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(60, 20)) as pilot:
            block = ToolCallBlock("bash", {"command": "pytest -q\necho done"})
            app._append(block)
            block.set_result("12 passed in 0.83s\ndone", 840)
            await pilot.pause()
            summary = block.query_one(".summary")
            assert summary.render().plain == "▸ Bash   pytest -q ↵ echo done"
            assert block.size.height == 1
            await pilot.click(".summary")
            detail = block.query_one(".detail")
            assert detail.render().plain == "└─ 12 passed in 0.83s\ndone"
            metadata = block.query_one(".tool-meta")
            assert not metadata.display
            await pilot.press("ctrl+o")
            assert metadata.display
            assert "840ms" in metadata.render().plain and "pytest -q\\necho done" in metadata.render().plain
            await pilot.click(".summary")
            assert not detail.display and not metadata.display and block.size.height == 1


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
        async with app.run_test() as pilot:
            app._handle_event({"type": "llm.token", "run_id": "r", "token": "Hello"})
            usage = app.query_one("#usage").render().plain
            message = "正在检查 [red]测试[/red] 结果。"
            app._handle_event({"type": "run.progress", "run_id": "r", "message": message})
            assert app.query_one("#log-view .run-progress").render().plain == message
            assert app.query_one("#usage").render().plain == usage
            app._handle_event({"type": "llm.token", "run_id": "r", "token": " world"})
            await pilot.pause()
            assert len(app.query(LLMStreamBlock)) == 1
            assert app.query_one(LLMStreamBlock).render().plain == "Hello world"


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
    assert str(_content(appended[0])) == "new answer"
    assert isinstance(appended[1], LLMStreamBlock)
    assert appended[1]._text == "other" and appended[1]._finalized


# 功能：验证 LLMStreamBlock 结束时会把累积文本渲染为 Rich Markdown
# 设计：直接调用 finalize_markdown，断言 renderable 类型，覆盖 Markdown polish 的核心行为
def test_llm_block_finalize_renders_markdown() -> None:
    block = LLMStreamBlock()
    block.append_token("## Title\n\n- one\n\n```python\nprint('hi')\n```")
    block.finalize_markdown()
    assert isinstance(_content(block), Markdown)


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


# 功能：外部任务保留目标，运行编号、步骤和普通日志按需显示。
# 设计：渲染真实终端并切换详细模式，检查补充信息可恢复且不会隐藏警告。
async def test_run_started_appends_widget_with_content() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            app._handle_event(dict(type="run.started", run_id="run-abc", goal="do the thing"))
            app._handle_event(dict(type="step.started", run_id="run-abc", step=1))
            for level in ["INFO", "WARNING"]:
                app._handle_event(dict(type="log.line", level=level, message="[x]"))
            await pilot.pause()
            assert "do the thing" in app.query_one(".run-header").render().plain
            details = list(app.query("#log-view .diagnostic"))
            assert len(details) == 3 and all(not line.display for line in details)
            assert app.query_one(".warning").display
            await pilot.press("ctrl+o")
            assert all(line.display for line in details)
            assert "run-abc" in details[0].render().plain
            await pilot.press("ctrl+o")
            assert all(not line.display for line in details)


# 功能：验证完成行按任务显示实际工具调用次数和耗时。
# 设计：交错两个任务，使用回放时间戳并传入不同的步数，避免用步数代替工具次数。
def test_run_finished_success_shows_completed() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event(dict(type="run.started", run_id="r", ts="2026-02-02T01:00:00Z"))
    for run_id in ("r", "another", "r"):
        app._handle_event(dict(type="tool.call_started", run_id=run_id, tool_name="read_file"))
    app._handle_event(dict(type="run.finished", run_id="r", status="success", steps=3,
                           ts="2026-02-02T01:00:04.200Z"))
    assert _content(appended[-1]).plain == "✓ 完成  ·  2 次工具调用  ·  4.2s"


# 功能：中途订阅或回放时，子任务耗时以事件记录的起止时间为准。
# 设计：连续投递相隔 105 秒的起止事件，排除按客户端收到消息的间隔计时。
def test_subagent_elapsed_uses_event_timestamps() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    appended: list[Widget] = []
    app._append = appended.append  # type: ignore[method-assign]
    app._handle_event(dict(type="subagent.started", run_id="child", ts="2026-02-02T01:00:00Z"))
    app._handle_event(dict(type="subagent.finished", run_id="child", status="success",
                           ts="2026-02-02T01:01:45Z"))
    assert _content(appended[0]).plain.endswith("105.0s")


# 功能：每个子智能体只占一行，主任务仍显示正文和工具计数。
# 设计：交错投递父工具、嵌套子任务及不同终态，检查原行更新且详细模式也不暴露子任务内容。
async def test_subagent_activity_updates_one_line_per_run() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            await pilot.press("ctrl+o")
            spawn = dict(run_id="main", tool_name="spawn_agent", tool_use_id="spawn")
            app._handle_event(dict(type="tool.call_started", params={"prompt": "内部任务"}, **spawn))
            app._handle_event(dict(type="subagent.started", run_id="a", parent_run_id="main",
                                   description="检查\n依赖"))
            app._handle_event(dict(type="tool.call_finished", output="内部编号", **spawn))
            app._handle_event(dict(type="subagent.started", run_id="b", parent_run_id="a"))
            app._handle_event(dict(type="llm.token", run_id="main", token="主"))
            for event in [
                dict(type="llm.token", token="子任务回复"),
                dict(type="run.progress", message="子任务推送"),
                dict(type="log.line", level="WARNING", message="内部日志"),
                dict(type="step.started", step=1),
                dict(type="tool.call_started", tool_name="bash", tool_use_id="tool"),
                dict(type="tool.call_finished", tool_name="bash", tool_use_id="tool", output="结果"),
            ]:
                app._handle_event(dict(event, run_id="a"))
            app._handle_event(dict(type="llm.token", run_id="b", token="嵌套回复"))
            app._handle_event(dict(type="llm.token", run_id="main", token="任务"))
            await pilot.pause()
            first, second = app.query("#log-view .log-line")
            assert "检查 依赖 智能体运行中" in first.render().plain
            assert "子智能体运行中" in second.render().plain
            assert not app.query(".diagnostic, .run-progress, ToolCallBlock")
            assert [block._text for block in app.query(LLMStreamBlock)] == ["主任务"]
            app._handle_event(dict(type="subagent.finished", run_id="b", status="blocked"))
            assert "受阻" in second.render().plain and "运行中" in first.render().plain
            app._handle_event(dict(type="subagent.finished", run_id="a", status="success"))
            result = dict(run_id="main", tool_name="agent_result", tool_use_id="result")
            app._handle_event(dict(type="tool.call_started", **result))
            app._handle_event(dict(type="tool.call_finished", output="子任务回复", **result))
            app._handle_event(dict(type="run.finished", run_id="main", status="success"))
            await pilot.pause()
            assert "已完成" in first.render().plain and "运行中" not in first.render().plain
            assert list(app.query("#log-view .log-line")) == [first, second]
            assert not app.query(ToolCallBlock)
            assert "2 次工具调用" in app.query_one(".run-ok").render().plain


# 功能：启动子智能体的审批卡展示完整参数，审批结束后只保留简短描述。
# 设计：用截断的预览和较长的提示词核对卡片两种状态，覆盖角色和后台执行选项。
async def test_spawn_approval_shows_full_parameters_only_while_pending() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            params = dict(description="检查\n依赖", prompt="只读检查" * 30 + "[red]完整末尾",
                          subagent_type="reviewer", run_in_background=True)
            app._handle_event(dict(type="permission.requested", tool_name="spawn_agent",
                                   tool_use_id="spawn", params=params, param_preview="预览…"))
            await pilot.pause()
            row = app.query_one("PermissionBlock.pending Static")
            pending = row.render().plain
            assert params["prompt"] in pending
            assert '"subagent_type": "reviewer"' in pending and '"run_in_background": true' in pending
            app._handle_event(dict(type="permission.granted", tool_use_id="spawn", decision="allow_once"))
            await pilot.pause()
            summary = row.render().plain
            assert "检查 依赖" in summary and "\n" not in summary and "完整末尾" not in summary


# 功能：协调智能体的并行批次可见并更新整批状态，其他内部调用仍隐藏。
# 设计：从子任务启动到结束分别模拟批次完成与失败，检查折叠摘要和主任务统计隔离。
def test_coordinator_run_workers_summary() -> None:
    for terminal, status in [("tool.call_finished", "已完成"), ("tool.call_failed", "失败")]:
        app = MiniTuiApp("127.0.0.1", 0)
        rows: list[Widget] = []
        app._append = rows.append  # type: ignore[method-assign]
        app._handle_event(dict(type="subagent.started", run_id="coordinator", parent_run_id="main"))
        app._handle_event(dict(type="tool.call_started", run_id="coordinator", tool_name="read_file"))
        batch = dict(run_id="coordinator", tool_name="run_workers", tool_use_id="batch")
        params = {"tasks": [{"prompt": "任务一"}, {"prompt": "任务二"}]}
        app._handle_event(dict(type="tool.call_started", params=params, **batch))
        block, = [row for row in rows if isinstance(row, ToolCallBlock)]
        assert block._summary().plain == "▸ 执行中  2 个并行任务"
        app._handle_event(dict(type=terminal, **batch))
        app._handle_event(dict(type="subagent.finished", run_id="coordinator", status="success"))
        assert block._summary().plain == f"▸ {status}  2 个并行任务"
        assert "coordinator" not in app._usage_by_run


# 功能：并行任务审批展示所有任务的完整提示和文件范围，审批结束后只保留数量。
# 设计：注入两个任务和截断预览，在真实审批卡上检查第二项的末尾及审批后单行摘要。
async def test_run_workers_approval_shows_tasks_and_files() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            tasks = [
                dict(description="实现", prompt="编写功能", files=["src/a.py"]),
                dict(description="测试", prompt="检查结果" * 30 + "[red]末尾", files=["tests/b.py"]),
            ]
            app._handle_event(dict(type="subagent.started", run_id="coordinator", parent_run_id="main"))
            app._handle_event(dict(type="permission.requested", tool_name="run_workers", run_id="coordinator",
                                   tool_use_id="batch", params={"tasks": tasks}, param_preview="预览…"))
            await pilot.pause()
            row = app.query_one("PermissionBlock.pending Static")
            pending = row.render().plain
            for task in tasks:
                assert task["prompt"] in pending and task["files"][0] in pending
            app._handle_event(dict(type="permission.granted", run_id="coordinator", tool_use_id="batch", decision="allow_once"))
            summary = row.render().plain
            assert "2 个并行任务" in summary and "\n" not in summary and "末尾" not in summary


# 功能：子智能体内部工具隐藏后，人工审批仍能显示完整命令、响应按键并关闭。
# 设计：通过真实审批键盘交互拒绝子任务命令，确认只有审批卡显示该命令。
async def test_subagent_manual_approval_still_interactive() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._client = AsyncMock()
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            app._handle_event(dict(type="subagent.started", run_id="child", description="清理"))
            command = "echo begin\n" * 20 + "rm x"
            tool = dict(run_id="child", tool_use_id="x", tool_name="bash", params={"command": command})
            app._handle_event(dict(type="tool.call_started", **tool))
            app._handle_event(dict(type="permission.requested", **tool))
            await pilot.pause()
            assert not app.query(ToolCallBlock)
            row = app.query_one("PermissionBlock.pending Static")
            assert "$ " + command in row.render().plain
            await pilot.press("n")
            app._client.send_command.assert_awaited_once_with(
                "permission.respond", {"tool_use_id": "x", "decision": "deny_once"}
            )
            app._handle_event(dict(type="permission.denied", run_id="child", tool_use_id="x",
                                   decision="deny_once"))
            await pilot.pause()
            assert not app.query("PermissionSelect")
            summary = row.render().plain
            assert "已拒绝" in summary and "\n" not in summary and "echo begin" not in summary
            app._handle_event(dict(type="permission.requested", run_id="child", tool_use_id="write",
                                   tool_name="write_file", param_preview="path='report.txt'",
                                   params={"path": "report.txt", "content": "覆盖正文"}))
            await pilot.pause()
            pending = app.query_one("PermissionBlock.pending Static")
            assert "覆盖正文" in pending.render().plain
            app._handle_event(dict(type="permission.denied", run_id="child", tool_use_id="write",
                                   decision="deny_once"))
            assert "覆盖正文" not in pending.render().plain


# 功能：长描述只占一行，窗口变窄时也能看清运行和失败状态。
# 设计：缩小真实窗口并回放失败事件，确认重复的父工具错误不会泄露子任务结果。
async def test_subagent_status_fits_narrow_terminal() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test() as pilot:
            app._handle_event(dict(type="subagent.started", run_id="c", description="核对结果" * 20))
            await pilot.resize_terminal(40, 14)
            await pilot.pause()
            row = app.query_one(".log-line")
            assert row.size.height == 1 and "智能体运行中" in row.render().plain
            app._handle_event(dict(type="subagent.finished", run_id="c", status="failed"))
            for error in ("tool_error", "timeout"):
                app._handle_event(dict(type="tool.call_failed", tool_name="spawn_agent",
                                       run_id="main", error_class=error, error_message="内部正文"))
            await pilot.pause()
            assert list(app.query(".log-line")) == [row]
            assert row.size.height == 1 and "失败" in row.render().plain
            app._handle_event(dict(type="tool.call_failed", tool_name="spawn_agent",
                                   run_id="main", error_class="schema_error"))
            await pilot.pause()
            assert "启动子智能体失败" in list(app.query(".log-line"))[-1].render().plain


# 功能：主任务和子任务受阻时分别显示黄色受阻状态
# 设计：直接投递两类结束事件，防止受阻被显示为已完成或执行失败
def test_blocked_run_and_subagent_show_blocked() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = appended.append  # type: ignore[method-assign]
    for event in ("subagent.finished", "run.finished"):
        app._handle_event({"type": event, "run_id": "r", "status": "blocked", "steps": 2})
    assert len(appended) == 2
    for block in appended:
        line = _content(block)
        assert "受阻" in line.plain
        assert str(line.get_style_at_offset(app.console, line.plain.index("受阻"))) == "#e5c07b"


# 功能：验证任务失败时保留原因并显示红色失败提示
# 设计：与 success 对称，检查颜色标记差异
def test_run_finished_failed_shows_red() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "failed",
        "steps": 1, "reason": "llm_error", "ts": "t"
    })

    rendered = _content(appended[0])
    assert "失败" in rendered.plain and "llm_error" in rendered.plain
    assert rendered.style == "#F08080"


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


# 功能：验证 note_save 成功完成时工具块摘要显示已记住
# 设计：直接操作 ToolCallBlock，覆盖 note_save 的特殊低噪声展示策略
def test_note_save_tool_block_shows_remembered() -> None:
    block = ToolCallBlock("note_save", {"content": "Python 3.12"})
    block.set_result("saved", 3)
    assert block._summary().plain == "▸ 已记住"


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
    assert not area.border_title
    assert str(_content(appended[0])) == "❯ hello"


# 功能：本地输入的长问题只显示一次，其他来源的目标照常显示。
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
            assert app.query_one(".user-turn").render().plain == "❯ " + question
            headers = [widget.render().plain for widget in app.query(".run-header")]
            assert "其他任务" in headers[0]
            assert len(headers) == 2
            assert question[:96] in headers[1]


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
            assert prompt.disabled and "断开" in app.query_one("#state").render().plain


# 功能：验证未知事件类型不抛异常也不追加任何 widget
# 设计：发送 type 为 unknown 的事件，断言 appended 为空
def test_unknown_event_silently_ignored() -> None:
    app = MiniTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "some.unknown.type", "run_id": "r", "ts": "t"})
    assert appended == []


# 功能：详细模式中，推理、正文和多步工具调用共用一行用量，结算时替换估算值。
# 设计：交错投递快照和正文，核对输入缓存、当前窗口占比、累计输出以及真实挂载位置。
async def test_live_usage_reuses_one_line_across_steps() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 18)) as pilot:
            await pilot.press("ctrl+o")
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
            assert "out ≈10" in line.render().plain and "ctx ≈21.00%" in line.render().plain
            app._handle_event({"type": "llm.token", "run_id": "r", "token": "Hello"})
            app._handle_event({**progress, "estimated_output_tokens": 30})
            app._handle_event({"type": "llm.token", "run_id": "r", "token": " world"})
            assert "out ≈30" in line.render().plain and "ctx ≈23.00%" in line.render().plain
            await pilot.pause()
            assert app.query_one(LLMStreamBlock).render().plain == "Hello world"
            app._handle_event(dict(type="llm.usage", output_tokens=25, context_pct=0.2, **counts))
            assert "≈" not in line.render().plain
            assert "in 200" in line.render().plain and "out 25" in line.render().plain
            assert "cache 80" in line.render().plain and "ctx 22.50%" in line.render().plain

            app._handle_event({"type": "step.started", "run_id": "r", "step": 2})
            app._handle_event({**progress, "input_tokens": 300, "estimated_output_tokens": 2})
            assert "out ≈27" in line.render().plain and "ctx ≈40.20%" in line.render().plain
            app._handle_event({**counts, "type": "llm.usage", "input_tokens": 300,
                               "output_tokens": 3, "context_pct": 0.4})
            app._handle_event({"type": "run.finished", "run_id": "r", "status": "success"})
            await pilot.pause()
            assert "in 600" in line.render().plain and "out 28" in line.render().plain
            assert "cache 160" in line.render().plain and "ctx 40.30%" in line.render().plain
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
            assert "out ≈2" in line.render().plain
            app._handle_event({**token, "replace": True, "token": "好"})
            assert "out ≈1" in line.render().plain
            usage = dict(type="llm.usage", run_id="r", input_tokens=200, output_tokens=4,
                         context_pct=0.1)
            app._handle_event(usage)
            assert "out 4" in line.render().plain and "ctx 10.00%" in line.render().plain
            settled = line.render().plain
            app._handle_event({"type": "subagent.started", "run_id": "child"})
            app._handle_event({**token, "run_id": "child"})
            app._handle_event({**usage, "type": "llm.progress", "run_id": "child",
                               "estimated_output_tokens": 100, "context_window": 1000})
            app._handle_event({**usage, "run_id": "child", "output_tokens": 100})
            assert line.render().plain == settled
            app._handle_event({**usage, "run_id": "other", "output_tokens": 99})
            assert "out 99" in line.render().plain
            app._handle_event(usage)
            assert "out 8" in line.render().plain
            app._handle_event({"type": "context.compacted", "run_id": "r"})
            assert not line.display
            app._handle_event(token)
            assert "ctx" not in line.render().plain and "out ≈10" in line.render().plain


# 功能：另一个任务启动或压缩时，保留当前任务的流式用量，当前任务压缩后再隐藏。
# 设计：交错注入两个任务的快照和压缩事件，覆盖正文不会重新绘制用量的时间段。
async def test_other_run_does_not_clear_live_usage() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test():
            line = app.query_one("#usage")
            app._handle_event(dict(type="llm.usage", run_id="a", input_tokens=100, output_tokens=5))
            app._handle_event(dict(type="llm.progress", run_id="b", input_tokens=200,
                                   estimated_output_tokens=7, context_window=1000))
            app._handle_event(dict(type="context.compacted", run_id="a"))
            app._handle_event(dict(type="llm.token", run_id="b", token="正文"))
            assert line.display and "out ≈7" in line.render().plain
            app._handle_event(dict(type="run.started", run_id="c"))
            assert line.display and "out ≈7" in line.render().plain
            app._handle_event(dict(type="context.compacted", run_id="b"))
            assert not line.display


# 功能：手动压缩只隐藏本会话最后一个任务的用量。
# 设计：让其他会话在本轮结束后结算，验证压缩不会清除其他任务的读数。
async def test_manual_compaction_only_clears_current_session_usage() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    app._session_id = "chat"
    app._client = AsyncMock()
    app._client.send_command.return_value = {}
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test():
            line = app.query_one("#usage")
            for run_id in ("local", "other"):
                app._handle_event(dict(type="llm.usage", run_id=run_id, input_tokens=50, output_tokens=3))
                app._handle_event(dict(type="run.finished", run_id=run_id, status="success"))
                if run_id == "local":
                    app._handle_event(dict(type="session.waiting_for_input", session_id="chat",
                                           last_run_id=run_id))
                assert line.display
                await app._do_compact()
                assert line.display == (run_id == "other")


# 功能：小终端中，首次显示用量和正文增高时跟随末行，手动上翻后不抢回滚动位置。
# 设计：等待 scroll_end 所在的刷新回调执行，再检查密集分片和异步汇报到达后的滚动位置。
async def test_usage_and_stream_keep_latest_line_visible() -> None:
    app = MiniTuiApp("127.0.0.1", 0)
    with patch.object(app, "_socket_loop", AsyncMock()):
        async with app.run_test(size=(80, 13)) as pilot:
            log = app.query_one("#log-view")
            app._handle_event({"type": "step.started", "run_id": "r", "step": 1})
            await pilot.pause()
            assert log.is_vertical_scroll_end
            app._handle_event({"type": "llm.progress", "run_id": "r", "input_tokens": 100,
                               "estimated_output_tokens": 1, "context_window": 1000})
            await pilot.pause()
            assert log.is_vertical_scroll_end
            token = {"type": "llm.token", "run_id": "r", "token": "new line\n" * 10}
            app._handle_event(token)
            await pilot.pause()
            await pilot.pause()
            assert log.is_vertical_scroll_end
            for _ in range(10):
                app._handle_event(token)
            await pilot.pause()
            assert log.is_vertical_scroll_end
            await pilot.resize_terminal(40, 12)
            await pilot.pause()
            assert log.is_vertical_scroll_end
            log.scroll_home(animate=False)
            await pilot.pause()
            app._handle_event(token)
            await pilot.pause()
            assert log.scroll_y == 0
            app._handle_event({"type": "run.progress", "run_id": "r", "message": "正在检查文件。"})
            app._handle_event({"type": "log.line", "level": "INFO", "message": "日志"})
            await pilot.pause()
            assert log.scroll_y == 0
