"""Tests for RunOptions: the opt-in settings for a shared, bring-your-own-key process."""

from __future__ import annotations

import json
import logging
import stat
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from metadata_enricher.agents.registry import AgentRegistry
from metadata_enricher.cache import CacheManager
from metadata_enricher.config.models import AgentConfig, PipelineConfig, ProviderConfig
from metadata_enricher.enrichers.identifier_resolver import IdentifierResolver
from metadata_enricher.exporters.dataverse import to_dataverse_json
from metadata_enricher.llm import factory
from metadata_enricher.llm.factory import MissingApiKeyError, create_llm_client, reset_client_cache
from metadata_enricher.orchestrator import Orchestrator, ProgressEvent
from metadata_enricher.pipeline import Pipeline
from metadata_enricher.run_options import RunOptions
from metadata_enricher.types import MetadataDocument, ResourceDescription

PROVIDER = ProviderConfig(name="p", api_key_env="GEMA_TEST_KEY")


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_client_cache()
    monkeypatch.setenv("GEMA_TEST_KEY", "operator-key")


def _config(*agent_ids: str, **extra: Any) -> PipelineConfig:
    return PipelineConfig(
        schema_name="cdif-discovery",
        providers=[PROVIDER],
        agents=[
            AgentConfig(
                id=aid,
                name=aid,
                provider="p",
                model="m",
                fields=["schema_name"],
                prompt="{title}",
            )
            for aid in (agent_ids or ("a1",))
        ],
        validate_pids_live=False,
        **extra,
    )


def _keys(client: Any) -> str:
    while hasattr(client, "inner") or hasattr(client, "_inner"):
        client = getattr(client, "inner", None) or client._inner
    return str(client._raw_client.api_key)


class _Source:
    def list_sources(self, pattern: str) -> list[str]:
        return ["one"]

    def fetch(self, source: str) -> ResourceDescription:
        return ResourceDescription(title="Secret Title", url="https://user.example/secret")


@pytest.mark.parametrize("key", [None, "", "   "])
def test_require_api_key_never_reads_environment(key: str | None) -> None:
    with pytest.raises(MissingApiKeyError):
        create_llm_client(PROVIDER, "m", api_key=key, require_api_key=True, use_cache=False)


def test_client_cache_can_be_bypassed() -> None:
    a = create_llm_client(PROVIDER, "m", api_key="k", use_cache=False, use_client_cache=False)
    b = create_llm_client(PROVIDER, "m", api_key="k", use_cache=False, use_client_cache=False)
    assert a is not b
    assert factory._client_cache == {}


def test_public_service_preset() -> None:
    options = RunOptions.public_service(api_keys={"p": "user-key"})
    assert not options.use_response_cache and not options.use_client_cache
    assert options.require_explicit_keys and options.guard_fetch and options.redact_errors
    assert options.max_llm_requests and options.deadline_seconds
    assert "user-key" not in repr(options)


def test_per_run_key_reaches_every_agent_without_caches() -> None:
    seen: list[str] = []
    real = AgentRegistry._build_agents

    def spy(self: AgentRegistry) -> None:
        real(self)
        seen.extend(_keys(a._llm_client) for a in self._agents.values())

    options = RunOptions.public_service(api_keys={"p": "user-key"})
    with (
        patch.object(AgentRegistry, "_build_agents", spy),
        patch.object(Orchestrator, "run", return_value=[]),
        patch.object(factory, "CacheManager", side_effect=AssertionError("cache used")),
    ):
        Pipeline(_config("a1", "a2"), options=options).run(_Source())
    assert seen == ["user-key", "user-key"]
    assert factory._client_cache == {}


def test_missing_run_key_fails_the_resource() -> None:
    options = RunOptions.public_service(api_keys={})
    result = Pipeline(_config(), options=options).run(_Source())[0]
    assert not result.success
    assert "No API key supplied for provider 'p'" in (result.error or "")


def test_options_reject_custom_llm_factory() -> None:
    with pytest.raises(ValueError, match="llm_factory"):
        Pipeline(_config(), llm_factory=create_llm_client, options=RunOptions.public_service({}))


