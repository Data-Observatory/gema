"""Tests for metadata_enricher.ui_shared.model_catalog — real per-provider model-list fetching."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from metadata_enricher.config.models import ProviderConfig
from metadata_enricher.ui_shared.model_catalog import ModelListingError, fetch_provider_models


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=httpx.Request("GET", "http://x"), response=self)  # type: ignore[arg-type]


class TestFetchProviderModels:
    def test_returns_sorted_ids_from_data_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured = {}

        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            captured["url"] = url
            captured["headers"] = headers
            return _FakeResponse({"data": [{"id": "gpt-4o"}, {"id": "gpt-3.5"}]})

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="openai", base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY")

        result = fetch_provider_models(provider, "sk-test")

        assert result == ["gpt-3.5", "gpt-4o"]
        assert captured["url"] == "https://api.openai.com/v1/models"
        assert captured["headers"] == {"Authorization": "Bearer sk-test"}

    def test_defaults_base_url_when_provider_has_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured = {}

        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            captured["url"] = url
            return _FakeResponse({"data": []})

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="openai", base_url=None, api_key_env="OPENAI_API_KEY")

        fetch_provider_models(provider, "sk-test")

        assert captured["url"] == "https://api.openai.com/v1/models"

    def test_anthropic_without_base_url_is_listed_at_anthropic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = {}

        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            captured["url"] = url
            return _FakeResponse({"data": []})

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="anthropic", base_url=None, api_key_env="ANTHROPIC_API_KEY")

        fetch_provider_models(provider, "sk-test")

        assert captured["url"] == "https://api.anthropic.com/v1/models"

    def test_no_auth_header_when_no_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured = {}

        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            captured["headers"] = headers
            return _FakeResponse({"data": []})

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="openrouter", base_url="https://openrouter.ai/api/v1", api_key_env="X")

        fetch_provider_models(provider, None)

        assert captured["headers"] == {}

    def test_raises_on_http_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            return _FakeResponse({}, status_code=401)

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="openai", base_url=None, api_key_env="OPENAI_API_KEY")

        with pytest.raises(httpx.HTTPStatusError):
            fetch_provider_models(provider, "bad-key")

    def test_ignores_malformed_entries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_get(url: str, headers: dict, timeout: float) -> _FakeResponse:
            return _FakeResponse({"data": [{"id": "gpt-4o"}, "not-a-dict", {"no_id": True}]})

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = ProviderConfig(name="openai", base_url=None, api_key_env="OPENAI_API_KEY")

        assert fetch_provider_models(provider, "sk-test") == ["gpt-4o"]


class TestIsolatedListing:
    """The bring-your-own-key service's mode, against a local server."""

    def _serve(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        seen: list[dict[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - name set by http.server
                seen.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        provider = ProviderConfig(
            name="p", base_url=f"http://127.0.0.1:{server.server_address[1]}/v1", api_key_env="X"
        )
        return server, provider, seen

    def test_keeps_only_well_formed_ids(self) -> None:
        ids = ["~org/a-latest", "accounts/x/models/y", "bad id", "<b>", "x" * 201]
        body = json.dumps([{"id": i} for i in ids]).encode()
        server, provider, seen = self._serve(200, body)
        try:
            models = fetch_provider_models(provider, "sk-test", isolated=True)
        finally:
            server.shutdown()
        assert models == ["accounts/x/models/y", "~org/a-latest"]
        assert seen[0]["authorization"] == "Bearer sk-test"

    def test_redirect_is_not_followed(self) -> None:
        other, other_provider, other_seen = self._serve(200, b'{"data": []}')
        location = f"{other_provider.base_url}/models"
        server, provider, _ = self._serve(307, b"", {"location": location})
        try:
            with pytest.raises(ModelListingError) as error:
                fetch_provider_models(provider, "sk-test", isolated=True)
        finally:
            server.shutdown()
            other.shutdown()
        assert error.value.status_code == 307
        assert not other_seen

    @pytest.mark.parametrize(
        ("body", "headers"),
        [
            (b"x" * 5_000_001, None),
            (b"not json", None),
            (b"[" * 200_000, None),
            (b"{}", {"content-encoding": "gzip"}),
        ],
    )
    def test_rejects_oversized_or_malformed(
        self, body: bytes, headers: dict[str, str] | None
    ) -> None:
        server, provider, _ = self._serve(200, body, headers)
        try:
            with pytest.raises(ModelListingError):
                fetch_provider_models(provider, "sk-test", isolated=True)
        finally:
            server.shutdown()

    def test_ignores_environment_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("NO_PROXY", raising=False)
        server, provider, seen = self._serve(200, b'{"data": [{"id": "m"}]}')
        try:
            assert fetch_provider_models(provider, "sk-test", isolated=True) == ["m"]
        finally:
            server.shutdown()
