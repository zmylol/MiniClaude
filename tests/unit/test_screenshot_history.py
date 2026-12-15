import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import Any
from unittest.mock import AsyncMock

from mini_claude.core.compact.compactor import Compactor
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse
from mini_claude.core.session.store import SessionStore
from mini_claude.core.trace.provider import TracingProvider
from mini_claude.core.trace.writer import TraceWriter


# 功能：验证模型可读截图，而会话、追踪和压缩请求中仅保留摘要
# 设计：在同一轮混入图文截图与普通结果，逐个检查数据出口并保留对照文本
async def test_screenshot_is_live_only(tmp_path: Path) -> None:
    encoded = "dGVzdC1waXhlbHM="
    caption = "private window controls"
    blocks = [
        {"type": "text", "text": caption},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}},
    ]
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "shot", "content": blocks},
                {"type": "tool_result", "tool_use_id": "other", "content": "plain result"},
            ],
        }
    ]
    trace_path = tmp_path / "trace.jsonl"
    trace = TraceWriter(trace_path)
    inner = AsyncMock()
    inner.chat.return_value = LlmResponse(stop_reason="end_turn", text="done")
    bus = EventBus()

    await trace.start()
    try:
        await TracingProvider(inner, trace).chat(messages, [], bus, "run")
    finally:
        await trace.stop()
    assert inner.chat.call_args.args[0][0]["content"][0]["content"][1]["source"]["data"] == encoded

    store = SessionStore(tmp_path)
    store.append_messages("session", messages, "run")
    stored_blocks = store.read_messages("session")[0]["content"]
    assert stored_blocks[0]["tool_use_id"] == "shot"
    assert "image/png" in stored_blocks[0]["content"]
    assert stored_blocks[1] == messages[0]["content"][1]

    await Compactor(bus, tmp_path, "session").compact_messages(messages, inner)
    prompt = inner.chat.call_args.kwargs["messages"][0]["content"]
    for output in (
        trace_path.read_text(),
        (tmp_path / "session" / "thread.jsonl").read_text(),
        prompt,
    ):
        assert encoded not in output
        assert caption not in output
        assert "plain result" in output
    assert messages[0]["content"][0]["content"] == blocks


# 功能：验证应用调试日志启用时，SDK 请求体不会出现在终端和日志文件
# 设计：子进程复现 SDK 的请求日志，同时用应用自身的 DEBUG 消息验证两种输出均已启用
def test_debug_log_omits_sdk_request_body(tmp_path: Path) -> None:
    path = tmp_path / "core.log"
    script = dedent("""\
        import logging
        import sys
        from mini_claude.core.config import LoggingConfig, MiniConfig
        from mini_claude.core.logging_setup import setup_logging

        setup_logging(MiniConfig(logging=LoggingConfig(level='DEBUG', file=sys.argv[1])))
        logging.getLogger('anthropic._base_client').debug('Request options: %s', {'data': 'secret-image'})
        logging.getLogger('mini_claude.core').debug('normal debug message')
    """)
    child = subprocess.run(
        [sys.executable, "-c", script, str(path)], capture_output=True, text=True, check=True
    )
    for output in (child.stderr, path.read_text()):
        assert "normal debug message" in output
        assert "secret-image" not in output
