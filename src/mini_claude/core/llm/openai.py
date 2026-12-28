from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from dataclasses import asdict
from typing import Any

import httpx

from mini_claude.core.bus.events import LlmModelSelectedEvent, LlmTokenEvent, LlmUsageEvent
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT
from mini_claude.core.llm.messages import drop_oversize_images
from mini_claude.core.llm.provider import _context_window, _now
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats


# 回放函数调用和同协议的推理字段，跳过 Anthropic 专用的思考块。
def _assistant(blocks: list[dict[str, Any]]) -> dict[str, Any] | None:
    text = "".join(b["text"] for b in blocks if b["type"] == "text")
    calls = [
        {
            "type": "function", "id": b["id"],
            "function": {
                "name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False),
            },
        }
        for b in blocks if b["type"] == "tool_use"
    ]
    if not text and not calls:
        return None
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    for block in blocks:
        if block["type"] == "reasoning_content":
            message["reasoning_content"] = block["reasoning_content"]
    if calls:
        message["tool_calls"] = calls
    return message


# 工具消息只能含文字，截图按调用 ID 标记后随下一条用户消息发送。
def _tool_result(block: dict[str, Any], parts: list[dict[str, Any]]) -> dict[str, Any]:
    uid = block["tool_use_id"]
    result = block["content"]
    if isinstance(result, list):
        lines = []
        for item in result:
            if item["type"] == "image":
                source = item["source"]
                url = f"data:{source['media_type']};base64,{source['data']}"
                lines.append("[image attached]")
                parts.append({"type": "text", "text": f"Image from tool call {uid}:"})
                parts.append({"type": "image_url", "image_url": {"url": url}})
            elif item["type"] == "text":
                lines.append(item["text"])
            elif item["type"] == "tool_reference":
                lines.append(item["tool_name"])
        result = "\n".join(lines)
    if block.get("is_error"):
        result = f"Error: {result}"
    return {"role": "tool", "tool_call_id": uid, "content": result}


# 同批工具结果必须连续跟在调用后面，再附加用户文字、图片和本步提醒。
def _messages(history: list[dict[str, Any]], system: str | None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system or DEFAULT_SYSTEM_PROMPT},
    ]
    for message in history:
        content = message["content"]
        if isinstance(content, str):
            messages.append({"role": message["role"], "content": content})
        elif message["role"] == "assistant":
            if assistant := _assistant(content):
                messages.append(assistant)
        else:
            parts: list[dict[str, Any]] = []
            for block in content:
                if block["type"] == "tool_result":
                    messages.append(_tool_result(block, parts))
                elif block["type"] == "text":
                    parts.append({"type": "text", "text": block["text"]})
            if parts:
                if all(p["type"] == "text" for p in parts):
                    messages.append({"role": "user", "content": "".join(p["text"] for p in parts)})
                else:
                    messages.append({"role": "user", "content": parts})
    return messages


