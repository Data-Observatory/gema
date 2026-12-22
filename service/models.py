"""Request schema of ``POST /generate``. Unknown fields are rejected."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from service.menu import MENU

ExportFormat = Literal["datacite", "croissant"]

# Printable ASCII without spaces: anything else cannot be a key or go in a header.
_SECRET_PATTERN = r"^[\x21-\x7e]+$"


class Resource(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(min_length=1, max_length=2000, pattern=r"^https?://\S+$")
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=5000)
    doi: str | None = Field(default=None, max_length=200)
    context_hints: str | None = Field(default=None, max_length=2000)


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    resource: Resource
    provider: str
    model: str
    api_key: SecretStr
    exports: list[ExportFormat] = Field(default_factory=list, max_length=2)
    orcid_client_id: str | None = Field(default=None, max_length=200)
    orcid_client_secret: SecretStr | None = None

    @field_validator("api_key")
    @classmethod
    def _check_key(cls, value: SecretStr) -> SecretStr:
        return _secret(value)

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
        entry = MENU.get(self.provider)
        if entry is None or entry.model != self.model:
            raise ValueError("provider and model must be one of the menu entries")
        if (self.orcid_client_id is None) != (self.orcid_client_secret is None):
            raise ValueError("give both the ORCID client ID and secret, or neither")
        return self


def _secret(value: SecretStr) -> SecretStr:
    stripped = value.get_secret_value().strip()
    # A short minimum also keeps response scrubbing from mangling ordinary text.
    if not (8 <= len(stripped) <= 500 and re.match(_SECRET_PATTERN, stripped)):
        raise ValueError("secrets must be 8 to 500 printable ASCII characters without spaces")
    return SecretStr(stripped)
