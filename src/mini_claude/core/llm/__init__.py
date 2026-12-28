from mini_claude.core.config import LlmConfig
from mini_claude.core.llm.base import LLMProvider
from mini_claude.core.llm.openai import OpenAIProvider
from mini_claude.core.llm.provider import AnthropicProvider
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

__all__ = [
    "AnthropicProvider", "LLMProvider", "LlmResponse", "OpenAIProvider",
    "ToolCallBlock", "UsageStats", "create_provider",
]


# 主任务和辅助请求按同一份配置选择模型接口。
def create_provider(config: LlmConfig) -> LLMProvider:
    if config.provider == "openai":
        return OpenAIProvider(config.default_model)
    return AnthropicProvider(config.default_model)
