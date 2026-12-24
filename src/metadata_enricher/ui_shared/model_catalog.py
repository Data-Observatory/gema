"""The model ids a provider offers, from its ``GET {base_url}/models``.

Every provider in this project is treated as OpenAI-API-compatible (see
llm/factory.py -- ProviderConfig has no per-provider auth-scheme field), so
this uses Bearer auth.

Best-effort only: a provider without the endpoint, or with no key yet, just
means no suggestions -- both UIs still accept a model id typed by hand.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from metadata_enricher.config.models import ProviderConfig
from metadata_enricher.llm.budget import RunBudget, activate, run_bounded
from metadata_enricher.redaction import SafeError

DEFAULT_BASE_URL = "https://api.openai.com/v1"

# What a model id may look like (OpenRouter "~org/name", Fireworks "accounts/a/models/b",
# Hugging Face "org/name:provider", ...).
MODEL_ID_PATTERN = r"^[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,199}$"
_MAX_LISTING_BYTES = 5_000_000
_MAX_MODELS = 2_000


class ModelListingError(SafeError):
    """An isolated listing failed. Carries the HTTP status, never the response."""

    def __init__(self, reason: str, status_code: int | None = None) -> None:
        super().__init__(reason if status_code is None else f"{reason} (HTTP {status_code})")
        self.status_code = status_code


def _model_ids(payload: Any) -> list[str]:
    # Most answer {"data": [...]}; some (Together) a bare list.
    entries = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return []
    return sorted({str(e["id"]) for e in entries if isinstance(e, dict) and "id" in e})


def fetch_provider_models(
    provider: ProviderConfig,
    api_key: str | None,
    *,
    timeout: float = 10.0,
    isolated: bool = False,
) -> list[str]:
    """Model ids from *provider*'s own `/models` endpoint. Raises on any
    network/HTTP failure -- the caller decides how to surface that.

    *isolated* is for a process shared by strangers: no redirects, no proxy or
    netrc from the environment, a bounded size and total time, and only
    well-formed ids. Raises ``ModelListingError`` or ``httpx.HTTPError``.
    """
    url = (provider.effective_base_url() or DEFAULT_BASE_URL).rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    if not isolated:
        response = httpx.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        return _model_ids(response.json())

    with activate(RunBudget(None, timeout)):
        payload = run_bounded(lambda: _read_listing(url, headers, timeout), "gema-models")
    pattern = re.compile(MODEL_ID_PATTERN)
    return [m for m in _model_ids(payload) if pattern.fullmatch(m)][:_MAX_MODELS]


def _read_listing(url: str, headers: dict[str, str], timeout: float) -> Any:
    deadline = time.monotonic() + timeout
    # Uncompressed only, so the size limit bounds what is held in memory.
    headers = {**headers, "Accept-Encoding": "identity"}
    body = bytearray()
    with (
        httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client,
        client.stream("GET", url, headers=headers) as response,
    ):
        if response.status_code != 200:
            raise ModelListingError("model listing refused", response.status_code)
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ModelListingError("model listing came compressed")
        for chunk in response.iter_raw():
            body += chunk
            if len(body) > _MAX_LISTING_BYTES:
                raise ModelListingError("model listing too large")
            if time.monotonic() > deadline:
                raise ModelListingError("model listing too slow")
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise ModelListingError("model listing is not JSON") from None
