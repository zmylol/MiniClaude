from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.css.styles import Styles
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Label, Static, TextArea

from mini_claude.core.config import MiniConfig
from mini_claude.core.skills.loader import SkillLoader
from mini_claude.core.transport.socket_client import IpcError, SocketClient

log = logging.getLogger(__name__)

ACCENT = "#E8A278"
MUTED = "#929292"
TEXT = "#E5E5E5"
SUCCESS = "#8EC07C"
WARNING = "#E5C07B"
ERROR = "#F08080"


# 顶栏显示客户端所在目录和当前分支，未安装 Git 或游离 HEAD 时只显示目录。
def _project_title() -> Text:
    cwd = Path.cwd()
    title = Text(cwd.name or str(cwd), no_wrap=True, overflow="ellipsis")
    try:
        branch = subprocess.run(
            ["git", "branch", "--show-current"], capture_output=True, timeout=1, text=True
        )
    except (OSError, subprocess.TimeoutExpired):
        return title
    if branch.returncode == 0 and branch.stdout.strip():
        title.append("  ·  " + branch.stdout.strip())
    return title


# 已知 Claude 型号在页脚显示系列名，其他模型沿用原名。
def _model_label(model: str) -> Text:
    for family in ("sonnet", "opus", "haiku"):
        if model.startswith("claude-") and family in model.split("-"):
            model = family.title()
            break
    return Text(model, no_wrap=True, overflow="ellipsis")


# 截断过长的摘要。
def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


# 工具开始事件早于参数校验，只有合法的任务列表才显示数量。
def _worker_summary(params: dict[str, Any]) -> str:
    tasks = params.get("tasks")
    return f"{len(tasks)} 个并行任务" if isinstance(tasks, list) else "run_workers"


# 保留命令的换行和缩进，让终端控制符和不可见字符以转义文本出现。
def _approval_text(value: str) -> str:
    return "".join(c if c.isprintable() or c in "\n\t" else repr(c)[1:-1] for c in value)


