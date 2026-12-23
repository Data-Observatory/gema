"""What both UIs show about the pipeline and its agents."""

from __future__ import annotations

from dataclasses import dataclass

from metadata_enricher.config.models import AgentConfig
from metadata_enricher.ui_shared.translations import Translate


@dataclass(frozen=True)
class BehaviorFlag:
    field: str  # a boolean PipelineConfig attribute
    key: str

    @property
    def label_key(self) -> str:
        return f"agents.checkbox.{self.key}"

    @property
    def tooltip_key(self) -> str:
        return f"agents.checkbox.{self.key}.tooltip"


# In display order.
BEHAVIOR_FLAGS: tuple[BehaviorFlag, ...] = (
    BehaviorFlag("enable_content_fetch", "content_fetch"),
    BehaviorFlag("enable_js_render_fallback", "js_render_fallback"),
    BehaviorFlag("enable_doi_resolution", "doi_resolution"),
    BehaviorFlag("enable_identifier_enrichment", "identifier_enrichment"),
    BehaviorFlag("validate_pids", "validate_pids"),
    BehaviorFlag("validate_pids_live", "validate_pids_live"),
    BehaviorFlag("validate_shacl_conformance", "validate_shacl_conformance"),
)


def advanced_rows(agent: AgentConfig, t: Translate) -> list[str]:
    """The read-only lines of an agent's "Advanced" section, above its prompt."""
    deps = ", ".join(agent.depends_on) or t("agents.runs_after.nothing")
    rows = [
        t("agents.runs_after", deps=deps),
        t("agents.produces_fields", fields=", ".join(agent.fields)),
    ]
    if agent.tools:
        rows.append(t("agents.tools", tools=", ".join(agent.tools)))
    if agent.extra_body:
        rows.append(t("agents.extra_body", extra_body=agent.extra_body))
    return rows
