from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

_DEFAULT_POLICY_PATH = Path("~/.mini/policy.toml")


class Grant(NamedTuple):
    workspace: str
    tool: str
    operation: str
    scope: str


# 同时加载旧版工具级决策和新版按工作区、操作、目标限定的允许项。
def load_permissions(path: Path) -> tuple[dict[str, str], set[Grant]]:
    if not path.exists():
        return {}, set()
    text = path.read_text(encoding="utf-8")
    # 旧版直接写入未加引号的 MCP 名称，点号和冒号也属于工具名。
    text = re.sub(
        r'(?m)^([\w.:-]+)(?=\s*=\s*"(?:allow|deny)"\s*$)',
        r'"\1"', text,
    )
    data = tomllib.loads(text)
    always = {k: v for k, v in data.get("always", {}).items() if v in ("allow", "deny")}
    grants = {Grant(**entry) for entry in data.get("grant", [])}
    return always, grants


# 保留旧版管理接口，只返回整工具决策。
def load_policy_file(path: Path | None = None) -> dict[str, str]:
    return load_permissions((path or _DEFAULT_POLICY_PATH).expanduser())[0]


# 使用 TOML 字符串转义保存范围，兼容包含空格、引号和非 ASCII 字符的路径。
def save_policy_file(
    always: dict[str, str], path: Path | None = None, *, grants: set[Grant] | None = None,
) -> None:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    if grants is None:
        grants = load_permissions(p)[1]
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# 由 mini-core 管理，变更后重启生效", "", "[always]"]
    for tool, decision in sorted(always.items()):
        lines.append(f'{json.dumps(tool)} = "{decision}"')
    for grant in sorted(grants):
        lines.extend(("", "[[grant]]"))
        for key, value in grant._asdict().items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    with TemporaryDirectory(dir=p.parent) as directory:
        pending = Path(directory) / "policy.toml"
        pending.write_text("\n".join(lines) + "\n", encoding="utf-8")
        pending.chmod(0o600)
        pending.replace(p)