class _FailingClient:
    model = "m"

    def complete(self, prompt: str, response_model: type[BaseModel], **kwargs: Any) -> BaseModel:
        raise RuntimeError("bad key sk-secret for https://user.example/secret")

    def complete_raw(self, prompt: str, **kwargs: Any) -> str:
        return ""


def test_redacted_run_returns_and_logs_no_provider_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _config("a1", "a2")
    with caplog.at_level(logging.DEBUG):
        result = Pipeline(
            config,
            llm_factory=lambda *a, **k: _FailingClient(),
            options=RunOptions(redact_errors=True),
        ).run(_Source())[0]
    assert result.error == "All agents failed: RuntimeError"
    for leaked in ("sk-secret", "user.example", "Secret Title"):
        assert leaked not in caplog.text


class _Output(BaseModel):
    schema_name: str = "x"


class _SlowClient:
    model = "m"

    def __init__(self, release: threading.Event) -> None:
        self.release = release

    def complete(self, prompt: str, response_model: type[BaseModel], **kwargs: Any) -> BaseModel:
        self.release.wait(10)
        return _Output()

    def complete_raw(self, prompt: str, **kwargs: Any) -> str:
        return ""


def test_deadline_returns_and_reports_stragglers() -> None:
    release = threading.Event()
    start = time.monotonic()
    with patch("metadata_enricher.pipeline.create_llm_client", lambda *a, **k: _SlowClient(release)):
        result = Pipeline(_config(), options=RunOptions(deadline_seconds=0.3)).run(_Source())[0]
    release.set()
    assert time.monotonic() - start < 3
    assert "deadline" in (result.error or "").lower()
    assert result.alive_workers


def test_progress_events() -> None:
    release = threading.Event()
    release.set()
    events: list[ProgressEvent] = []

    def on_progress(event: ProgressEvent) -> None:
        events.append(event)
        raise RuntimeError("a broken callback must not fail the run")

    result = Pipeline(
        _config("a1", "a2"),
        llm_factory=lambda *a, **k: _SlowClient(release),
        on_progress=on_progress,
    ).run(_Source())[0]
    assert result.success
    assert [e.kind for e in events] == [
        "wave_started",
        "agent_finished",
        "agent_finished",
        "wave_finished",
    ]
    assert {e.agent_id for e in events[1:3]} == {"a1", "a2"}
    assert all(e.wave == 1 and e.total_waves == 1 and e.ok for e in events)


def test_dataverse_export_takes_explicit_key() -> None:
    from metadata_enricher.config.models import DataverseExportConfig

    export = DataverseExportConfig.model_validate(
        {
            "enabled": True,
            "agent": {
                "id": "subject",
                "name": "subject",
                "provider": "p",
                "model": "m",
                "fields": ["subject"],
                "prompt": "x",
            },
        }
    )
    with pytest.raises(MissingApiKeyError):
        to_dataverse_json(MetadataDocument(), export, PROVIDER, require_api_key=True)


def test_cache_dir_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMA_CACHE_DIR", str(tmp_path))
    CacheManager().set("k", {"a": 1})
    IdentifierResolver().close()
    assert (tmp_path / "cache.db").exists()
    assert (tmp_path / "identifiers").is_dir()


def test_unwritable_cache_dir_degrades(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    monkeypatch.setenv("GEMA_CACHE_DIR", str(locked / "gema"))
    try:
        manager = CacheManager()
        manager.set("k", {"a": 1})
        assert manager.get("k") is None
        resolver = IdentifierResolver(ror_client=_NoHit(), isni_client=_NoHit())
        assert resolver.resolve("Some Org") is None
    finally:
        locked.chmod(stat.S_IRWXU)


class _NoHit:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


def test_default_options_change_nothing() -> None:
    options = RunOptions()
    assert options.use_response_cache and options.use_client_cache
    assert not (options.require_explicit_keys or options.guard_fetch or options.redact_errors)
    assert options.max_llm_requests is None and options.deadline_seconds is None
    assert json.dumps(options.api_keys) == "null"
