"""The fixed provider/model menu. Users cannot supply endpoints or agent configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from metadata_enricher.config.models import DataverseExportConfig, PipelineConfig


@dataclass(frozen=True)
class MenuEntry:
    provider: str  # a name in the config's providers: block
    label: str
    model: str
    # Disables DeepSeek's thinking mode, which rejects the forced tool_choice of
    # structured output. The shape differs per provider.
    extra_body: dict[str, Any]


MENU: dict[str, MenuEntry] = {
    entry.provider: entry
    for entry in (
        MenuEntry(
            "opencode", "OpenCode", "deepseek-v4.1-flash", {"thinking": {"type": "disabled"}}
        ),
        MenuEntry(
            "openrouter",
            "OpenRouter",
            "deepseek/deepseek-v4.1-flash",
            {"reasoning": {"enabled": False}},
        ),
    )
}


def config_for(base: PipelineConfig, entry: MenuEntry) -> PipelineConfig:
    """*base* with every agent moved to *entry*, as the service runs it.

    The service fetches the page itself, and its fetch guard disables JS rendering and
    SHACL validation: turning both off here keeps the Agents view honest.
    """
    update = {"provider": entry.provider, "model": entry.model, "extra_body": entry.extra_body}
    return base.model_copy(
        update={
            "agents": [agent.model_copy(update=update) for agent in base.agents],
            "default_provider": entry.provider,
            "enable_content_fetch": False,
            "enable_js_render_fallback": False,
            "validate_shacl_conformance": False,
            "guardrail_log_path": None,
        }
    )


def dataverse_for(
    base: DataverseExportConfig, entry: MenuEntry, enabled: bool
) -> DataverseExportConfig:
    """*base* with its agent moved to *entry*; *enabled* decides the Subject call."""
    update = {"provider": entry.provider, "model": entry.model, "extra_body": entry.extra_body}
    return base.model_copy(
        update={"agent": base.agent.model_copy(update=update), "enabled": enabled}
    )
