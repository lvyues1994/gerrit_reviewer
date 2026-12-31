"""Chat model construction for OpenAI-compatible endpoints."""

from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel

from gerrit_reviewer.config import LLMSettings


def make_chat_model(settings: LLMSettings) -> BaseChatModel:
    if not settings.model:
        raise ValueError("llm.model is not set; configure the model name of the endpoint")
    from langchain_openai import ChatOpenAI

    kwargs: dict[str, Any] = {
        "model": settings.model,
        "timeout": settings.timeout_s,
        "max_retries": settings.max_retries,
        # Compatible servers (vLLM, DeepSeek, Qwen, gateways) implement Chat Completions.
        "use_responses_api": False,
    }
    if settings.base_url:
        kwargs["base_url"] = settings.base_url
    if settings.api_key:
        kwargs["api_key"] = settings.api_key.get_secret_value()
    if settings.temperature is not None:
        kwargs["temperature"] = settings.temperature
    if settings.max_output_tokens:
        # Sent as the classic field: not every compatible server knows max_completion_tokens.
        kwargs["extra_body"] = {"max_tokens": settings.max_output_tokens}
    return ChatOpenAI(**kwargs)
