from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mini_claude.core.agents.loader import AgentProfileLoader
from mini_claude.core.tools.builtin.bash import read_scope, simple_read


class PermissionDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


# 为无法证明是简单读取的命令补充路径风险提示。
OUTSIDE_CWD_HEURISTICS: list[str] = [
    r"(^|\s)/[^\s]",              # absolute path
    r"(^|\s)~",                   # tilde home
    r"(^|\s)\.\.(/|$|\s)",        # parent traversal
    r"\$\{?HOME\b",               # $HOME variable
    r"\$\{?PWD\b",                # $PWD variable
    r"(^|\s|;|&&|\|\|)cd(\s|$)",  # explicit cd
]

_OUTSIDE_CWD_RE: list[re.Pattern[str]] = [re.compile(p) for p in OUTSIDE_CWD_HEURISTICS]


# 判断 bash 命令是否命中 outside-cwd 启发式规则
def matches_outside_cwd(command: str) -> bool:
    return any(pat.search(command) for pat in _OUTSIDE_CWD_RE)


@dataclass
class ToolPolicy:
    default: PermissionDecision
    allow_patterns: list[str] = field(default_factory=list)
    deny_patterns: list[str] = field(default_factory=list)


DEFAULT_POLICIES: dict[str, ToolPolicy] = {
    "bash":       ToolPolicy(default=PermissionDecision.ASK),
    "write_file": ToolPolicy(default=PermissionDecision.ASK),
    "read_file":  ToolPolicy(default=PermissionDecision.ALLOW),
    "list_dir":   ToolPolicy(default=PermissionDecision.ALLOW),
    "search_tools": ToolPolicy(default=PermissionDecision.ALLOW),
    "note_save":  ToolPolicy(default=PermissionDecision.ALLOW),
    **{name: ToolPolicy(default=PermissionDecision.ALLOW) for name in (
        "task_create", "task_update", "task_list", "task_get", "agent_result",
    )},
}

# bash 参数中展示用的关键字段映射
_PREVIEW_KEY: dict[str, str] = {
    "bash":       "command",
    "read_file":  "path",
    "write_file": "path",
    "list_dir":   "path",
    "note_save":  "content",
}
_PREVIEW_MAX = 60


# 为权限审批事件生成人类可读的参数摘要
def param_preview(tool_name: str, params: dict[str, Any]) -> str:
    if tool_name == "read_window":
        return (
            "Send a screenshot to the configured model. "
            f"App {params.get('app')!r}, window {params.get('window_title')!r}. "
            "One request only. Always allow for all apps and windows "
            "in future sessions is disabled."
        )
    key = _PREVIEW_KEY.get(tool_name)
    if key and key in params:
        val = str(params[key])
        if len(val) > _PREVIEW_MAX:
            val = val[:_PREVIEW_MAX] + "…"
        return f"{key}={val!r}"
    snippet = str(params)
    return snippet[:_PREVIEW_MAX] if len(snippet) > _PREVIEW_MAX else snippet


@dataclass(frozen=True)
class Assessment:
    decision: PermissionDecision
    reason: str = ""
    operation: str = ""  # 空值和 read_once 不能复用授权。
    scope: str = ""
    requires_user: bool = False


# 用真实目标划分创建和覆盖权限，目录授权不包含子目录和已有文件。
def _file_access(tool: str, path: Path, default: PermissionDecision) -> Assessment:
    try:
        target = path.resolve()
        root = Path.cwd()
        if ".." in path.parts or not target.is_relative_to(root):
            return Assessment(PermissionDecision.ASK, "目标位于工作区外", scope=str(target))
        if tool != "write_file":
            return Assessment(default)
        if any(part.startswith(".") for part in target.relative_to(root).parts):
            return Assessment(PermissionDecision.ASK, "写入隐藏文件或配置", scope=str(target))
        if target.exists():
            if not target.is_file() or target.stat().st_nlink > 1 or path.is_symlink():
                return Assessment(PermissionDecision.ASK, "写入特殊文件或链接", scope=str(target))
            return Assessment(PermissionDecision.ASK, "覆盖此文件", "overwrite", str(target))
        return Assessment(default, "在此目录新建文件", "create", str(target.parent))
    except (OSError, RuntimeError, ValueError):
        return Assessment(PermissionDecision.ASK, "无法确认文件的真实路径")


# 仅对可明确识别的 HTTP(S) 导航按来源复用授权，不把查询参数写入策略文件。
def _origin(url: str) -> str:
    if not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:[/?#][^\\\s]*)?", url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.hostname and parsed.port != 0:
            return f"{parsed.scheme}://{parsed.netloc.lower()}"
    except ValueError:
        pass
    return ""


# 静态评估同时确定可复用范围，未知操作与复杂命令只能逐次审批。
def assess(
    tool_name: str, params: dict[str, Any], policy: ToolPolicy | None = None,
) -> Assessment:
    policy = policy or DEFAULT_POLICIES.get(tool_name)
    default = policy.default if policy else PermissionDecision.ASK
    if default == PermissionDecision.DENY:
        return Assessment(default)
    if tool_name == "bash":
        command = str(params.get("command", ""))
        if policy and any(re.search(pat, command) for pat in policy.deny_patterns):
            return Assessment(PermissionDecision.DENY)
        cwd = str(params.get("cwd", "."))
        read = simple_read(command, cwd)
        if read is None:
            single = simple_read(command, cwd, once=True)
            if single:
                return Assessment(
                    PermissionDecision.ASK, "按实际路径单次读取", "read_once", read_scope(single),
                )
            if matches_outside_cwd(command):
                return Assessment(PermissionDecision.ASK, "命令涉及目录切换或路径范围不明确")
            return Assessment(PermissionDecision.ASK, "无法确认命令仅在工作区内读取")
        if policy and any(re.search(pat, command) for pat in policy.allow_patterns):
            default = PermissionDecision.ALLOW
        return Assessment(default, "在此目录执行简单只读命令", "read", str(read[0]))
    if tool_name in ("read_file", "list_dir", "write_file"):
        return _file_access(tool_name, Path(str(params.get("path", "."))), default)
    if tool_name == "run_workers":
        return Assessment(default, "启动独立工作树，整批成功且文件无冲突时自动写回当前工作区")
    if tool_name == "spawn_agent":
        name = str(params.get("subagent_type", ""))
        if re.fullmatch(r"[\w-]+", name):
            profile = AgentProfileLoader().load(name)
            if profile and profile.allowed_tools and set(profile.allowed_tools) <= {
                "read_file", "list_dir", "task_create", "task_update", "task_list", "task_get",
            }:
                return Assessment(PermissionDecision.ALLOW)
        return Assessment(default, "子智能体可能执行脚本或修改文件")
    if tool_name == "playwright__browser_navigate" and set(params) == {"url"}:
        origin = _origin(str(params["url"]))
        if origin:
            return Assessment(default, "在浏览器中访问此站点", "navigate", origin)
    if tool_name == "playwright__browser_tabs" and params == {"action": "list"}:
        return Assessment(default, "列出标签页", "list", "MiniClaude 标签页组")
    if tool_name == "playwright__browser_snapshot" and not params:
        return Assessment(default, "读取当前页面", "snapshot", "MiniClaude 标签页组内所有页面")
    return Assessment(default, "此操作需要单独确认")


# 保留原有纯决策接口，与运行时使用相同的安全检查。
def evaluate(
    tool_name: str,
    params: dict[str, Any],
    policy: ToolPolicy | None = None,
) -> PermissionDecision:
    return assess(tool_name, params, policy).decision
