"""Per-provider, per-model request settings, in one place for both UIs.

Structured output forces a ``tool_choice``, which several models reject while their
"thinking" mode is on, and it is on by default. Each provider turns it off with a
different request field. Providers are matched by their name in
``config/providers.yaml``. A shape is listed only where the provider documents it;
where none is, nothing is sent.

Sources (checked 2026-12-23):
  deepseek   https://api-docs.deepseek.com/guides/thinking_mode/
  openrouter https://openrouter.ai/docs/guides/best-practices/reasoning-tokens
  together   https://docs.together.ai/docs/inference/chat/reasoning
  siliconflow https://docs.siliconflow.com/en/api-reference/chat-completions/chat-completions
  dashscope  https://www.alibabacloud.com/help/en/model-studio/deep-thinking
  novita     https://docs.novita.ai/api-reference/model-apis-llm-create-chat-completion
  deepinfra  https://docs.deepinfra.com/chat/reasoning
  fireworks  https://docs.fireworks.ai/api-reference/post-chatcompletions
  zai        https://docs.z.ai/guides/capabilities/thinking-mode
  moonshot   https://platform.kimi.ai/docs/api/chat
Only opencode with a DeepSeek model has been checked with a real run.
"""

from __future__ import annotations

import re
from typing import Any

from metadata_enricher.config.models import ProviderConfig
from metadata_enricher.llm.responses_client import UNSUPPORTED_EXTRA_BODY_KEYS_ON_RESPONSES

# DeepSeek's own field, passed through by OpenCode.
THINKING_DISABLED: dict[str, Any] = {"thinking": {"type": "disabled"}}
# OpenRouter's normalized field.
REASONING_DISABLED: dict[str, Any] = {"reasoning": {"enabled": False}}
_ENABLE_THINKING_FALSE: dict[str, Any] = {"enable_thinking": False}
_REASONING_EFFORT_NONE: dict[str, Any] = {"reasoning_effort": "none"}

# (provider names, what the model id must contain, request fields)
_RULES: tuple[tuple[tuple[str, ...], str, dict[str, Any]], ...] = (
    (("opencode", "opencode-zen", "deepseek"), r"deepseek", THINKING_DISABLED),
    (("openrouter", "together"), r"deepseek", REASONING_DISABLED),
    (("siliconflow", "dashscope"), r"deepseek|qwen", _ENABLE_THINKING_FALSE),
    (("novita",), r"deepseek", _ENABLE_THINKING_FALSE),
    (("deepinfra", "fireworks"), r"deepseek", _REASONING_EFFORT_NONE),
    # GLM 5.3 and later always think; earlier ones can be told not to.
    (("zai", "zai-coding-plan"), r"glm-(4|5(?!\.[3-9]))", THINKING_DISABLED),
    # Later Kimi models reject the field.
    (("moonshot",), r"kimi-k2\.[56](?!\d|-code)", THINKING_DISABLED),
)
# OpenAI's reasoning models (GPT-5 and later) accept only the default temperature.
_OPENAI_FIXED_TEMPERATURE = r"^(o\d|gpt-([5-9]|\d\d))(?!.*chat)"


def request_extra_body(provider: str, model: str) -> dict[str, Any] | None:
    """The ``extra_body`` *model* needs on *provider*, or None."""
    name = model.lower()
    for providers, pattern, body in _RULES:
        if provider in providers and re.search(pattern, name):
            return {key: value for key, value in body.items()}
    return None


def request_temperature(provider: str, model: str, temperature: float) -> float:
    """*temperature*, unless the model only accepts another one."""
    if provider == "openai" and re.search(_OPENAI_FIXED_TEMPERATURE, model.lower()):
        return 1.0
    return temperature


def strip_unsupported_on_responses(
    extra_body: dict[str, Any] | None, provider: ProviderConfig | None, model: str | None
) -> dict[str, Any] | None:
    """*extra_body* without the keys the Responses API rejects, if *model* uses it."""
    if not extra_body or provider is None or not model:
        return extra_body
    if provider.effective_api_style(model) != "responses":
        return extra_body
    cleaned = {
        key: value
        for key, value in extra_body.items()
        if key not in UNSUPPORTED_EXTRA_BODY_KEYS_ON_RESPONSES
    }
    return cleaned or None