# 逐条读取 Chat Completions 事件，兼容只返回普通 JSON 的网关。
async def _chunks(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    if "application/json" in response.headers.get("content-type", ""):
        yield json.loads(await response.aread())
        return
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        if data:
            yield json.loads(data)


# 并行调用可能交错到达，按索引重组后仅接受完整的 JSON 对象参数。
def _tool_calls(calls: dict[int, dict[str, str]], *, truncated: bool) -> list[ToolCallBlock]:
    result = []
    seen: set[str] = set()
    for index in sorted(calls):
        call = calls[index]
        # 截断时仅保留调用标识，主循环会回传错误并提醒模型拆分请求。
        args = {} if truncated else json.loads(call["arguments"])
        uid = call["id"]
        if not uid or uid in seen or not call["name"] or not isinstance(args, dict):
            raise ValueError("Invalid OpenAI tool call")
        seen.add(uid)
        result.append(ToolCallBlock(id=uid, name=call["name"], input=args))
    return result


# 只推送可见正文，结束原因之后仍可能收到独立的用量包。
async def _read_reply(
    response: httpx.Response, bus: EventBus, run_id: str, model: str,
) -> LlmResponse:
    text: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, str]] = {}
    finish = None
    usage = None
    async for chunk in _chunks(response):
        if chunk.get("error"):
            raise ValueError("OpenAI returned an error in the response stream")
        if counts := chunk.get("usage"):
            prompt = counts["prompt_tokens"]
            cached = (counts.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            usage = UsageStats(
                input_tokens=prompt - cached, output_tokens=counts["completion_tokens"],
                cache_read_input_tokens=cached, context_pct=prompt / _context_window(model),
            )
        if not chunk.get("choices"):
            continue
        choice = chunk["choices"][0]
        finish = choice.get("finish_reason") or finish
        delta = choice.get("delta") or choice.get("message") or {}
        if delta.get("refusal"):
            raise ValueError("OpenAI refused the request")
        if delta.get("reasoning_content") is not None:
            reasoning.append(delta["reasoning_content"])
        if token := delta.get("content"):
            text.append(token)
            await bus.publish(LlmTokenEvent(run_id=run_id, token=token, replace=False, ts=_now()))
        for index, part in enumerate(delta.get("tool_calls") or []):
            call = calls.setdefault(
                part.get("index", index), {"id": "", "name": "", "arguments": ""},
            )
            function = part.get("function") or {}
            call["id"] += part.get("id") or ""
            call["name"] += function.get("name") or ""
            call["arguments"] += function.get("arguments") or ""

    if finish == "length":
        reason = "max_tokens"
    elif finish == "tool_calls" and calls:
        reason = "tool_use"
    elif finish == "stop" and not calls:
        reason = "end_turn"
    else:
        raise ValueError("Incomplete model response: invalid or missing finish_reason")
    reply = LlmResponse(
        stop_reason=reason, text="".join(text), usage=usage,
        tool_calls=_tool_calls(calls, truncated=finish == "length"),
    )
    if reasoning:
        reply.thinking_blocks.append({
            "type": "reasoning_content", "reasoning_content": "".join(reasoning),
        })
    if usage is not None:
        # 自动压缩只看输入占比，终端没有流式输入快照时需直接提供含输出的占比。
        stats = asdict(usage)
        stats["context_pct"] = (prompt + usage.output_tokens) / _context_window(model)
        await bus.publish(LlmUsageEvent(run_id=run_id, ts=_now(), **stats))
    return reply


class OpenAIProvider:
    # 只读取 OpenAI 专用凭据，基础地址包含服务所需的版本路径。
    def __init__(self, model: str) -> None:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise SystemExit("OPENAI_API_KEY not set")
        if not key.isascii() or not key.isprintable():
            raise SystemExit("Invalid OPENAI_API_KEY")
        base = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        self._url = httpx.URL(base.rstrip("/") + "/chat/completions")
        self._headers = {"Authorization": f"Bearer {key}"}
        self._model = model

    # 用 Chat Completions 调用模型，保留每次调用独立的工具和输出预算。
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
        limit = "max_completion_tokens" if self._url.host == "api.openai.com" else "max_tokens"
        body: dict[str, Any] = {
            "model": self._model, "stream": True, "stream_options": {"include_usage": True},
            limit: 8192 if max_tokens is None else max_tokens,
        }
        if tool_schemas:
            body["tools"] = [
                {"type": "function", "function": {
                    "name": tool["name"], "description": tool["description"],
                    "parameters": tool["input_schema"],
                }}
                for tool in tool_schemas
            ]
            if disable_tools:
                body["tool_choice"] = "none"

        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as client:
            while True:
                body["messages"] = _messages(messages, system)
                async with client.stream("POST", self._url, headers=self._headers, json=body) as r:
                    if r.status_code == 413 and drop_oversize_images(messages):
                        continue
                    # 不同网关对可选用量和输出上限字段的支持不同，每个字段最多调整一次。
                    if r.status_code in (400, 422):
                        error = await r.aread()
                        if b"stream_options" in error and "stream_options" in body:
                            del body["stream_options"]
                            continue
                        if "max_tokens" in body and b"max_completion_tokens" in error:
                            body["max_completion_tokens"] = body.pop("max_tokens")
                            continue
                    r.raise_for_status()
                    return await _read_reply(r, bus, run_id, self._model)
