"""Tests for metadata_enricher.llm.quirks."""

from __future__ import annotations

import pytest

from metadata_enricher.llm.quirks import request_extra_body, request_temperature


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("opencode", "deepseek-v4.1-flash", {"thinking": {"type": "disabled"}}),
        ("opencode", "deepseek-v4.1-flash-fast", {"thinking": {"type": "disabled"}}),
        ("opencode", "deepseek-v5-flash-20270115", {"thinking": {"type": "disabled"}}),
        ("deepseek", "deepseek-flash", {"thinking": {"type": "disabled"}}),
        ("openrouter", "deepseek/deepseek-v4.1-flash", {"reasoning": {"enabled": False}}),
        ("openrouter", "deepseek/deepseek-v4.1-flash-1017:batch", {"reasoning": {"enabled": False}}),
        ("together", "deepseek-ai/DeepSeek-V4", {"reasoning": {"enabled": False}}),
        ("siliconflow", "Qwen/Qwen3-8B", {"enable_thinking": False}),
        ("deepinfra", "deepseek-ai/DeepSeek-V4-Flash", {"reasoning_effort": "none"}),
        ("zai", "glm-4.6", {"thinking": {"type": "disabled"}}),
        ("zai", "glm-5.2", {"thinking": {"type": "disabled"}}),
        ("zai", "glm-5.3-flash", None),
        ("moonshot", "kimi-k2.6", {"thinking": {"type": "disabled"}}),
        ("moonshot", "kimi-k2.7-code", None),
        ("moonshot", "kimi-k3", None),
        ("openrouter", "openai/gpt-5", None),
        ("groq", "deepseek-anything", None),
    ],
)
def test_extra_body(provider: str, model: str, expected: dict[str, object] | None) -> None:
    assert request_extra_body(provider, model) == expected


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("openai", "gpt-5-mini", 1.0),
        ("openai", "gpt-6.2-astra", 1.0),
        ("openai", "o3", 1.0),
        ("openai", "gpt-5-chat-latest", 0.0),
        ("openai", "gpt-4.1", 0.0),
        ("openai", "gpt-4o", 0.0),
        ("openrouter", "o3", 0.0),
    ],
)
def test_temperature(provider: str, model: str, expected: float) -> None:
    assert request_temperature(provider, model, 0.0) == expected
