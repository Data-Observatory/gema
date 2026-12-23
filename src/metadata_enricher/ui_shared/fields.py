"""The input fields of one resource, as both UIs offer them."""

from __future__ import annotations

from dataclasses import dataclass

from metadata_enricher.ui_shared.translations import Translate


@dataclass(frozen=True)
class InputField:
    name: str
    max_length: int  # enforced by the public service only; Visor accepts any length
    multiline: bool = False
    # Grayed example text, never a prefilled value. Left untranslated on purpose:
    # illustrative filler, not instructional copy.
    placeholder: str | None = None
    has_hint: bool = False

    @property
    def label_key(self) -> str:
        return f"run.field.{self.name}"

    @property
    def hint_key(self) -> str | None:
        return f"run.field.{self.name}.hint" if self.has_hint else None


INPUT_FIELDS: tuple[InputField, ...] = (
    InputField("url", 2000, placeholder="https://example.org/dataset/rainfall-2024"),
    InputField("title", 500, placeholder="Annual Rainfall Measurements 2024"),
    InputField(
        "description",
        5000,
        placeholder="Monthly rainfall totals by station, national weather service.",
    ),
    InputField("doi", 200, placeholder="10.5880/GFZ.2.4.2021.001"),
    InputField("publisher", 500, placeholder="Servicio Meteorológico Nacional"),
    InputField("frequency", 200, placeholder="Monthly"),
    # Same limit as FetchGuard.max_content_chars.
    InputField("fetched_content", 100_000, has_hint=True),
    InputField(
        "context_hints",
        2000,
        multiline=True,
        placeholder=(
            "Published in 2024. Contains 3 data files (CSV, XLSX, PDF). "
            "4 authors listed in the source repository, not mentioned on the page."
        ),
        has_hint=True,
    ),
)

# A resource needs at least one of these.
REQUIRE_ONE_OF: tuple[str, ...] = ("url", "title", "description")


def json_template(t: Translate) -> dict[str, str]:
    """The example object shown beside the paste box, keys in form order."""
    return {
        f.name: "https://example.org/dataset"
        if f.name == "url"
        else t(f"run.json_template.{f.name}")
        for f in INPUT_FIELDS
    }
