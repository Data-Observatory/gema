"""The data shared by Visor and the public service. Needs neither UI framework."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from metadata_enricher.exporters.registry import EXPORT_FORMATS
from metadata_enricher.ui_shared.agents import BEHAVIOR_FLAGS
from metadata_enricher.ui_shared.errors import is_auth_error
from metadata_enricher.ui_shared.fields import INPUT_FIELDS, REQUIRE_ONE_OF, json_template
from metadata_enricher.ui_shared.translations import LANGUAGES, TRANSLATIONS, translate

REPO = Path(__file__).resolve().parents[1]
SHARED = sorted((REPO / "src" / "metadata_enricher" / "ui_shared").glob("*.py"))
REGISTRY = REPO / "src" / "metadata_enricher" / "exporters" / "registry.py"


def _placeholders(text: str) -> list[str]:
    return sorted(re.findall(r"\{[^{}\"]*\}", text))


def test_languages_match() -> None:
    assert set(TRANSLATIONS) == set(LANGUAGES)
    es, en = TRANSLATIONS["es"], TRANSLATIONS["en"]
    assert set(es) == set(en)
    for key in es:
        assert _placeholders(es[key]) == _placeholders(en[key]), key


def test_every_field_flag_and_format_has_its_strings() -> None:
    keys = [f.label_key for f in INPUT_FIELDS] + [f.hint_key for f in INPUT_FIELDS if f.has_hint]
    keys += [f"run.json_template.{f.name}" for f in INPUT_FIELDS if f.name != "url"]
    keys += [k for flag in BEHAVIOR_FLAGS for k in (flag.label_key, flag.tooltip_key)]
    keys += [f.label_key for f in EXPORT_FORMATS]
    for language, table in TRANSLATIONS.items():
        assert not [k for k in keys if k not in table], language
    assert set(REQUIRE_ONE_OF) <= {f.name for f in INPUT_FIELDS}
    template = json_template(lambda key, /, **kwargs: key)
    assert list(template) == [f.name for f in INPUT_FIELDS]


def test_translate_falls_back() -> None:
    assert translate("fr", "run.button.run", "en") == TRANSLATIONS["en"]["run.button.run"]
    assert translate("es", "no.such.key", "en") == "no.such.key"


def test_every_constant_key_used_by_visor_exists() -> None:
    used: dict[str, str] = {}
    for path in (REPO / "visor").rglob("*.py"):
        if "tests" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "t"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                used[node.args[0].value] = path.name
    assert used
    assert not {k: v for k, v in used.items() if k not in TRANSLATIONS["en"]}


@pytest.mark.parametrize("path", [*SHARED, REGISTRY], ids=lambda p: p.name)
def test_no_ui_or_cli_imports(path: Path) -> None:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names += [f"{node.module}.{a.name}" for a in node.names]
    forbidden = ("nicegui", "fastapi", "metadata_enricher.cli")
    assert not [n for n in names if n.startswith(forbidden)]


def test_is_auth_error() -> None:
    assert is_auth_error("Error code: 401 - No auth credentials found")
    assert not is_auth_error("Error code: 500 - boom")
