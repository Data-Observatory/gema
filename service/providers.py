"""The providers the service offers, and the pipeline config of one run.

The list is config/providers.yaml, the pool Visor autofills from. A request names a
provider and a model; base URLs come only from that file, which lives on the server.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from metadata_enricher.config.models import (
    DataverseExportConfig,
    PipelineConfig,
    ProviderConfig,
)
from metadata_enricher.llm.quirks import (
    request_extra_body,
    request_temperature,
    strip_unsupported_on_responses,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ServiceProvider:
    config: ProviderConfig
    label: str
    verified: bool = False  # a real generation run has succeeded
    default_model: str = ""


def _is_public(provider: ProviderConfig, allow_loopback: bool) -> bool:
    """Whether a caller's key may be sent there: a hosted HTTPS endpoint by name."""
    base_url = provider.effective_base_url()
    if base_url is None:
        # The library's default is OpenAI, which is only right for "openai" itself.
        return provider.name == "openai"
    url = urlsplit(base_url)
    host = url.hostname or ""
    # Anthropic's compatible endpoint does not work with this library's requests.
    if provider.name == "anthropic" or host == "api.anthropic.com":
        return False
    if allow_loopback and url.scheme == "http" and host == "127.0.0.1":
        return True
    if url.scheme != "https" or url.username or "." not in host:
        return False
    if host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


def load_providers(path: Path, *, allow_loopback: bool = False) -> dict[str, ServiceProvider]:
    """Provider name -> entry, the verified ones first. *allow_loopback* is for a stub."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    extras = data.get("service") or {}
    offered = []
    for raw in data["providers"]:
        provider = ProviderConfig.model_validate(raw)
        if not _is_public(provider, allow_loopback):
            logger.info("Provider %s is not offered: no hosted HTTPS endpoint", provider.name)
            continue
        extra = extras.get(provider.name) or {}
        offered.append(
            ServiceProvider(
                provider,
                label=extra.get("label", provider.name),
                verified=extra.get("verified", False),
                default_model=extra.get("default_model", ""),
            )
        )
    offered.sort(key=lambda p: (not p.verified, not p.default_model, p.label.lower()))
    if not offered:
        raise ValueError(f"no usable provider in {path}")
    return {p.config.name: p for p in offered}


def config_for(base: PipelineConfig, provider: ProviderConfig, model: str) -> PipelineConfig:
    """*base* with every agent moved to *provider* and *model*, as the service runs it.

    The service fetches the page itself, and its fetch guard disables JS rendering and
    SHACL validation: turning both off here keeps the Agents view honest.
    """
    extra_body = strip_unsupported_on_responses(
        request_extra_body(provider.name, model), provider, model
    )
    return base.model_copy(
        update={
            "agents": [
                agent.model_copy(
                    update={
                        "provider": provider.name,
                        "model": model,
                        "extra_body": extra_body,
                        "temperature": request_temperature(
                            provider.name, model, agent.temperature
                        ),
                    }
                )
                for agent in base.agents
            ],
            "providers": [provider.model_copy(update={"default": True})],
            "default_provider": provider.name,
            "enable_content_fetch": False,
            "enable_js_render_fallback": False,
            "validate_shacl_conformance": False,
            "guardrail_log_path": None,
        }
    )


def dataverse_for(
    base: DataverseExportConfig, provider: ProviderConfig, model: str, enabled: bool
) -> DataverseExportConfig:
    """*base* with its agent moved likewise; *enabled* decides the Subject call."""
    extra_body = strip_unsupported_on_responses(
        request_extra_body(provider.name, model), provider, model
    )
    agent = base.agent.model_copy(
        update={
            "provider": provider.name,
            "model": model,
            "extra_body": extra_body,
            "temperature": request_temperature(provider.name, model, base.agent.temperature),
        }
    )
    return base.model_copy(update={"agent": agent, "enabled": enabled})
