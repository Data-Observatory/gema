"""The download formats, listed once for Visor, the public service and the CLI.

A new format is one converter plus one entry in EXPORT_FORMATS (and its
``run.result.format.<id>`` string in ui_shared/translations.py).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from metadata_enricher.config.models import DataverseExportConfig, ProviderConfig
from metadata_enricher.exporters.croissant import to_croissant_json
from metadata_enricher.exporters.datacite import to_datacite_json
from metadata_enricher.exporters.dataverse import to_dataverse_json
from metadata_enricher.llm.budget import RunBudget
from metadata_enricher.output import OutputWriter
from metadata_enricher.schemas.base import Schema
from metadata_enricher.types import MetadataDocument, TokenUsage


@dataclass(frozen=True)
class ExportContext:
    """What a converter may need besides the document."""

    schema: Schema | None = None  # for cdif
    dataverse: DataverseExportConfig | None = None
    provider: ProviderConfig | None = None  # for the Dataverse Subject call; None = no call
    api_key: str | None = field(default=None, repr=False)
    isolated: bool = False  # a caller's own key, in a shared process
    budget: RunBudget | None = None


@dataclass(frozen=True)
class ExportPayload:
    data: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    token_usage: TokenUsage = field(default_factory=TokenUsage)

    def to_json(self) -> str:
        # default=str: a model_dump() payload can carry non-JSON-native scalars.
        return json.dumps(self.data, ensure_ascii=False, indent=2, default=str)


@dataclass(frozen=True)
class ExportFormat:
    id: str
    name: str  # used in messages
    filename: str
    media_type: str
    convert: Callable[[MetadataDocument, ExportContext], ExportPayload]
    primary: bool = False  # the generated CDIF document itself
    uses_llm: bool = False  # converting may make an LLM call

    @property
    def label_key(self) -> str:
        return f"run.result.format.{self.id}"


def _cdif(document: MetadataDocument, context: ExportContext) -> ExportPayload:
    if context.schema is None:
        raise ValueError("the CDIF format needs a schema")
    return ExportPayload(json.loads(OutputWriter(context.schema).format_json(document)))


def _datacite(document: MetadataDocument, context: ExportContext) -> ExportPayload:
    result = to_datacite_json(document)
    return ExportPayload(result.datacite_json, list(result.warnings))


def _croissant(document: MetadataDocument, context: ExportContext) -> ExportPayload:
    result = to_croissant_json(document)
    return ExportPayload(result.croissant_json, list(result.warnings))


def _dataverse(document: MetadataDocument, context: ExportContext) -> ExportPayload:
    if context.dataverse is None:
        raise ValueError("the Dataverse format needs its export config")
    isolated = context.isolated
    result = to_dataverse_json(
        document,
        context.dataverse,
        context.provider,
        api_key=context.api_key,
        require_api_key=isolated,
        use_cache=not isolated,
        use_client_cache=not isolated,
        budget=context.budget,
        redact_errors=isolated,
    )
    return ExportPayload(result.dataset_json, list(result.warnings), result.token_usage)


# In display order.
EXPORT_FORMATS: tuple[ExportFormat, ...] = (
    ExportFormat("cdif", "CDIF", "metadata.jsonld", "application/ld+json", _cdif, primary=True),
    ExportFormat("datacite", "DataCite", "datacite.json", "application/json", _datacite),
    ExportFormat("croissant", "Croissant", "croissant.json", "application/json", _croissant),
    ExportFormat(
        "dataverse",
        "Dataverse",
        "dataverse_dataset.json",
        "application/json",
        _dataverse,
        uses_llm=True,
    ),
)


def available_formats(context: ExportContext) -> list[ExportFormat]:
    """The formats *context* can produce: Dataverse needs its export config."""
    return [f for f in EXPORT_FORMATS if f.id != "dataverse" or context.dataverse is not None]
