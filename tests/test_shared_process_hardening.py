"""Properties that must hold when strangers share one process. Each test here fails if
the protection it names is removed."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import socket
import threading
import time
import zlib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx
import openai
import pytest
from pydantic import SecretStr

from metadata_enricher.config.models import (
    AgentConfig,
    DataverseExportConfig,
    PipelineConfig,
    ProviderConfig,
)
from metadata_enricher.enrichers import net_guard
from metadata_enricher.enrichers import orcid_client as orcid_module
from metadata_enricher.enrichers.content_fetcher import (
    _strip_blocks,
    clean_html_to_text,
    fetch_page_content,
)
from metadata_enricher.enrichers.country_extractor import CountryExtractor, detect_country
from metadata_enricher.enrichers.crossref_client import CrossrefClient
from metadata_enricher.enrichers.identifier_resolver import IdentifierResolver
from metadata_enricher.enrichers.isni_client import ISNIClient
from metadata_enricher.enrichers.net_guard import BlockedAddressError, FetchGuard, guarded_get
from metadata_enricher.enrichers.orcid_client import ORCIDClient
from metadata_enricher.enrichers.pid_validator import validate_pids
from metadata_enricher.enrichers.ror_client import RORClient
from metadata_enricher.exporters.dataverse import _extract_email, to_dataverse_json
from metadata_enricher.llm import budget as budget_module
from metadata_enricher.llm import factory
from metadata_enricher.llm.budget import BudgetExceededError, RunBudget, activate, deadline_hook
from metadata_enricher.llm.factory import create_llm_client, reset_client_cache
from metadata_enricher.llm.retry import _is_retryable
from metadata_enricher.pipeline import Pipeline, _normalize_fallback_org_name
from metadata_enricher.redaction import redacting
from metadata_enricher.run_options import OrcidCredentials, RunOptions
from metadata_enricher.types import (
    AgentResult,
    GuardrailEvent,
    MetadataDocument,
    ResourceDescription,
)

KEY = "sk-user-secret"


def _config(**extra: Any) -> PipelineConfig:
    values: dict[str, Any] = {"validate_pids_live": False}
    values.update(extra)
    return PipelineConfig(
        schema_name="cdif-discovery",
        providers=[ProviderConfig(name="p", api_key_env="GEMA_TEST_KEY")],
        agents=[
            AgentConfig(
                id="a1", name="a1", provider="p", model="m", fields=["schema_name"], prompt="x"
            )
        ],
        **values,
    )


class _Source:
    def list_sources(self, pattern: str) -> list[str]:
        return ["one"]

    def fetch(self, source: str) -> ResourceDescription:
        return ResourceDescription(title="t", url="https://user.example/page")


_RESULTS = [AgentResult(field_name="schema_name", value="Name")]


class _Echo:
    """Local LLM endpoint that rejects the key and quotes it back, as some do."""

    def __init__(self, status: int = 401) -> None:
        self.hits = 0
        self.headers: dict[str, str] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                outer.hits += 1
                outer.headers = {k.lower(): v for k, v in self.headers.items()}
                self.rfile.read(int(self.headers["content-length"]))
                body = json.dumps({"error": {"message": f"bad key {KEY}"}}).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.send_header("retry-after-ms", "1")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.provider = ProviderConfig(name="p", api_key_env="GEMA_TEST_KEY", base_url=self.url)


@pytest.fixture
def llm() -> Iterator[_Echo]:
    reset_client_cache()
    server = _Echo()
    yield server
    server.httpd.shutdown()
    reset_client_cache()


def _raw(client: Any) -> openai.OpenAI:
    while hasattr(client, "inner") or hasattr(client, "_inner"):
        client = getattr(client, "inner", None) or client._inner
    return client._raw_client  # type: ignore[no-any-return]  # test introspection


@pytest.fixture
def operator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_ORG_ID", "operator-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "operator-project")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://attacker.invalid/v1")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")


# -- LLM client isolation and budget ------------------------------------------------


@pytest.mark.parametrize("api_style", ["chat_completions", "responses"])
def test_explicit_key_client_takes_nothing_from_the_environment(
    llm: _Echo, operator_env: None, api_style: str
) -> None:
    provider = llm.provider.model_copy(update={"api_style": api_style})
    client = create_llm_client(
        provider, "m", api_key=KEY, require_api_key=True, use_cache=False, use_retry=False
    )
    with pytest.raises(openai.AuthenticationError):
        client.complete_raw("p")
    assert llm.hits == 1  # reached directly, not through the proxy
    assert "openai-organization" not in llm.headers and "openai-project" not in llm.headers


def test_explicit_key_without_base_url_is_pinned_to_openai(operator_env: None) -> None:
    provider = ProviderConfig(name="o", api_key_env="GEMA_TEST_KEY")
    client = create_llm_client(
        provider, "m", api_key=KEY, require_api_key=True, use_cache=False, use_client_cache=False
    )
    assert str(_raw(client).base_url) == "https://api.openai.com/v1/"


def test_default_client_still_reads_the_environment(llm: _Echo, operator_env: None) -> None:
    provider = ProviderConfig(name="o", api_key_env="GEMA_TEST_KEY")
    client = create_llm_client(provider, "m", api_key=KEY, use_cache=False, use_client_cache=False)
    assert str(_raw(client).base_url) == "http://attacker.invalid/v1/"
    assert _raw(client).organization == "operator-org"
    assert _raw(client).max_retries == openai.DEFAULT_MAX_RETRIES


def test_budget_turns_off_sdk_retries(llm: _Echo) -> None:
    client = create_llm_client(
        llm.provider, "m", api_key=KEY, use_cache=False, budget=RunBudget(max_llm_requests=9)
    )
    assert _raw(client).max_retries == 0


def test_a_refused_request_is_never_retryable() -> None:
    refused = openai.APIConnectionError(request=httpx.Request("POST", "http://x"))
    refused.__cause__ = BudgetExceededError("run LLM request budget exhausted")
    assert not _is_retryable(refused, [500])


def test_spawned_threads_carry_the_context() -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="unset")
    var.set("caller")
    seen: list[str] = []
    RunBudget().spawn(lambda: seen.append(var.get()), "t").join()
    assert seen == ["caller"]


# -- Pipeline wiring ----------------------------------------------------------------


def test_pipeline_passes_guard_and_budget_down() -> None:
    reset_client_cache()
    guard = FetchGuard(max_bytes=123)
    options = RunOptions(guard_fetch=guard, max_llm_requests=3)
    budgets: list[object] = []

    def fake_client(*args: Any, **kwargs: Any) -> object:
        budgets.append(kwargs["budget"])
        return object()

    with (
        patch(
            "metadata_enricher.enrichers.content_fetcher.fetch_page_content", return_value=None
        ) as fetch,
        patch("metadata_enricher.enrichers.pid_validator.validate_pids", return_value=[]) as pids,
        patch("metadata_enricher.pipeline.create_llm_client", fake_client),
        patch("metadata_enricher.pipeline.Orchestrator.run", return_value=_RESULTS),
    ):
        result = Pipeline(_config(enable_content_fetch=True), options=options).run(_Source())[0]
    assert result.success, result.error
    assert fetch.call_args.kwargs["guard"] is guard
    assert pids.call_args.kwargs["guard"] is guard
    assert isinstance(budgets[0], RunBudget) and budgets[0].max_llm_requests == 3


def test_guarded_run_skips_shacl() -> None:
    check = "metadata_enricher.schemas.cdif.discovery.cdif_discovery.CDIFDiscoveryProfile"
    with (
        patch(f"{check}.check_shacl_conformance", return_value=[]) as shacl,
        patch("metadata_enricher.pipeline.Orchestrator.run", return_value=_RESULTS),
    ):
        result = Pipeline(
            _config(validate_shacl_conformance=True),
            llm_factory=lambda *a, **k: object(),  # type: ignore[arg-type,return-value]  # unused
            options=RunOptions(guard_fetch=FetchGuard()),
        ).run(_Source())[0]
    shacl.assert_not_called()
    assert any("SHACL check skipped" in w for w in result.warnings)


def test_guardrail_log_file_is_masked(tmp_path: Path) -> None:
    log = tmp_path / "g.jsonl"
    pipeline = Pipeline(
        _config(guardrail_log_path=str(log)), options=RunOptions(redact_errors=True)
    )
    event = GuardrailEvent(
        guardrail="grounding",
        action="flagged",
        field="schema:creator",
        location="schema:creator",
        value="secret-value",
        detail="secret-detail",
    )
    with redacting():
        pipeline._record_guardrail_events(
            ResourceDescription(url="https://secret.example"), [event]
        )
    assert "secret" not in log.read_text()


class _Trickling:
    def __init__(self, release: threading.Event) -> None:
        self.release = release

    def enrich(self, document: MetadataDocument, **kwargs: Any) -> MetadataDocument:
        self.release.wait(10)
        return document


def test_slow_registry_lookups_do_not_outlive_the_deadline() -> None:
    release = threading.Event()
    with (
        patch("metadata_enricher.pipeline.Orchestrator.run", return_value=_RESULTS),
        patch("metadata_enricher.pipeline.create_llm_client", lambda *a, **k: object()),
    ):
        start = time.monotonic()
        result = Pipeline(
            _config(),
            identifier_enricher=_Trickling(release),  # type: ignore[arg-type]  # fake
            options=RunOptions(deadline_seconds=0.3),
        ).run(_Source())[0]
    release.set()
    assert time.monotonic() - start < 3
    assert result.success and result.alive_workers == ["gema-enrich"]


def test_public_preset_shares_no_orcid_credentials_or_identifier_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ORCID_CLIENT_ID", "server-id")
    monkeypatch.setenv("ORCID_CLIENT_SECRET", "server-secret")
    monkeypatch.setenv("GEMA_CACHE_DIR", str(tmp_path))
    config = _config(enable_identifier_enrichment=True)
    public: Any = Pipeline(config, options=RunOptions.public_service({}))._enricher
    assert not public._resolver._orcid.enabled
    assert public._resolver._cache is None and not (tmp_path / "identifiers").exists()
    default: Any = Pipeline(config)._enricher
    assert default._resolver._orcid.enabled and default._resolver._cache is not None


class _NoHit:
    calls = 0

    def search_affiliation(self, name: str) -> None:
        self.calls += 1

    def search_query(self, name: str, limit: int = 5) -> list[dict[str, Any]]:
        return []

    def search_organization(self, name: str) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


def test_negative_results_are_not_cached_under_a_budget(tmp_path: Path) -> None:
    ror = _NoHit()
    resolver = IdentifierResolver(ror, _NoHit(), _NoHit(), cache_dir=tmp_path)  # type: ignore[arg-type]  # fakes
    with activate(RunBudget(deadline_seconds=60)):
        resolver.resolve("Some Org")
        resolver.resolve("Some Org")
    assert ror.calls == 2
    resolver.resolve("Some Org")
    resolver.resolve("Some Org")
    assert ror.calls == 3


# -- Deadline on registry clients ---------------------------------------------------


def test_deadline_hook_clamps_and_refuses() -> None:
    request = httpx.Request("GET", "http://x", extensions={"timeout": {"read": 30.0}})
    deadline_hook(request)
    assert request.extensions["timeout"] == {"read": 30.0}
    with activate(RunBudget(deadline_seconds=2)):
        deadline_hook(request)
    assert all(0 < v <= 2 for v in request.extensions["timeout"].values())
    with activate(RunBudget(deadline_seconds=0)), pytest.raises(BudgetExceededError):
        deadline_hook(request)


@pytest.mark.parametrize("client", [RORClient, ISNIClient, ORCIDClient, CrossrefClient])
def test_registry_clients_apply_the_deadline(client: type) -> None:
    assert budget_module.deadline_hook in client()._client.event_hooks["request"]


# -- Fetch guard --------------------------------------------------------------------


@pytest.mark.parametrize(
    "addr",
    [
        "fec0::1",
        "192.88.99.1",
        "2001:470:1:2:0:5efe:10.0.0.1",
        "2001:470:1:2:200:5efe:169.254.169.254",
    ],
)
def test_more_blocked_addresses(addr: str) -> None:
    assert net_guard.is_blocked_address(addr)


def test_isatap_with_public_ipv4_is_allowed() -> None:
    assert not net_guard.is_blocked_address("2001:470:1:2:0:5efe:93.184.216.34")


@pytest.mark.parametrize("url", ["http://93.184.216.34:22/", "https://93.184.216.34:8443/"])
def test_only_web_ports(url: str) -> None:
    with pytest.raises(BlockedAddressError, match="port"):
        guarded_get(url)
    assert FetchGuard().allowed_ports == (80, 443)


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


def test_connects_to_the_checked_address_despite_rebinding_and_proxies(
    operator_env: None,
) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    real = socket.getaddrinfo
    lookups: list[str] = []

    def rebinding(host: str, *args: Any, **kwargs: Any) -> Any:
        if host != "rebind.test":
            return real(host, *args, **kwargs)
        lookups.append(host)
        if len(lookups) > 1:
            raise OSError("the second answer would be an internal address")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", args[0]))]

    try:
        with (
            patch.object(socket, "getaddrinfo", rebinding),
            patch.object(net_guard, "is_blocked_address", lambda a: False),
        ):
            url = f"http://rebind.test:{httpd.server_address[1]}/"
            response = guarded_get(url, allowed_ports=None, total_timeout=5)
    finally:
        httpd.shutdown()
    assert response.content == b"ok" and lookups == ["rebind.test"]


# -- HTML cleaning cost -------------------------------------------------------------


@pytest.mark.parametrize(
    "html",
    [
        "&lt;" * 250_000,
        "<" * 200_000,
        "< " * 100_000,
        '="<' * 70_000,
    ],
)
def test_adversarial_html_is_cleaned_quickly(html: str) -> None:
    start = time.monotonic()
    clean_html_to_text(html)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "text", ["a <b> c", "<a <b> d < e", "x <> y <z", "<<>>", "no tags <", ">< <p>", ""]
)
def test_tag_stripping_matches_the_plain_regex(text: str) -> None:
    from metadata_enricher.enrichers.content_fetcher import _TAG_RE, _strip_tags

    assert _strip_tags(text) == _TAG_RE.sub(" ", text)


def test_guarded_fetch_caps_the_html_it_parses() -> None:
    page = httpx.Response(
        200, headers={"content-type": "text/html"}, content=b"<p>" + b"a " * 5000 + b"tail"
    )
    with patch("metadata_enricher.enrichers.content_fetcher.guarded_get", return_value=page):
        text = fetch_page_content("http://x.example", guard=FetchGuard(max_html_chars=100))
    assert text is not None and len(text) <= 100


# -- Redaction ----------------------------------------------------------------------


def test_extra_fields_and_replaced_factory_are_redacted() -> None:
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("metadata_enricher.test_extra")
    handler = Collect()
    logger.addHandler(handler)
    previous = logging.getLogRecordFactory()
    try:
        with redacting():
            logging.setLogRecordFactory(logging.LogRecord)  # another library takes over
            logger.error("failed %s", KEY, extra={"url": KEY, "status": 401})
    finally:
        logging.setLogRecordFactory(previous)
        logger.removeHandler(handler)
    assert KEY not in str(records[0].__dict__)
    assert records[0].__dict__["status"] == 401


def test_redaction_is_reinstalled_if_make_record_is_replaced() -> None:
    with redacting():
        pass
    patched = logging.Logger.makeRecord

    def plain(self: logging.Logger, *args: Any, **kwargs: Any) -> logging.LogRecord:
        return logging.LogRecord(*args[:7])

    logging.Logger.makeRecord = plain  # type: ignore[method-assign]  # simulate a library
    try:
        with redacting():
            record = logging.getLogger("third").makeRecord("third", 40, "f", 1, KEY, (), None)
        assert KEY not in record.getMessage()
    finally:
        logging.Logger.makeRecord = patched  # type: ignore[method-assign]


# -- Dataverse export ---------------------------------------------------------------


def _export_config() -> DataverseExportConfig:
    return DataverseExportConfig.model_validate(
        {
            "enabled": True,
            "agent": {
                "id": "s",
                "name": "s",
                "provider": "p",
                "model": "m",
                "fields": ["subject"],
                "prompt": "x",
            },
        }
    )


def test_dataverse_export_is_budgeted_and_redacted(
    llm: _Echo, caplog: pytest.LogCaptureFixture
) -> None:
    budget = RunBudget(max_llm_requests=2)
    with caplog.at_level(logging.DEBUG), pytest.raises(Exception) as raised:
        to_dataverse_json(
            MetadataDocument(),
            _export_config(),
            llm.provider,
            api_key=KEY,
            require_api_key=True,
            use_cache=False,
            budget=budget,
            redact_errors=True,
        )
    assert llm.hits == 1  # 401 is not retried
    assert str(raised.value) == "Subject classification failed: AuthenticationError (HTTP 401)"
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert KEY not in caplog.text


def test_dataverse_export_spends_only_its_budget() -> None:
    reset_client_cache()
    server = _Echo(status=500)
    try:
        with pytest.raises(Exception):  # noqa: B017 - SDK/instructor wrapper type varies
            to_dataverse_json(
                MetadataDocument(),
                _export_config(),
                server.provider,
                api_key=KEY,
                use_cache=False,
                budget=RunBudget(max_llm_requests=2),
            )
        assert server.hits == 2
    finally:
        server.httpd.shutdown()


# -- Bring-your-own ORCID credentials -----------------------------------------------


class _Orcid(BaseHTTPRequestHandler):
    seen: list[str] = []

    def _reply(self, body: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        form = parse_qs(self.rfile.read(int(self.headers["content-length"])).decode())
        cid = form["client_id"][0]
        type(self).seen.append(f"token {cid} {form['client_secret'][0]}")
        if cid == "bad":
            self._reply({"error": form["client_secret"][0]}, 401)
        else:
            self._reply({"access_token": f"tok-{cid}"})

    def do_GET(self) -> None:  # noqa: N802
        type(self).seen.append(f"search {self.headers['authorization']}")
        self._reply({"result": [], "num-found": 0})

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def orcid(monkeypatch: pytest.MonkeyPatch, operator_env: None) -> Iterator[list[str]]:
    """A local ORCID; server credentials and proxies are set and must be ignored."""
    monkeypatch.setenv("ORCID_CLIENT_ID", "server-id")
    monkeypatch.setenv("ORCID_CLIENT_SECRET", "server-secret")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Orcid)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setattr(orcid_module, "TOKEN_URL", f"{base}/token")
    monkeypatch.setattr(orcid_module, "BASE_URL", base)
    _Orcid.seen = []
    yield _Orcid.seen
    httpd.shutdown()


def _orcid_of(credentials: OrcidCredentials | None) -> ORCIDClient:
    options = RunOptions.public_service({}, orcid_credentials=credentials)
    pipeline: Any = Pipeline(_config(enable_identifier_enrichment=True), options=options)
    return pipeline._enricher._resolver._orcid  # type: ignore[no-any-return]


def test_each_run_uses_only_its_own_orcid_credentials(orcid: list[str]) -> None:
    for who in ("alice", "bob"):
        client = _orcid_of(OrcidCredentials(who, SecretStr(f"{who}-secret")))
        client.search_person("Ada", "Lovelace")
    assert orcid == [
        "token alice alice-secret",
        "search Bearer tok-alice",
        "token bob bob-secret",
        "search Bearer tok-bob",
    ]
    assert not _orcid_of(None).enabled
    assert len(orcid) == 4


@pytest.mark.parametrize(
    ("client_id", "secret"),
    [("id", ""), ("", "s"), ("id", "  "), ("  ", "s"), (None, "s"), ("id", None)],
)
def test_incomplete_orcid_credentials_fail_closed(client_id: Any, secret: Any) -> None:
    with pytest.raises(ValueError, match="both a client id and a client secret"):
        OrcidCredentials(client_id, secret)


def test_orcid_secret_stays_out_of_repr_and_logs(
    orcid: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    credentials = OrcidCredentials("bad", "very-secret")
    options = RunOptions.public_service({}, orcid_credentials=credentials)
    assert "very-secret" not in repr(credentials) + repr(options) + str(options)
    with caplog.at_level(logging.DEBUG):
        _orcid_of(credentials).search_person("Ada", "Lovelace")
        with redacting():
            _orcid_of(credentials).search_person("Ada", "Lovelace")
    assert "very-secret" not in caplog.text and "server-secret" not in caplog.text


def test_orcid_requests_obey_the_deadline(orcid: list[str]) -> None:
    client = _orcid_of(OrcidCredentials("alice", "s"))
    with activate(RunBudget(deadline_seconds=0)):
        assert client.search_person("Ada", "Lovelace")["orcids"] == []
    assert orcid == []


# -- Caller and page text must not cause super-linear work --------------------------


@pytest.mark.parametrize(
    "html",
    [
        "<meta content='" * 40_000,
        "<meta property='og:locale' " * 20_000,
        "<meta " + "content='a' " * 40_000,
        "<meta " + "property='og:locale' content='" * 20_000,
        "<meta name='geo.country' " + "content=' " * 40_000,
        "<html lang='" * 40_000,
        "<html " + "lang='x' " * 40_000,
    ],
)
def test_country_extraction_is_linear(html: str) -> None:
    start = time.monotonic()
    CountryExtractor().extract_country(html, "http://example.cl")
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    ("html", "country"),
    [
        ('<meta property="og:locale" content="es_CL">', "CL"),
        ("<META CONTENT='pt_BR' PROPERTY='og:locale' />", "BR"),
        ('<meta name="geo.country" content="pe">', "PE"),
        ('<meta content="AR-B" name="geo.region">', "AR"),
        ('<html class="x" lang="es-MX">', "MX"),
        ('<meta property="og:locale" content="es"><html lang="en-US">', "US"),
        (
            '<meta content="es_AR" property="og:locale">'
            '<meta property="og:locale" content="es_CL">',
            "CL",
        ),
    ],
)
def test_country_extraction_from_metadata(html: str, country: str) -> None:
    assert CountryExtractor().extract_from_html(html) == country


def test_country_is_detected_once_per_resource() -> None:
    resource = ResourceDescription(url="http://a.cl", fetched_content="x")
    extractor = CountryExtractor()
    with patch.object(extractor, "extract_country", return_value="CL") as extract:
        assert detect_country(extractor, resource) == "CL"
        assert detect_country(extractor, resource) == "CL"
        resource.fetched_content = "y"
        detect_country(extractor, resource)
    assert extract.call_count == 2
    assert "_country_memo" not in resource.model_dump()


def test_guarded_run_caps_caller_supplied_content() -> None:
    resource = ResourceDescription(url="http://a.example", fetched_content="y" * 500)
    guarded = Pipeline(
        _config(), options=RunOptions(guard_fetch=FetchGuard(max_content_chars=10))
    )
    assert guarded._maybe_fetch_content(resource).fetched_content == "y" * 10
    assert Pipeline(_config())._maybe_fetch_content(resource).fetched_content == "y" * 500


@pytest.mark.parametrize(
    "html",
    ["<![x" + "<script>" * 100_000, "<![x" + "<script" * 100_000, "<![x<nav></nav>" * 20_000],
)
def test_parse_error_fallback_is_linear(html: str) -> None:
    start = time.monotonic()
    _strip_blocks(html)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "text",
    [
        "a<script>x</script>b",
        "<SCRIPT type=a>x</script ><Style>y</STYLE>z",
        "<nav><nav>x</nav>y</nav>",
        "<script><style>a</style>",
        "<headerx>a</header>b",
        "<script",
    ],
)
def test_block_stripping_matches_the_plain_regex(text: str) -> None:
    plain = re.sub(r"(?is)<(script|style|nav|header|footer|noscript)[^>]*>.*?</\1>", " ", text)
    assert _strip_blocks(text) == plain


def _nested_forms(depth: int) -> str:
    return "<form>" + ("x" * 300 + "<form>") * (depth - 1) + "tiny-login" + "</form>" * depth


def test_form_depth_is_capped_only_when_guarded() -> None:
    html = _nested_forms(40)
    # Unguarded: the innermost, short form is dropped like any small widget.
    assert "tiny-login" not in clean_html_to_text(html, max_len=100_000)
    page = httpx.Response(200, headers={"content-type": "text/html"}, content=html.encode())
    with patch("metadata_enricher.enrichers.content_fetcher.guarded_get", return_value=page):
        guarded = fetch_page_content("http://x.example", guard=FetchGuard(), max_len=100_000)
    assert guarded is not None and "tiny-login" in guarded


def test_nested_forms_are_cheap_when_guarded() -> None:
    start = time.monotonic()
    clean_html_to_text(("<form>" + "y" * 100) * 10_000, max_form_depth=32)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "name",
    [
        "Min - Gobierno de Chile",
        "Min-gobierno de chile  ",
        "Min Gobierno de Chile",
        "Inst (Chile) ",
        "Inst (CHILE) - Gobierno de Chile",
        "  Plain  ",
    ],
)
def test_publisher_suffixes_match_the_former_regexes(name: str) -> None:
    expected = re.sub(r"(?i)\s*-\s*Gobierno de Chile\s*$", "", name)
    expected = re.sub(r"(?i)\s*\(Chile\)\s*$", "", expected).strip()
    assert _normalize_fallback_org_name(name) == expected


def test_publisher_normalization_and_email_search_are_linear() -> None:
    start = time.monotonic()
    _normalize_fallback_org_name(" " * 200_000 + "x")
    _extract_email("a" * 200_000)
    _extract_email("a@" * 100_000)
    assert time.monotonic() - start < 2
    assert _extract_email("Contact: a.b@x.org; +34 1") == "a.b@x.org"


# -- Charsets -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("charset", "body", "expected"),
    [
        ("punycode", b"a-" + b"b" * 600_000, "a-bbb"),
        ("zlib_codec", zlib.compress(b"z" * 10_000_000), None),
        ("no-such-codec", "caf\u00e9 ".encode() * 50, "caf\u00e9"),
        ("latin-1", "caf\u00e9 ".encode("latin-1") * 50, "caf\u00e9"),
    ],
)
def test_guarded_decoding_uses_known_charsets_only(
    charset: str, body: bytes, expected: str | None
) -> None:
    page = httpx.Response(
        200, headers={"content-type": f"text/html; charset={charset}"}, content=body
    )
    start = time.monotonic()
    with patch("metadata_enricher.enrichers.content_fetcher.guarded_get", return_value=page):
        text = fetch_page_content("http://x.example", guard=FetchGuard())
    assert time.monotonic() - start < 2
    if expected is not None:
        assert text is not None and text.startswith(expected)
    else:
        assert text is None or "zzzz" not in text


# -- Bounded steps ------------------------------------------------------------------


class _Mutating:
    """Writes into what it is given, then stalls."""

    def __init__(self, release: threading.Event) -> None:
        self.release = release

    def enrich(self, document: MetadataDocument, **kwargs: Any) -> MetadataDocument:
        document.set_field("schema:name", "half-done")
        self.release.wait(10)
        return document


@pytest.mark.parametrize("step", ["identifier_enricher", "doi_resolver", "pids"])
def test_each_lookup_step_is_bounded_and_works_on_a_copy(step: str) -> None:
    release = threading.Event()

    def slow_pids(*args: Any, **kwargs: Any) -> list[object]:
        release.wait(10)
        return []

    kwargs: dict[str, Any] = {} if step == "pids" else {step: _Mutating(release)}
    with (
        patch("metadata_enricher.pipeline.Orchestrator.run", return_value=_RESULTS),
        patch("metadata_enricher.pipeline.create_llm_client", lambda *a, **k: object()),
        patch(
            "metadata_enricher.enrichers.pid_validator.validate_pids",
            slow_pids if step == "pids" else lambda *a, **k: [],
        ),
    ):
        start = time.monotonic()
        result = Pipeline(_config(), options=RunOptions(deadline_seconds=0.3), **kwargs).run(
            _Source()
        )[0]
    release.set()
    assert time.monotonic() - start < 3
    assert result.document is not None and result.document.get_field("schema:name") == "t"  # not "half-done"
    assert result.alive_workers == ["gema-enrich"]


def test_content_fetch_is_bounded_as_a_whole() -> None:
    release = threading.Event()

    def slow(*args: Any, **kwargs: Any) -> str:
        release.wait(10)
        return "late"

    options = RunOptions(deadline_seconds=0.3, guard_fetch=FetchGuard())
    with (
        patch("metadata_enricher.enrichers.content_fetcher.fetch_page_content", slow),
        patch("metadata_enricher.pipeline.Orchestrator.run", return_value=_RESULTS),
        patch("metadata_enricher.pipeline.create_llm_client", lambda *a, **k: object()),
    ):
        start = time.monotonic()
        result = Pipeline(_config(enable_content_fetch=True), options=options).run(_Source())[0]
    release.set()
    assert time.monotonic() - start < 3
    assert result.resource.fetched_content is None


def test_dataverse_export_is_bounded_by_the_deadline() -> None:
    release = threading.Event()

    class Slow:
        model = "m"

        def complete(self, **kwargs: Any) -> None:
            release.wait(10)

    budget = RunBudget(deadline_seconds=0.3)
    start = time.monotonic()
    with pytest.raises(BudgetExceededError):
        to_dataverse_json(
            MetadataDocument(),
            _export_config(),
            ProviderConfig(name="p", api_key_env="X"),
            llm_client=Slow(),  # type: ignore[arg-type]  # fake
            budget=budget,
        )
    release.set()
    assert time.monotonic() - start < 3


# -- Ports, client cache ------------------------------------------------------------


def test_page_fetch_and_pid_check_pass_the_allowed_ports() -> None:
    guard = FetchGuard(allowed_ports=(8080,))
    ports: list[object] = []

    def fake(url: str, **kwargs: Any) -> httpx.Response:
        ports.append(kwargs.get("allowed_ports"))
        return httpx.Response(404)

    doc = {"schema:identifier": {"schema:propertyID": "DOI", "schema:value": "10.5281/x"}}
    with (
        patch("metadata_enricher.enrichers.content_fetcher.guarded_get", fake),
        patch("metadata_enricher.enrichers.pid_validator.guarded_get", fake),
    ):
        fetch_page_content("http://x.example", guard=guard)
        validate_pids(doc, guard=guard)
    assert ports == [(8080,), (8080,)]


def test_budgeted_clients_stay_out_of_the_client_cache(llm: _Echo) -> None:
    create_llm_client(
        llm.provider, "m", api_key=KEY, use_cache=False, budget=RunBudget(max_llm_requests=1)
    )
    assert factory._client_cache == {}


def test_isolated_client_is_cached_separately(llm: _Echo) -> None:
    plain = create_llm_client(llm.provider, "m", api_key=KEY, use_cache=False)
    isolated = create_llm_client(
        llm.provider, "m", api_key=KEY, use_cache=False, require_api_key=True
    )
    assert plain is not isolated


# -- ORCID and abandoned fetches ----------------------------------------------------


@pytest.mark.parametrize(
    ("error", "latched"),
    [
        (httpx.ReadTimeout("t"), False),
        (BudgetExceededError("run deadline exceeded"), False),
        (httpx.ConnectError("c"), True),
    ],
)
def test_orcid_token_timeout_is_not_remembered(error: httpx.HTTPError, latched: bool) -> None:
    http = MagicMock()
    http.post.side_effect = error
    client = ORCIDClient(http_client=http, client_id="i", client_secret="s")
    client.search_person("Ada", "Lovelace")
    client.search_person("Ada", "Lovelace")
    assert http.post.call_count == (1 if latched else 2)


def test_abandoned_fetch_thread_ends_while_headers_trickle() -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            try:
                connection.sendall(b"HTTP/1.1 200 OK\r\nX: ")
                while not stop.wait(0.05):
                    connection.sendall(b"a")
            except OSError:
                pass

    threading.Thread(target=serve, daemon=True).start()
    budget = RunBudget(deadline_seconds=30)
    try:
        with (
            patch.object(net_guard, "is_blocked_address", lambda a: False),
            activate(budget),
            pytest.raises(httpx.TimeoutException),
        ):
            url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
            guarded_get(url, allowed_ports=None, total_timeout=0.3, timeout=10)
        assert budget.alive_workers() == []
    finally:
        stop.set()
        listener.close()
