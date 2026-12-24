"""Request schemas of the POST routes. Unknown fields are rejected.

Validate with ``context={"providers": <the offered names>}``.
"""

from __future__ import annotations

import re
from metadata_enricher.exporters.registry import EXPORT_FORMATS
from metadata_enricher.ui_shared.fields import INPUT_FIELDS, REQUIRE_ONE_OF
from metadata_enricher.ui_shared.model_catalog import MODEL_ID_PATTERN
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)

# Shared input fields the service does not accept; naming one here turns it off.
EXCLUDED_FIELDS: frozenset[str] = frozenset()
SERVICE_FIELDS = tuple(f for f in INPUT_FIELDS if f.name not in EXCLUDED_FIELDS)
# The primary format is always returned; these are the ones a request may add.
EXTRA_FORMATS = tuple(f.id for f in EXPORT_FORMATS if not f.primary)

# Printable ASCII without spaces: anything else cannot be a key or go in a header.
_SECRET_PATTERN = r"^[\x21-\x7e]+$"


class ProviderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider: str

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str, info: ValidationInfo) -> str:
        if value not in (info.context or {}).get("providers", ()):
            raise ValueError("unknown provider")
        return value


class AgentsRequest(ProviderRequest):
    """``POST /agents``: the model may still be unchosen."""

    model: str = Field(default="", max_length=200, pattern=f"^$|{MODEL_ID_PATTERN}")


class KeyedRequest(ProviderRequest):
    """``POST /models``: list what the caller's key can use."""

    api_key: SecretStr

    @field_validator("api_key")
    @classmethod
    def _check_key(cls, value: SecretStr) -> SecretStr:
        return _secret(value)


class GenerateRequest(KeyedRequest):
    """``POST /generate``."""

    resource: dict[str, str | None]
    model: str = Field(max_length=200, pattern=MODEL_ID_PATTERN)
    exports: list[str] = Field(default_factory=list, max_length=len(EXPORT_FORMATS))
    # One more LLM call on the caller's key, for the Dataverse export's Subject.
    classify_subject: bool = False
    orcid_client_id: str | None = Field(default=None, max_length=200)
    orcid_client_secret: SecretStr | None = None

    @field_validator("resource")
    @classmethod
    def _check_resource(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        """Drop blank values and apply the fields' limits. Messages never echo input."""
        limits = {f.name: f.max_length for f in SERVICE_FIELDS}
        if not value.keys() <= limits.keys():
            raise ValueError("unknown field")
        clean: dict[str, str | None] = {k: v for k, v in value.items() if v and v.strip()}
        for name, limit in limits.items():
            if len(clean.get(name) or "") > limit:
                raise ValueError(f"{name}: at most {limit} characters")
        url = clean.get("url")
        if url is not None and not re.fullmatch(r"https?://\S+", url):
            raise ValueError("url: must start with http:// or https:// and have no spaces")
        if not any(name in clean for name in REQUIRE_ONE_OF):
            raise ValueError(f"give at least one of: {', '.join(REQUIRE_ONE_OF)}")
        return clean

    @field_validator("exports")
    @classmethod
    def _check_exports(cls, value: list[str]) -> list[str]:
        if not set(value) <= set(EXTRA_FORMATS):
            raise ValueError(f"must be chosen from: {', '.join(EXTRA_FORMATS)}")
        return value

    @field_validator("orcid_client_id", "orcid_client_secret", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("orcid_client_secret")
    @classmethod
    def _check_orcid_secret(cls, value: SecretStr | None) -> SecretStr | None:
        return None if value is None else _secret(value)

    @model_validator(mode="after")
    def _check(self) -> GenerateRequest:
        # A key pasted into the model field would be sent and shown as a model name.
        if self.api_key.get_secret_value() in self.model:
            raise ValueError("model: this looks like the API key")
        if (self.orcid_client_id is None) != (self.orcid_client_secret is None):
            raise ValueError("give both the ORCID client ID and secret, or neither")
        return self


def _secret(value: SecretStr) -> SecretStr:
    stripped = value.get_secret_value().strip()
    # A short minimum also keeps response scrubbing from mangling ordinary text.
    if not (8 <= len(stripped) <= 500 and re.match(_SECRET_PATTERN, stripped)):
        raise ValueError("secrets must be 8 to 500 printable ASCII characters without spaces")
    return SecretStr(stripped)