class LLMStreamBlock(Static):
    """在同一个 Static widget 中累积 LLM 流式 token。"""

    DEFAULT_CSS = "LLMStreamBlock { width: 1fr; color: #E5E5E5; }"

    # 初始化为空文本块
    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._text = ""
        self._finalized = False

    # 追加流式文本，重试改写回答时替换先前的内容。
    def append_token(self, token: str, *, replace: bool = False) -> None:
        if self._finalized:
            return
        self._text = token if replace else self._text + token
        self.update(self._text)

    # 将累积文本渲染为 Markdown，供流式块结束后显示
    def finalize_markdown(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._text.strip():
            self.update(Markdown(self._text, code_theme="monokai"))


class SubagentStatus(Static):
    DEFAULT_CSS = "SubagentStatus { height: 1; }"

    # 每个子任务只挂载一行，回放时也能直接显示终态。
    def __init__(self, description: str, status: str = "running", *, started_at: str = "") -> None:
        self._line = Text()
        super().__init__(self._line, classes="log-line")
        self._description = " ".join(description.split())
        self._started_at = started_at
        self._received_at = time.monotonic()
        self._status = status
        self._elapsed = ""
        self._redraw()

    # 优先按事件时间计算完整耗时，旧记录缺少时间戳时才用接收间隔。
    def finish(self, status: str, finished_at: str = "") -> None:
        self._status = status
        if status != "disconnected":
            try:
                start = datetime.fromisoformat(self._started_at)
                elapsed = (datetime.fromisoformat(finished_at) - start).total_seconds()
            except (ValueError, TypeError):
                elapsed = time.monotonic() - self._received_at
            self._elapsed = f"  {elapsed:.1f}s"
        self._redraw()

    # 终端变窄时只截短任务描述，给状态和耗时留出空间。
    def on_resize(self) -> None:
        self._redraw()

    # 任务描述由模型提供，按纯文本显示。
    def _redraw(self) -> None:
        mark, label, color = {
            "running": ("● ", "运行中", ACCENT), "success": ("✓ ", "已完成", SUCCESS),
            "blocked": ("⚠ ", "受阻", WARNING), "disconnected": ("· ", "连接已断开", MUTED),
        }.get(self._status, ("✗ ", "失败", ERROR))
        name = Text(self._description)
        suffix = (" 智能体" if name else "子智能体") + label
        available = (self.size.width or 72) - Text(mark + suffix + self._elapsed).cell_len
        name.truncate(max(3, available), overflow="ellipsis")
        self._line.plain = ""
        self._line.append(mark, color).append(name).append(suffix, color)
        self._line.append(self._elapsed, MUTED)
        if self.is_mounted:
            self.update(self._line)


class ToolCallBlock(Widget):
    """可折叠的工具调用块：折叠时显示摘要，点击后展开完整 params 和 output。"""

    DEFAULT_CSS = """
    ToolCallBlock { height: auto; padding: 0 2 0 4; color: #929292; }
    ToolCallBlock > .summary { height: 1; }
    ToolCallBlock > .summary:hover { color: #E5E5E5; }
    ToolCallBlock > .detail { display: none; padding: 0 0 0 2; }
    ToolCallBlock.expanded > .detail { display: block; }
    """

    _TARGETS = {
        "read_file": ("Read", "path"),
        "write_file": ("Write", "path"),
        "list_dir": ("List", "path"),
        "bash": ("Bash", "command"),
        "read_window": ("Window", "app"),
    }

    # 初始化工具调用信息
    def __init__(self, tool_name: str, params: dict[str, Any]) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._params = params
        self._output = ""
        self._elapsed_ms = 0
        self._is_error = False
        self._finished = False
        self._model_approved = False

    # 详情初始隐藏，首次展开时再渲染
    def compose(self) -> ComposeResult:
        yield Static(self._summary(), classes="summary")
        yield Static("", classes="detail")
        if self._tool_name == "bash":
            yield Static("", classes="tool-meta")

    # 仅预览已知工具的操作目标，输出和其余参数留在详情中。
    def _summary(self) -> Text:
        arrow = "▾ " if self.has_class("expanded") else "▸ "
        if self._tool_name == "note_save" and self._finished and not self._is_error:
            return Text.assemble(arrow, ("已记住", SUCCESS))

        line = Text(arrow, no_wrap=True, overflow="ellipsis")
        if not self._finished:
            line.append("执行中  ", ACCENT)
        elif self._is_error:
            line.append("失败  ", ERROR)
        elif self._tool_name == "run_workers":
            line.append("已完成  ", SUCCESS)
        if self._model_approved:
            line.append("模型已批准  ", MUTED)
        label, key = self._TARGETS.get(self._tool_name, (self._tool_name, ""))
        if self._tool_name == "run_workers":
            label = _worker_summary(self._params)
        line.append(label, f"bold {TEXT}")
        if key:
            target = self._params.get(key, "." if self._tool_name == "list_dir" else "")
            if isinstance(target, str) and target:
                line.append(" " * max(2, 7 - len(label)) + " ↵ ".join(target.splitlines()))
        return line

    # 刷新摘要与已展开的详情，参数和结果均按纯文本显示
    def _refresh_tool(self) -> None:
        self.query_one(".summary", Static).update(self._summary())
        if not self.has_class("expanded"):
            return
        params = "参数\n" + json.dumps(self._params, ensure_ascii=False, indent=2)
        detail = Text()
        if self._finished:
            detail.append("└─ " + self._output.rstrip("\n"), ERROR if self._is_error else MUTED)
            params = f"耗时 {self._elapsed_ms}ms\n" + params
        if self._tool_name == "bash" and self._finished:
            self.query_one(".tool-meta", Static).update(Text(params))
        else:
            detail.append(("\n" if self._finished else "") + params)
        self.query_one(".detail", Static).update(detail)

    # 在原工具行标记模型审批，回放时尚未挂载的组件由 compose 读取状态。
    def mark_model_approved(self) -> None:
        self._model_approved = True
        if self.children:
            self._refresh_tool()

    # 工具调用完成时刷新已挂载的组件，保留当前折叠状态
    def set_result(self, output: str, elapsed_ms: int, *, is_error: bool = False) -> None:
        self._output = output
        self._elapsed_ms = elapsed_ms
        self._is_error = is_error
        self._finished = True
        if self.children:
            self._refresh_tool()

    # 只在点击摘要时切换折叠，展开末行工具时将详情滚入视口
    def on_click(self, event: events.Click) -> None:
        if not self.query_one(".summary").region.contains_point(event.screen_offset):
            return
        self.toggle_class("expanded")
        self._refresh_tool()
        if self.has_class("expanded"):
            self.call_after_refresh(self.scroll_visible, animate=False)


class PermissionSelect(Static):
    """内联权限选择控件：挂载在日志流中，键盘焦点无需 ModalScreen。"""

    can_focus = True

    DEFAULT_CSS = """
    PermissionSelect {
        height: auto;
        padding: 0 2;
        color: #E5E5E5;
    }
    """

    _OPTIONS = {
        "allow_once": ("允许本次操作", "y1"),
        "allow_session": ("本会话允许此范围", "s5"),
        "always_allow": ("此工作区允许此范围", "a2"),
        "deny_once": ("拒绝本次操作", "n3"),
        "always_deny": ("所有会话拒绝此工具", "d4"),
    }

    # 用户作出权限决策时发布，携带工具 ID 和决策字符串
    class Decided(Message):
        # 初始化决策消息，存储控件引用、工具 ID 和决策
        def __init__(self, widget: PermissionSelect, tool_use_id: str, decision: str) -> None:
            self.widget = widget
            self.tool_use_id = tool_use_id
            self.decision = decision
            super().__init__()

    # 仅为核心提供的选项生成快捷键，旧事件保留原来的四种选择。
    def __init__(self, tool_use_id: str, choices: list[str] | None = None) -> None:
        super().__init__("")
        self._tool_use_id = tool_use_id
        self._choices = choices or ["allow_once", "always_allow", "deny_once", "always_deny"]
        self._keys = {k: d for d in self._choices for k in self._OPTIONS[d][1]}
        self._legacy = not choices
        self._cursor = 0
        self.waiting = False

    # 挂载后立即交给键盘操作。
    def on_mount(self) -> None:
        self.update(self._render_ui())
        self.focus()
        log.debug(
            "PermissionSelect.on_mount  can_focus=%s  focused_after=%r",
            self.can_focus,
            self.app.focused,
        )
        self.app.call_after_refresh(self._log_deferred_focus)

    # 在下一帧记录焦点是否真正转移到本控件
    def _log_deferred_focus(self) -> None:
        log.debug(
            "PermissionSelect.deferred_focus  app.focused=%r  has_focus=%s  focusable=%s",
            self.app.focused,
            self.has_focus,
            self.focusable,
        )

    # 焦点到达时记录，用于确认 focus() 是否真正生效
    def on_focus(self, event: events.Focus) -> None:
        log.debug(
            "PermissionSelect.on_focus  has_focus=%s  app.focused=%r",
            self.has_focus, self.app.focused
        )

    # 焦点离开时记录，用于追踪是否被其他控件抢走焦点
    def on_blur(self, event: events.Blur) -> None:
        log.debug("PermissionSelect.on_blur  app.focused=%r", self.app.focused)

    # 生成带光标高亮的选项列表文本
    def _render_ui(self) -> str:
        lines: list[str] = []
        for i, decision in enumerate(self._choices):
            label, keys = self._OPTIONS[decision]
            if self._legacy and decision == "always_allow":
                label = "始终允许此工具"
            key_hint = " / ".join(keys)
            if i == self._cursor:
                lines.append(f"[bold {ACCENT}]❯ {label}[/]  [{MUTED}]{key_hint}[/]")
            else:
                lines.append(f"  {label}  [{MUTED}]{key_hint}[/]")
        lines.append(f"[{MUTED}]  ↑↓ 选择  Enter 确认  PgUp/Dn 翻页[/]")
        return "\n".join(lines)

    # 方向键导航；快捷键直接选择；enter 确认光标位置
    def on_key(self, event: events.Key) -> None:
        log.debug("PermissionSelect.on_key  key=%r  char=%r", event.key, event.character)
        if self.waiting:
            return
        key = event.key
        if key in ("pageup", "pagedown"):
            event.stop()
            block = self.app.query_one("PermissionBlock.pending", PermissionBlock)
            if key == "pageup":
                block.scroll_page_up(animate=False)
            else:
                block.scroll_page_down(animate=False)
        elif key in ("up", "k"):
            event.stop()
            self._cursor = (self._cursor - 1) % len(self._choices)
            self.update(self._render_ui())
        elif key in ("down", "j"):
            event.stop()
            self._cursor = (self._cursor + 1) % len(self._choices)
            self.update(self._render_ui())
        elif key == "enter":
            event.stop()
            self._pick(self._choices[self._cursor])
        else:
            decision = self._keys.get(key)
            if decision is not None:
                event.stop()
                self._pick(decision)

    # 发布决策消息，由宿主 App 负责 IPC 回复和控件清理
    def _pick(self, decision: str) -> None:
        log.debug("PermissionSelect._pick  decision=%s", decision)
        self.waiting = True
        self.update("等待核心确认…")
        self.post_message(self.Decided(self, self._tool_use_id, decision))


class PermissionBlock(VerticalScroll, can_focus=False):
    """待审批时可翻页，决定后在日志里留下单行摘要。"""

    _LABEL_MAP: dict[str, str] = {
        "allow_once":   "已允许本次操作",
        "allow_session": "已在本会话允许",
        "always_allow": "已始终允许此工具",
        "deny_once":    "已拒绝本次操作",
        "always_deny":  "已始终拒绝此工具",
        "timeout":      "审批超时",
        "cancelled":    "审批已取消",
    }
    LABEL_MAP = _LABEL_MAP

    # 子类提交消息：用户作出权限决策时发布
    class Resolved(Message):
        def __init__(self, block: PermissionBlock, decision: str) -> None:
            self.block = block
            self.decision = decision
            super().__init__()

    # 初始化审批块，记录工具 ID、名称和参数预览
    def __init__(
        self, tool_use_id: str, tool_name: str, param_preview: str,
        choices: list[str] | None = None, details: str = "", *, external: bool = False,
    ) -> None:
        self._tool_use_id = tool_use_id
        self._tool_name = _approval_text(tool_name)
        self._param_preview = _approval_text(param_preview)
        self.choices = choices
        self.external = external
        self._details = _approval_text(details)
        self._resolved = False
        self._line = Static()
        super().__init__(self._line, classes="log-line pending")

    # 保留聊天焦点时，只显示进入审批的提示，不启用单键授权。
    def show_request(self, active: bool) -> None:
        self.display = True
        heading = "需要确认" if active else "Ctrl+G 处理审批"
        self._line.update(self._approval_line(heading, f"bold {WARNING}"))

    # 把工具名称和审批目标按原文展示，保留窗口标题中的括号和标记。
    def _approval_line(self, heading: str, style: str) -> Text:
        line = Text.assemble((heading, style), ("  " + self._tool_name, "bold"))
        if self._details and not self._resolved:
            line.append("\n" + self._details + "\n")
        if self._param_preview:
            line.append("  " + self._param_preview)
        return line

    # 将块收缩为单行摘要并发布 Resolved 消息
    def _resolve(self, decision: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        allowed = decision in ("allow_once", "allow_session", "always_allow")
        self.remove_class("pending")
        heading = "✓ " if allowed else "✗ "
        label = self._LABEL_MAP.get(decision, decision)
        if decision == "always_allow" and self.choices:
            label = "已在此工作区允许"
        self.scroll_home(force=True, animate=False)
        self._line.update(self._approval_line(heading + label, SUCCESS if allowed else ERROR))
        self.post_message(self.Resolved(self, decision))


class SlashCompleteWidget(Static):
    """斜杠命令自动补全弹出框：输入 / 时显示可用 skill 列表并支持键盘筛选与选择。"""

    can_focus = False

    DEFAULT_CSS = """
    SlashCompleteWidget {
        height: auto;
        padding: 0 1;
        margin: 0 2;
        background: #202020;
        color: #929292;
    }
    """

    # 用户选中某条命令时发布
    class Selected(Message):
        # 初始化，携带被选中的 skill 名称
        def __init__(self, skill_name: str) -> None:
            self.skill_name = skill_name
            super().__init__()

    # 初始化，接收全量 (name, description) 列表
    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__("")
        self._all_items = items
        self._filtered: list[tuple[str, str]] = list(items)
        self._cursor = 0

    # 根据查询字符串筛选列表，重置光标并重新渲染
    def set_query(self, query: str) -> None:
        q = query.lower()
        self._filtered = [(n, d) for n, d in self._all_items if not q or q in n.lower()]
        self._cursor = min(self._cursor, max(0, len(self._filtered) - 1))
        if self.is_attached:
            self._redraw()

    # 向上移动光标并重新渲染
    def move_up(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor - 1) % len(self._filtered)
            self._redraw()

    # 向下移动光标并重新渲染
    def move_down(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor + 1) % len(self._filtered)
            self._redraw()

    # 选中当前光标项并发布 Selected 消息
    def select_current(self) -> None:
        if self._filtered:
            self.post_message(self.Selected(self._filtered[self._cursor][0]))

    # 返回当前是否有可选项
    def has_selection(self) -> bool:
        return len(self._filtered) > 0

    # 初次挂载时按可用行数绘制。
    def on_mount(self) -> None:
        self._redraw()

    # 每个候选只占一行，始终给输入区和状态栏留出空间。
    def _redraw(self) -> None:
        if not self._filtered:
            self.update(Text("  没有匹配的命令"))
            return
        width, height = self.app.size
        count = max(1, min(5, height - 10))
        start = max(0, min(self._cursor - count // 2, len(self._filtered) - count))
        menu = Text()
        for i in range(start, min(start + count, len(self._filtered))):
            name, desc = self._filtered[i]
            selected = i == self._cursor
            row = Text("❯ " if selected else "  ", style=ACCENT if selected else TEXT)
            row.append("/" + name, "bold" if selected else "")
            if width >= 50 and desc:
                row.append("  " + desc, MUTED)
            row.truncate(max(1, width - 6), overflow="ellipsis")
            menu.append(row).append("\n")
        self.update(menu.append("  ↑↓ 选择  Tab 补全  Esc 关闭"))


class ChatTextArea(TextArea):
    """支持 Enter 提交、Cmd/Shift/Alt+Enter 换行的多行聊天输入框。"""

    DEFAULT_CSS = """
    ChatTextArea, ChatTextArea:focus {
        height: auto;
        min-height: 1;
        max-height: 40vh;
        border: none;
        background: #171717;
        color: #E5E5E5;
        padding: 0;
        scrollbar-size-vertical: 1;
    }
    """

    # 子类自定义的提交消息，供宿主 App 监听
    class Submitted(Message):
        def __init__(self, area: ChatTextArea) -> None:
            self.text_area = area
            self.value = area.text
            super().__init__()

    # 输入内容以 / 开头且无空格时发布，query 为 / 之后的字符串（可为空串）；None 表示收起弹窗
    class SlashChanged(Message):
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    # 文本变化时检测 / 前缀，通知宿主 App 更新自动补全弹窗
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        self.app.query_one("#help").set_class(text == "?", "open")
        if text.startswith("/") and " " not in text:
            self.post_message(ChatTextArea.SlashChanged(query=text[1:]))
        else:
            self.post_message(ChatTextArea.SlashChanged(query=None))

    # Enter 提交；↑↓/Tab/Esc 路由到自动补全弹窗；Cmd/Shift/Alt+Enter 插入换行；其余键交回 TextArea
    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        if key in ("escape", "enter") and self.text == "?":
            event.stop()
            event.prevent_default()
            self.text = ""
            return

        popup: SlashCompleteWidget | None = None
        try:
            popup = self.app.query_one(SlashCompleteWidget)
        except NoMatches:
            popup = None

        if key == "enter":
            event.stop()
            event.prevent_default()
            if popup is not None and popup.has_selection():
                popup.select_current()
                return
            if self.text.strip():
                self.post_message(self.Submitted(self))
            return
        if key in ("alt+enter", "shift+enter", "ctrl+j", "super+enter"):
            event.stop()
            event.prevent_default()
            if not self.read_only:
                self.insert("\n")
            return
        if popup is not None:
            if key == "up":
                event.stop()
                event.prevent_default()
                popup.move_up()
                return
            elif key == "down":
                event.stop()
                event.prevent_default()
                popup.move_down()
                return
            elif key == "tab":
                event.stop()
                event.prevent_default()
                popup.select_current()
                return
            elif key == "escape":
                event.stop()
                event.prevent_default()
                self.post_message(ChatTextArea.SlashChanged(query=None))
                return
        await super()._on_key(event)


@dataclass
class _RunUsage:
    started_at: str = ""
    tools: int = 0
    command: str = ""
    inputs: int = 0
    outputs: int = 0
    cache_reads: int = 0
    window: int = 0
    context_pct: float | None = None


class Transcript(VerticalScroll):
    """窗口调整前停在末行时，正文重新换行后仍显示最新消息。"""

    follow_resize = False

    # Textual 在容器收到 Resize 前已完成重排，可以按新高度定位滚动条。
    def on_resize(self) -> None:
        if self.follow_resize:
            self.follow_resize = False
            self.scroll_end(animate=False)


class MiniTuiApp(App[None]):
    """MiniClaude TUI：终端滚屏风格，实时展示 agent 执行过程。"""

    TITLE = "MiniClaude"
    BINDINGS = [
        Binding("ctrl+q", "quit", "退出"),
        Binding("ctrl+o", "details", "执行详情", priority=True),
        Binding("ctrl+g", "approval", "处理审批", priority=True),
    ]
    CSS = """
    Screen { background: #171717; color: #E5E5E5; }
    #header, #composer, #footer { margin: 0 2; }
    #header { height: 2; border-bottom: solid #494949; }
    #brand { width: 1fr; height: 1; color: #E8A278; text-style: bold; }
    #project { max-width: 55%; height: 1; color: #929292; }
    #log-view {
        height: 1fr;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 1;
        scrollbar-background: #171717;
        scrollbar-color: #494949;
    }
    #banner, .user-turn, .run-header { padding: 1 2 0 2; }
    .reply { height: auto; margin: 1 2; }
    .reply Label, #chevron { width: 2; color: #E8A278; }
    .diagnostic, .tool-meta, #details, #help { display: none; }
    Screen.details .diagnostic, Screen.details #details, #help.open { display: block; }
    Screen.details ToolCallBlock.expanded > .tool-meta { display: block; padding-left: 2; }
    #details { height: auto; padding: 0 2; color: #929292; }
    #usage, #connection { height: 1; }
    .diagnostic, .run-progress { color: #929292; padding: 0 2 0 4; }
    .run-ok, .run-blocked, .run-err { padding: 0 2 0 4; margin: 1 0; color: #929292; }
    .log-line { padding: 0 2; }
    PermissionBlock { height: 1; overflow: hidden; color: #929292; }
    PermissionBlock.pending {
        dock: bottom;
        height: auto;
        max-height: 100%;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        color: #E5E5E5;
    }
    #help { padding: 0 2; color: #929292; }
    #composer {
        height: auto;
        border-top: solid #555555;
        border-bottom: solid #555555;
    }
    #prompt .text-area--cursor { background: #E8A278; color: #171717; }
    #prompt .text-area--cursor-line { background: #171717; }
    #prompt .text-area--placeholder { color: #929292; }
    #prompt .text-area--selection { background: #62402E; }
    #footer { height: 1; color: #929292; }
    #model { height: 1; max-width: 30%; }
    #context { height: 1; width: auto; }
    #hints { height: 1; }
    #spacer { width: 1fr; height: 1; }
    #state { height: 1; }
    Screen.approval #composer, Screen.approval #footer, Screen.approval #details,
    Screen.approval #help, Screen.approval SlashCompleteWidget { display: none; }
    """
    # Textual 0.75 不识别这两个样式属性，旧版由 Rich 处理单行截断。
    if hasattr(Styles(), "text_wrap") and hasattr(Styles(), "text_overflow"):
        CSS += """
        #project, #model, #usage, #connection, ToolCallBlock > .summary {
            text-wrap: nowrap;
            text-overflow: ellipsis;
        }
        """

    _BANNER = (
        "[bold]今天想做点什么？[/]\n\n"
        f"[{MUTED}]Enter 发送  ·  Ctrl+J 换行  ·  / 命令[/]"
    )

    # 初始化连接参数和 TUI 内部状态
    def __init__(
        self, host: str, port: int, replay_run_id: str | None = None, *, model: str = ""
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._client: SocketClient | None = None
        self._llm_blocks: dict[str, LLMStreamBlock] = {}
        self._pending_tool_blocks: dict[str, ToolCallBlock] = {}
        self._pending_permission_blocks: dict[str, PermissionBlock] = {}
        self._session_id: str | None = None
        self._last_session_run_id: str | None = None
        self._busy = False
        self._pending_goal: str | None = None
        self._model = Label(_model_label(model), id="model")
        self._separator = Label("  ·  ", id="separator")
        self._context_label = Label("", id="context")
        self._usage_line = Static(id="usage", classes="usage")
        self._clear_usage()
        self._usage_run_id: str | None = None
        self._usage_by_run: dict[str, _RunUsage] = defaultdict(_RunUsage)
        self._slash_items: list[tuple[str, str]] = []
        self._subagents: dict[str, SubagentStatus] = {}

    # 固定项目名称、输入区和状态栏，只有对话正文参与滚动。
    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Label("✳ MiniClaude", id="brand")
            yield Label(_project_title(), id="project")
        with Transcript(id="log-view"):
            yield Static(self._BANNER, id="banner")
        with Vertical(id="details"):
            yield self._usage_line
            yield Static("", id="connection")
        yield Static(
            "Enter 发送    Ctrl+J 换行    / 命令\n"
            "Ctrl+O 执行详情    Ctrl+Q 退出\n"
            "点击工具行展开    Esc 关闭帮助",
            id="help",
        )
        with Horizontal(id="composer"):
            yield Label("❯", id="chevron")
            yield ChatTextArea(id="prompt", show_line_numbers=False)
        with Horizontal(id="footer"):
            yield self._model
            yield self._separator
            yield self._context_label
            yield Static(id="spacer")
            yield Label("/ 命令   ? 帮助", id="hints")
            yield Label("", id="state")

    # 窄屏优先保留连接状态和上下文。
    def on_resize(self, event: events.Resize) -> None:
        width, height = event.size
        transcript = self.query_one(Transcript)
        transcript.follow_resize = transcript.is_vertical_scroll_end
        self.query_one("#hints").display = width >= 68
        for popup in self.query(SlashCompleteWidget):
            self.call_after_refresh(popup._redraw)
        self._model.display = width >= 44
        self._separator.display = self._model.display and self._context_label.display
        self.query_one("#project").display = width >= 32
        banner = self.query_one("#banner", Static)
        if banner.display:
            banner.update(self._BANNER if width >= 44 and height >= 14 else "今天想做点什么？")

    # 在紧凑对话和带运行编号、步骤、日志及用量的详细视图之间切换。
    def action_details(self) -> None:
        self.screen.toggle_class("details")
        self._follow_log()

    # 连接前先禁用输入，避免未就绪时提交消息。
    def on_mount(self) -> None:
        self._slash_items = self._build_slash_items()
        self._update_header("connecting")
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")

    # 构建斜杠命令候选列表：内建命令 + 所有已注册 skill
    def _build_slash_items(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = [("compact", "压缩上下文")]
        try:
            loader = SkillLoader()
            for skill in loader.list_all_skills():
                desc = skill.description.splitlines()[0] if skill.description else ""
                if len(desc) > 60:
                    desc = desc[:57] + "..."
                items.append((skill.name, desc))
        except Exception:
            pass
        return items

    # 根据 / 前缀查询字符串挂载、更新或移除自动补全弹窗
    def on_chat_text_area_slash_changed(self, event: ChatTextArea.SlashChanged) -> None:
        query = event.query
        if query is None:
            try:
                self.query_one(SlashCompleteWidget).remove()
            except NoMatches:
                pass
            return
        try:
            popup = self.query_one(SlashCompleteWidget)
            popup.set_query(query)
        except NoMatches:
            popup = SlashCompleteWidget(self._slash_items)
            self.mount(popup, before="#composer")
            popup.set_query(query)

    # 用户选中自动补全项后将 /{name} 填入输入框并移除弹窗
    def on_slash_complete_widget_selected(self, event: SlashCompleteWidget.Selected) -> None:
        prompt = self._prompt()
        if prompt is not None:
            prompt.text = f"/{event.skill_name} "
            prompt.move_cursor(prompt.document.end)
        try:
            self.query_one(SlashCompleteWidget).remove()
        except NoMatches:
            pass

    # 记录按键焦点；当 PermissionSelect 失去焦点后作为兜底处理权限快捷键
    def on_key(self, event: events.Key) -> None:
        log.debug("App.on_key  key=%r  focused=%r", event.key, self.focused)
        if not self.screen.has_class("approval"):
            return
        try:
            select = self.query_one(PermissionSelect)
            if not select.has_focus:
                select.on_key(event)
        except NoMatches:
            pass

    # 退出前尽力关闭当前 session，失败也不阻塞 TUI 退出
    async def action_quit(self) -> None:
        if self._client is not None and self._session_id is not None:
            try:
                await self._client.send_command("session.close", {"session_id": self._session_id})
            except (IpcError, RuntimeError, OSError):
                self._append(Static(Text("关闭会话失败", WARNING)))
        self.exit()

    # 将输入框提交内容发送给当前 chat session；用 worker 发送，避免 await 阻塞 App 消息泵
    async def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        content = event.value.strip()
        if not content:
            return
        # 检测 /compact 指令
        if content == "/compact":
            event.text_area.text = ""
            if self._client is not None and self._session_id is not None and not self._busy:
                self.run_worker(self._do_compact(), name="compact", exclusive=False)
            return
        if self._client is None or self._session_id is None or self._busy:
            self._append(Static(Text("任务执行中或连接已断开", WARNING), classes="log-line"))
            return
        self._busy = True
        prompt = event.text_area
        prompt.text = ""
        prompt.disabled = True
        self._pending_goal = content
        turn = Text.assemble(("❯ ", ACCENT), (content, "bold"))
        self._append(Static(turn, classes="user-turn"))
        self._update_header("running")
        self.run_worker(self._do_send_message(content), name="send_message", exclusive=False)

    # 在 worker 中执行手动压缩命令，完成后显示结果横幅
    async def _do_compact(self) -> None:
        if self._client is None or self._session_id is None:
            return
        self._append(Static(Text("正在压缩上下文…", MUTED), classes="log-line"))
        try:
            result = await self._client.send_command(
                "session.compact",
                {"session_id": self._session_id, "focus": ""},
            )
            summary_tokens = result.get("summary_tokens", 0)
            saved_tokens = result.get("saved_tokens", 0)
            if self._usage_run_id == self._last_session_run_id:
                self._clear_usage()
            message = f"已压缩上下文  ·  摘要 {summary_tokens} tokens  ·  节省约 {saved_tokens}"
            self._append(Static(Text(message, MUTED), classes="log-line"))
        except (IpcError, RuntimeError, OSError) as e:
            self._append(Static(Text(f"压缩失败  {e}", ERROR), classes="log-line"))

    # 在 worker 中执行 IPC 发送，使 App 消息泵在 agent 运行期间仍能处理键盘/焦点等消息
    async def _do_send_message(self, content: str) -> None:
        if self._client is None:
            return
        try:
            await self._client.send_command(
                "session.send_message",
                {"session_id": self._session_id, "content": content},
            )
        except (IpcError, RuntimeError, OSError) as e:
            self._busy = False
            self._pending_goal = None
            self._update_header("ready")
            self._append(Static(Text(f"发送失败  {e}", ERROR), classes="log-line"))

    # 回复 RPC 只提交选择，最终结果由核心的批准或拒绝事件更新。
    async def on_permission_select_decided(self, msg: PermissionSelect.Decided) -> None:
        if msg.tool_use_id not in self._pending_permission_blocks:
            return
        try:
            if self._client is None:
                raise RuntimeError("连接已断开")
            result = await self._client.send_command(
                "permission.respond",
                {"tool_use_id": msg.tool_use_id, "decision": msg.decision},
            )
            if (
                isinstance(result, dict)
                and result.get("ok", True) is False
                and msg.tool_use_id in self._pending_permission_blocks
            ):
                self._finish_permission(msg.tool_use_id, "cancelled")
        except (IpcError, RuntimeError, OSError) as e:
            if msg.tool_use_id in self._pending_permission_blocks:
                msg.widget.waiting = False
                msg.widget.update(msg.widget._render_ui())
                self._append(Static(Text(f"审批发送失败  {e}", ERROR), classes="log-line"))

    # 并发请求依次展示，只有当前请求结束时才切换键盘焦点。
    def _finish_permission(self, tool_use_id: str, decision: str) -> None:
        block = self._pending_permission_blocks.pop(tool_use_id, None)
        if block is None:
            return
        active = block.display
        block.display = True
        block._resolve(decision)
        if not active:
            return
        self.query(PermissionSelect).remove()
        self.screen.remove_class("approval")
        if self._pending_permission_blocks:
            self._show_permission()
        else:
            prompt = self._prompt()
            if prompt is not None and not prompt.disabled:
                prompt.focus()
            self._follow_log()

    # 追加日志，后台汇报到达时保留用户上翻查看的位置。
    def _append(self, widget: Widget) -> None:
        log_view = self.query_one("#log-view", VerticalScroll)
        if widget.has_class("user-turn") or widget.has_class("run-header") or isinstance(
            widget, LLMStreamBlock
        ):
            log_view.query_one("#banner").display = False
        if isinstance(widget, LLMStreamBlock):
            widget = Horizontal(Label("●"), widget, classes="reply")
        log_view.mount(widget)
        background = widget.has_class("run-progress") or widget.has_class("diagnostic")
        if not background or log_view.is_vertical_scroll_end:
            log_view.scroll_end(animate=False)

    # 正文增高或用量行首次占位时，仅在用户停留于末行时跟随滚动。
    def _follow_log(self) -> None:
        if self.is_running:
            log_view = self.query_one("#log-view", VerticalScroll)
            if log_view.is_vertical_scroll_end:
                log_view.scroll_end(animate=False)

    # 聊天可编辑或请求来自其他会话时，等待用户主动切换到审批。
    def _show_permission(self, *, activate: bool = False) -> None:
        uid, block = next(iter(self._pending_permission_blocks.items()))
        prompt = self._prompt()
        if not activate and (block.external or (prompt is not None and not prompt.disabled)):
            block.show_request(False)
            if prompt is not None and not prompt.disabled:
                prompt.focus()
            return
        block.show_request(True)
        self.screen.add_class("approval")
        self.mount(PermissionSelect(uid, block.choices), before="#composer")

    # 只有队首请求可以接受键盘操作，重复切换不挂载第二组选项。
    def action_approval(self) -> None:
        if self._pending_permission_blocks and not self.screen.has_class("approval"):
            self._show_permission(activate=True)

    # 安全获取输入框，便于组件测试中未挂载时跳过 UI 操作
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one("#prompt", ChatTextArea)
        except Exception:
            return None

    # 详情和页脚共用同一份用量快照。
    def _clear_usage(self) -> None:
        self._usage_line.display = False
        self._context_label.display = self._separator.display = False

    # 只累计已结算的请求，流式快照覆盖本步估算，窗口占用只取最近一次请求。
    def _update_usage(self, event: dict[str, Any], text: str = "") -> None:
        run_id = event.get("run_id", "")
        total = self._usage_by_run[run_id]
        kind = event["type"]
        if kind == "llm.token" and total.window:
            return  # 新版核心已在进度快照中计入正文。

        cached = event.get("cache_read_input_tokens", 0)
        inputs = event.get("input_tokens", 0) + cached + event.get("cache_creation_input_tokens", 0)
        if kind == "llm.progress":
            total.window = event["context_window"]
            outputs = event["estimated_output_tokens"]
        elif kind == "llm.token":
            # 旧版核心和历史回放没有进度快照，按当前正文估算，兼容重试改写。
            outputs = (len(text.encode("utf-8")) + 3) // 4
        else:
            outputs = event["output_tokens"]

        pct = total.context_pct
        if total.window:
            pct = (inputs + outputs) / total.window
        elif kind == "llm.usage":
            pct = event.get("context_pct")
        inputs += total.inputs
        outputs += total.outputs
        cached += total.cache_reads
        if kind == "llm.usage":
            total.inputs, total.outputs, total.cache_reads = inputs, outputs, cached
            total.context_pct = pct

        approx = "" if kind == "llm.usage" else "≈"
        line = Text(
            f"tokens in {inputs:,} out {approx}{outputs:,}", no_wrap=True, overflow="ellipsis"
        )
        self._context_label.display = pct is not None
        self._separator.display = self._model.display and pct is not None
        if pct is not None:
            color = ERROR if pct >= 0.85 else WARNING if pct >= 0.70 else MUTED
            line.append(f"  ctx {approx}{pct:.2%}", color)
            self._context_label.update(Text(f"上下文 {approx}{pct:.0%}", style=color))
        if cached:
            line.append(f"  cache {cached:,}")
        self._usage_run_id = run_id
        self._usage_line.update(line)
        if not self._usage_line.display:
            self._usage_line.display = True
            self._follow_log()

    # 同步输入状态和页脚，连接参数仅在详细模式中展示。
    def _update_header(self, state: str) -> None:
        prompt = self._prompt()
        if prompt is None:
            return
        ready_hint = "输入消息…" if self.query_one("#banner").display else "继续提问…"
        label, color, hint = {
            "ready": ("就绪", SUCCESS, ready_hint),
            "running": ("执行中", ACCENT, "正在处理…"),
            "disconnected": ("已断开", ERROR, "连接已断开"),
            "connecting": ("连接中", MUTED, "正在连接…"),
        }[state]
        prompt.disabled = state != "ready"
        if hasattr(prompt, "placeholder"):
            prompt.placeholder = "  " + hint
        if not prompt.disabled and not self.screen.has_class("approval"):
            prompt.focus()
        self.query_one("#state", Label).update(Text.assemble(("   ● ", color), label))
        self.query_one("#connection", Static).update(Text(
            f"{self._host}:{self._port}  {self._session_id or ''}",
            no_wrap=True, overflow="ellipsis",
        ))

    # 管理 SocketClient 生命周期：连接、订阅事件、断线重连
    async def _socket_loop(self) -> None:
        status = self.query_one("#state", Label)

        while True:
            client = SocketClient(self._host, self._port)
            self._client = None
            try:
                await client.connect()
            except (ConnectionRefusedError, OSError):
                log.warning("connection refused %s:%s, retrying", self._host, self._port)
                self._update_header("disconnected")
                await asyncio.sleep(2)
                continue

            log.info("connected to %s:%s", self._host, self._port)
            self._client = client
            self._update_header("connecting")
            loop_task = asyncio.create_task(client.run_event_loop())

            async def on_event(event: dict[str, Any]) -> None:
                self._handle_event(event)

            client.on_event(on_event)

            try:
                loop_task.add_done_callback(
                    lambda t: log.error("loop_task failed: %s", t.exception())
                    if not t.cancelled() and t.exception() is not None
                    else None
                )
                params: dict[str, Any] = {
                    "topics": [
                        "session.*",
                        "run.*",
                        "step.*",
                        "tool.*",
                        "llm.token",
                        "llm.progress",
                        "llm.usage",
                        "llm.model_selected",
                        "log.*",
                        "permission.*",
                        "context.*",
                        "subagent.*",
                        "skill.*",
                    ],
                    "scope": "global",
                }
                if self._replay_run_id is not None:
                    params["replay_from_run"] = self._replay_run_id
                await client.send_command("event.subscribe", params)
                created = await client.send_command("session.create", {"mode": "chat"})
                self._session_id = str(created["session_id"])
                log.info("session created session_id=%s", self._session_id)
                self._update_header("ready")
                await loop_task
            except IpcError as e:
                status.update(Text(f"  订阅失败  {e}", ERROR))
            finally:
                if not loop_task.done():
                    loop_task.cancel()
                self._client = None
                self._session_id = None
                self._last_session_run_id = None
                self._busy = False
                self._pending_goal = None
                for pending in self._pending_permission_blocks.values():
                    pending.display = True
                    pending._resolve("连接已断开")
                self._pending_permission_blocks.clear()
                self.screen.remove_class("approval")
                self.query(PermissionSelect).remove()
                for block in self._llm_blocks.values():
                    block.finalize_markdown()
                self._llm_blocks.clear()
                for row in self._subagents.values():
                    row.finish("disconnected")
                self._subagents.clear()
                self._usage_by_run.clear()
                self._usage_run_id = None
                self._clear_usage()
                await client.close()

            self._update_header("disconnected")
            await asyncio.sleep(2)

    # 根据事件 type 路由到对应渲染逻辑；捕获异常防止 socket loop 因单个事件崩溃
    def _handle_event(self, event: dict[str, Any]) -> None:
        try:
            self._handle_event_inner(event)
        except Exception:
            log.exception("_handle_event crashed  event_type=%s", event.get("type", "?"))

    # 实际的事件路由逻辑
    def _handle_event_inner(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")
        # 全局订阅也会收到 mini run 等其他会话的状态，只有本会话能改变聊天输入状态。
        if t.startswith("session.") and event.get("session_id") != self._session_id:
            return
        run_id = event.get("run_id", "")
        # 子任务除自身状态行外，只展示协调者的并行批次和人工审批。
        if run_id in self._subagents and t != "subagent.finished":
            batch = t.startswith("tool.call_") and event.get("tool_name") == "run_workers"
            manual = t.startswith("permission.") and event.get("decision") != "model_allow"
            if not (batch or manual):
                return

        if t == "llm.model_selected":
            self._model.update(_model_label(event["model"]))
            return

        if t == "llm.token":
            token = event.get("token", "")
            llm_block = self._llm_blocks.get(run_id)
            if llm_block is None:
                llm_block = LLMStreamBlock()
                self._append(llm_block)
                self._llm_blocks[run_id] = llm_block
            llm_block.append_token(token, replace=event.get("replace", False))
            self._follow_log()
            self._update_usage(event, llm_block._text)
            return

        if t == "llm.progress":
            self._update_usage(event)
            return

        if t == "run.progress":
            self._append(Static(event["message"], markup=False, classes="run-progress"))
            return

        # 各个任务的事件可能交错，重试和结束只影响对应的文本块。
        llm_block = self._llm_blocks.pop(run_id, None)
        if llm_block is not None:
            llm_block.finalize_markdown()

        if t in ("session.waiting_for_input", "session.closed"):
            self._pending_goal = None

        if t == "session.waiting_for_input":
            self._last_session_run_id = event.get("last_run_id")
            self._busy = False
            self._update_header("ready")

        elif t == "session.closed":
            self._busy = False
            self._update_header("disconnected")

        elif t == "run.started":
            if self._usage_run_id not in self._usage_by_run:
                self._clear_usage()
            usage = self._usage_by_run[run_id]
            usage.started_at = event.get("ts", "")
            self._append(Static(Text(f"run  {run_id}"), classes="diagnostic"))
            goal = usage.command or event.get("goal", "")
            # 本地问题已在输入时展示，回放和其他任务仍需要目标预览。
            if goal == self._pending_goal:
                self._pending_goal = None
            elif goal:
                header = Text.assemble(("❯ ", ACCENT), (_preview(goal, 96), "bold"))
                self._append(Static(header, classes="run-header"))

        elif t == "skill.invoked":
            # run.started 的目标是展开后的模板，对话里只回显原命令。
            name = event.get("skill_name", "")
            args = event.get("arguments", "")
            self._usage_by_run[run_id].command = f"/{name} {args}".rstrip()

        elif t == "subagent.started":
            row = SubagentStatus(event.get("description", ""), started_at=event.get("ts", ""))
            self._subagents[run_id] = row
            self._append(row)

        elif t == "subagent.finished":
            status = event.get("status", "")
            child = self._subagents.pop(run_id, None)
            if child:
                child.finish(status, event.get("ts", ""))
            else:
                self._append(SubagentStatus(event.get("description", ""), status))

        elif t == "step.started":
            step = event.get("step", "")
            self._append(Static(Text(f"step {step}"), classes="diagnostic"))

        elif t == "tool.call_started":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            if run_id not in self._subagents:
                self._usage_by_run[run_id].tools += 1
            if tool_name in ("spawn_agent", "agent_result"):
                return
            params = event.get("params") or {}
            tc_block = ToolCallBlock(tool_name, params)
            self._pending_tool_blocks[tool_use_id] = tc_block
            self._append(tc_block)

        elif t == "tool.call_finished":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            output = str(event.get("output") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(output, elapsed_ms)

        elif t == "tool.call_failed":
            # 子任务失败或前台超时已有终态，只有启动或取结果本身出错时才额外提示。
            if event.get("tool_name") in ("spawn_agent", "agent_result"):
                spawn = event["tool_name"] == "spawn_agent"
                error = event.get("error_class")
                if error != "tool_error" and not (spawn and error == "timeout"):
                    action = "启动子智能体" if spawn else "获取子任务结果"
                    self._append(Static(Text(f"✗ {action}失败", ERROR), classes="log-line"))
                return
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            error_msg = str(event.get("error_message") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(error_msg, elapsed_ms, is_error=True)

        elif t == "run.finished":
            usage = self._usage_by_run.pop(run_id, _RunUsage())
            status = event.get("status", "")
            if status == "success":
                summary = Text.assemble(("✓ ", SUCCESS), "完成")
                if usage.tools:
                    summary.append(f"  ·  {usage.tools} 次工具调用")
                # 使用任务时间戳，回放时也能显示原耗时。
                try:
                    duration = datetime.fromisoformat(event.get("ts", "")) - datetime.fromisoformat(
                        usage.started_at
                    )
                except (ValueError, TypeError):
                    pass  # 旧记录可能没有可解析的时间戳。
                else:
                    summary.append(f"  ·  {duration.total_seconds():.1f}s")
                self._append(Static(summary, classes="run-ok"))
            else:
                blocked = status == "blocked"
                summary = Text("⚠ 受阻" if blocked else "✗ 失败", WARNING if blocked else ERROR)
                if reason := event.get("reason"):
                    summary.append("  " + reason, TEXT)
                self._append(Static(summary, classes="run-blocked" if blocked else "run-err"))

        elif t == "llm.usage":
            self._update_usage(event)

        elif t == "context.compacted":
            orig = event.get("original_tokens", 0)
            summary = event.get("summary_tokens", 0)
            if run_id in self._usage_by_run:
                self._usage_by_run[run_id].context_pct = None
            if run_id == self._usage_run_id:
                self._clear_usage()
            self._append(Static(
                Text(f"已压缩上下文  ·  {orig} → {summary} tokens", MUTED),
                classes="log-line",
            ))

        elif t == "permission.requested":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            param_preview = str(event.get("param_preview", ""))
            params = event.get("params") or {}
            details = []
            # mini run 共用全局审批通道，标出来自其他会话的请求。
            external = bool(event.get("session_id") and event["session_id"] != self._session_id)
            if external:
                details.append(f"其他会话  {event['session_id']}")
            if event.get("reason"):
                details.append(f"原因  {event['reason']}")
            if event.get("scope"):
                details.append(f"范围  {event['scope']}")
            # 隐藏工具行后，审批时仍展示完整参数，处理后只保留简短摘要。
            if tool_name == "bash" and params.get("command"):
                param_preview = "$ " + str(params["command"])
                if params.get("cwd"):
                    details.append(f"目录  {params['cwd']!r}")
                if run_id in self._subagents:
                    details.append(param_preview)
                    param_preview = ""
            elif params and (
                tool_name in ("spawn_agent", "run_workers") or run_id in self._subagents
            ):
                details.append(json.dumps(params, ensure_ascii=False, indent=2))
                if tool_name == "spawn_agent":
                    param_preview = _preview(" ".join(params.get("description", "").split()), 48)
                elif tool_name == "run_workers":
                    param_preview = _worker_summary(params)
            perm_block = PermissionBlock(
                tool_use_id, tool_name, param_preview, event.get("choices"), "\n".join(details),
                external=external,
            )
            perm_block.display = not self._pending_permission_blocks
            self._pending_permission_blocks[tool_use_id] = perm_block
            self._append(perm_block)
            if perm_block.display:
                self._show_permission()

        elif t == "permission.granted" and event.get("decision") == "model_allow":
            tool = self._pending_tool_blocks.get(str(event["tool_use_id"]))
            if tool is not None:
                tool.mark_model_approved()

        elif t in ("permission.granted", "permission.denied"):
            # 超时或其他客户端已处理的请求也共用相同的界面恢复逻辑。
            self._finish_permission(str(event["tool_use_id"]), str(event.get("decision", "denied")))

        elif t == "log.line":
            level = event.get("level", "INFO")
            color = {"ERROR": ERROR, "WARNING": WARNING}.get(level, MUTED)
            line = Text.assemble(
                (level, color), ("  " + event.get("source", ""), MUTED),
                "  " + event.get("message", ""),
            )
            classes = "log-line warning" if level in ("ERROR", "WARNING") else "diagnostic"
            self._append(Static(line, classes=classes))


# TUI 入口：读取配置并启动 MiniTuiApp
def run(config: MiniConfig, replay_run_id: str | None = None) -> None:
    app = MiniTuiApp(
        config.host, config.port, replay_run_id=replay_run_id, model=config.llm.default_model
    )
    app.run()
