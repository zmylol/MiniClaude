from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterable, AsyncIterator
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import anthropic
import httpx

from mini_claude.core.bus.events import (
    LlmModelSelectedEvent,
    LlmProgressEvent,
    LlmTokenEvent,
    LlmUsageEvent,
)
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT
from mini_claude.core.llm.messages import drop_oversize_images
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

_MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "gpt-4.1-mini": 1_047_576,
    "deepseek-flash": 1_048_576,
    "claude-sonnet-4-6": 200_000,
    "claude-haiku-4-5-20251001": 200_000,
    "claude-opus-4-7": 200_000,
}

_STREAM_RETRY_DELAYS = (1.0, 2.0)

log = logging.getLogger(__name__)


# 返回指定模型的最大 context window token 数
def _context_window(model: str) -> int:
    return _MODEL_CONTEXT_WINDOWS.get(model, 200_000)


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 每次连接从零估算输出，推理和工具参数仅计入字节数，只有可见文字交给调用者。
async def _stream_text(
    stream: AsyncIterable[Any], bus: EventBus, run_id: str, model: str,
) -> AsyncIterator[str]:
    output_bytes = 0
    next_update = 0.0
    async for event in stream:
        if event.type == "message_start":
            usage = event.message.usage
            start = LlmProgressEvent(
                run_id=run_id,
                input_tokens=usage.input_tokens,
                cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
                context_window=_context_window(model),
                estimated_output_tokens=0,
                ts=_now(),
            )
            await bus.publish(start)
        elif event.type == "content_block_delta":
            delta = event.delta
            if delta.type == "text_delta":
                fragment = delta.text
            elif delta.type == "thinking_delta":
                fragment = delta.thinking
            elif delta.type == "input_json_delta":
                fragment = delta.partial_json
            else:
                continue
            output_bytes += len(fragment.encode("utf-8"))
            now = monotonic()
            if fragment and now >= next_update:
                await bus.publish(start.model_copy(update={
                    "estimated_output_tokens": (output_bytes + 3) // 4,
                    "ts": _now(),
                }))
                next_update = now + 0.1
            if delta.type == "text_delta":
                yield fragment


# 回放其他接口保存的历史时，只过滤不属于 Messages API 的推理字段。
def _anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    history = []
    for message in messages:
        content = message["content"]
        if message["role"] == "assistant" and isinstance(content, list):
            blocks = [b for b in content if b["type"] != "reasoning_content"]
            if not blocks:
                continue
            message = {**message, "content": blocks}
        history.append(message)
    return history


class AnthropicProvider:
    # 初始化 Anthropic 客户端；client 可在测试时注入以跳过 API key 检查
    def __init__(self, model: str, client: Any = None) -> None:
        if client is None:
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise SystemExit("ANTHROPIC_API_KEY not set")
            self._client: Any = anthropic.AsyncAnthropic(api_key=api_key)
        else:
            self._client = client
        self._model = model

    # 流式调用 Anthropic API，逐 token 发布事件并返回 LlmResponse；网络中断时自动重试
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
        max_tokens: int | None = None,
        disable_tools: bool = False,
    ) -> LlmResponse:
        await bus.publish(
            LlmModelSelectedEvent(run_id=run_id, model=self._model, strategy="static", ts=_now())
        )

        system_blocks: list[dict[str, object]] = [
            {
                "type": "text",
                "text": system or DEFAULT_SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            },
        ]

        tools: list[dict[str, object]] = list(tool_schemas)
        if tools:
            last = dict(tools[-1])
            last["cache_control"] = {"type": "ephemeral"}
            tools = tools[:-1] + [last]

        kwargs: dict[str, object] = {
            "model": self._model,
            "max_tokens": 8192 if max_tokens is None else max_tokens,
            "system": system_blocks,
        }
        if tools:
            kwargs["tools"] = tools
            if disable_tools:
                kwargs["tool_choice"] = {"type": "none"}

        retry_delays = iter(_STREAM_RETRY_DELAYS)
        displayed = ""
        while True:
            kwargs["messages"] = _anthropic_messages(messages)
            text_parts: list[str] = []
            matched = 0
            try:
                async with self._client.messages.stream(**kwargs) as stream:
                    async for text in _stream_text(stream, bus, run_id, self._model):
                        text_parts.append(text)
                        replace = False
                        if displayed:
                            # 重连会从头生成，跳过已显示的前缀，分块边界可能与上次不同。
                            if displayed.startswith(text, matched):
                                matched += len(text)
                                continue
                            current = "".join(text_parts)
                            replace = not current.startswith(displayed)
                            text = current.removeprefix(displayed)
                            displayed = ""
                        await bus.publish(
                            LlmTokenEvent(run_id=run_id, token=text, replace=replace, ts=_now())
                        )
                    final_message = await stream.get_final_message()
                break
            except anthropic.APIStatusError as exc:
                if exc.status_code != 413 or not drop_oversize_images(messages):
                    raise
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError) as exc:
                delay = next(retry_delays, None)
                if delay is None:
                    raise
                log.warning(
                    "stream dropped run_id=%s step=%d: %s — retrying in %.0fs",
                    run_id, step, type(exc).__name__, delay,
                )
                await asyncio.sleep(delay)
            # 重放途中再次断流时，保留之前已经显示的较长前缀。
            displayed = displayed or "".join(text_parts)

        reply = "".join(text_parts)
        if displayed and reply != displayed:
            # 重试只返回了原回答的前半段或没有文字，清除多余的旧内容。
            await bus.publish(LlmTokenEvent(run_id=run_id, token=reply, replace=True, ts=_now()))
        usage = final_message.usage
        cache_read: int = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_create: int = getattr(usage, "cache_creation_input_tokens", 0) or 0
        total_input = usage.input_tokens + cache_read + cache_create
        context_pct = total_input / _context_window(self._model)

        await bus.publish(
            LlmUsageEvent(
                run_id=run_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_create,
                context_pct=context_pct,
                ts=_now(),
            )
        )

        tool_calls: list[ToolCallBlock] = []
        thinking_blocks: list[dict[str, object]] = []
        for block in final_message.content:
            if block.type == "tool_use":
                tool_calls.append(
                    ToolCallBlock(id=block.id, name=block.name, input=dict(block.input))
                )
            elif block.type == "thinking":
                # thinking blocks must be passed back verbatim in subsequent requests
                thinking_blocks.append({"type": "thinking", "thinking": block.thinking, "signature": block.signature})

        if not final_message.stop_reason:
            raise ValueError("Incomplete model response: missing stop_reason")
        return LlmResponse(
            stop_reason=final_message.stop_reason,
            tool_calls=tool_calls,
            text=reply,
            thinking_blocks=thinking_blocks,
            usage=UsageStats(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_create,
                context_pct=context_pct,
            ),
        )
