"""The export registry: every format equals its exporter called directly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from metadata_enricher.config.models import ProviderConfig
from metadata_enricher.exporters import (
    EXPORT_FORMATS,
    ExportContext,
    available_formats,
    load_dataverse_export_config,
    to_croissant_json,
    to_datacite_json,
    to_dataverse_json,
)
from metadata_enricher.llm.budget import RunBudget
from metadata_enricher.output import OutputWriter
from metadata_enricher.schemas import get_registry
from metadata_enricher.types import MetadataDocument

REPO = Path(__file__).resolve().parents[1]
FORMATS = {f.id: f for f in EXPORT_FORMATS}


@pytest.fixture
def document() -> MetadataDocument:
    return MetadataDocument(
        fields={"schema:description": "Ñandú.", "schema:name": "A dataset", "@id": "x"}
    )


@pytest.fixture
def context() -> ExportContext:
    return ExportContext(
        schema=get_registry().get("cdif-discovery"),
        dataverse=load_dataverse_export_config(REPO / "config" / "dataverse_export.yaml"),
    )


def test_order_and_files() -> None:
    assert [(f.id, f.filename) for f in EXPORT_FORMATS] == [
        ("cdif", "metadata.jsonld"),
        ("datacite", "datacite.json"),
        ("croissant", "croissant.json"),
        ("dataverse", "dataverse_dataset.json"),
    ]


def test_dataverse_needs_its_config(context: ExportContext) -> None:
    assert [f.id for f in available_formats(context)] == list(FORMATS)
    assert "dataverse" not in [f.id for f in available_formats(ExportContext())]


def test_formats_equal_their_exporters(document: MetadataDocument, context: ExportContext) -> None:
    assert context.schema is not None and context.dataverse is not None
    written = OutputWriter(context.schema).format_json(document)
    assert FORMATS["cdif"].convert(document, context).to_json() == written
    assert FORMATS["datacite"].convert(document, context).data == (
        to_datacite_json(document).datacite_json
    )
    assert FORMATS["croissant"].convert(document, context).data == (
        to_croissant_json(document).croissant_json
    )
    direct = to_dataverse_json(document, context.dataverse, None)
    converted = FORMATS["dataverse"].convert(document, context)
    assert (converted.data, converted.warnings) == (direct.dataset_json, direct.warnings)
    assert json.loads(converted.to_json()) == direct.dataset_json


@pytest.mark.parametrize("isolated", [False, True])
def test_isolated_passes_the_safety_arguments(
    isolated: bool, document: MetadataDocument, context: ExportContext
) -> None:
    provider = ProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key_env="P_KEY")
    budget = RunBudget(1, 5)
    calls: list[dict[str, Any]] = []

    def fake(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return to_dataverse_json(args[0], args[1], None)

    full = ExportContext(
        dataverse=context.dataverse,
        provider=provider,
        api_key="a-secret-key",
        isolated=isolated,
        budget=budget,
    )
    with patch("metadata_enricher.exporters.registry.to_dataverse_json", fake):
        FORMATS["dataverse"].convert(document, full)

    assert calls == [
        {
            "api_key": "a-secret-key",
            "require_api_key": isolated,
            "use_cache": not isolated,
            "use_client_cache": not isolated,
            "budget": budget,
            "redact_errors": isolated,
        }
    ]
    assert "a-secret-key" not in repr(full)
