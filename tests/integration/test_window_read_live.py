from __future__ import annotations

import asyncio
import os
import plistlib
import secrets
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import anthropic
import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import (
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
)
from mini_claude.core.config import get_config
from mini_claude.core.context import ExecutionContext
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.provider import AnthropicProvider
from mini_claude.core.loop import AgentLoop
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.tools.builtin.read_window import ReadWindowTool
from mini_claude.core.tools.registry import ToolRegistry


@pytest.mark.integration
@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("MINI_TEST_LIVE_WINDOW") != "1",
    reason="Explicit macOS / DeepSeek readback test",
)
# 功能：真实截取独立的 macOS 窗口并让 DeepSeek 读回只出现在画面里的随机数。
# 设计：创建临时应用并指定其唯一标识；只发送测试窗口图片，退出时关闭这个应用。
async def test_flash_reads_real_window(tmp_path: Path) -> None:
    config = get_config()
    assert config.llm.default_model == "deepseek-flash"
    assert os.environ["ANTHROPIC_BASE_URL"].rstrip("/") == "https://api.deepseek.com/anthropic"
    name = f"MiniRead{uuid4().hex[:10]}"
    app = tmp_path / f"{name}.app"
    bundle_id = f"local.miniclaude.readback.{name}"
    executable = app / "Contents/MacOS/Readback"
    executable.parent.mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": bundle_id, "CFBundleName": name,
        "CFBundlePackageType": "APPL", "CFBundleExecutable": executable.name, "LSUIElement": True,
    }))
    source = Path(__file__).with_name("fixtures") / "readback_window.m"
    subprocess.run(["clang", "-fobjc-arc", "-framework", "Cocoa", source, "-o", executable],
                   check=True)
    digits = str(secrets.randbelow(9000) + 1000)
    params: dict[str, object] = {"app": bundle_id, "window_title": "MiniClaude test window"}
    process = await asyncio.create_subprocess_exec(executable, digits)
    try:
        bus = EventBus()
        permissions = PermissionManager(timeout_s=5)
        captured = False
        failures: list[str] = []

        # 只批准测试窗口的一次读取，通过工具完成事件确认真正执行了截图。
        async def on_event(event: BaseModel) -> None:
            nonlocal captured
            if isinstance(event, PermissionRequestedEvent):
                allowed = event.tool_name == "read_window" and event.params == params
                permissions.respond(event.tool_use_id, "allow_once" if allowed else "deny_once")
            if isinstance(event, ToolCallFinishedEvent) and event.tool_name == "read_window":
                captured = True
            if isinstance(event, ToolCallFailedEvent):
                failures.append(f"{event.tool_name}: {event.error_message}")

        bus.subscribe(on_event)
        registry = ToolRegistry()
        registry.register(ReadWindowTool())
        prompt = (
            f"Use read_window with app '{bundle_id}' and window_title 'MiniClaude test window'. "
            "Read the four digits in the window. Reply with those digits only."
        )
        ctx = ExecutionContext("live-window", prompt, max_steps=4)
        async with anthropic.AsyncAnthropic(timeout=45, max_retries=0) as client:
            provider = AnthropicProvider(config.llm.default_model, client=client)
            await AgentLoop(provider, registry, bus, permission_manager=permissions).run(ctx)
        assert captured and ctx.status == "success", (failures, ctx.status, ctx.result)
        assert ctx.result.strip() == digits
    finally:
        if process.returncode is None:
            process.terminate()
        await process.wait()
