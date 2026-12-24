"""The service end to end, with the real pipeline and a stub LLM endpoint on loopback."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from metadata_enricher.exporters.registry import EXPORT_FORMATS
from metadata_enricher.llm.quirks import request_extra_body
from metadata_enricher.ui_shared.agents import BEHAVIOR_FLAGS
from metadata_enricher.ui_shared.fields import INPUT_FIELDS
from metadata_enricher.ui_shared.translations import TRANSLATIONS

from service import runner
from service.app import MAX_BODY_BYTES, create_app
from service.models import EXCLUDED_FIELDS
from service.providers import load_providers
from service.runner import Limits
from service.tests.stub_llm import StubServer

REPO = Path(__file__).resolve().parents[2]
CANARY = "sk-canary-KEY-0123456789abcdef"
ORCID_CANARY = "canary-ORCID-secret-abcdef123"


@pytest.fixture
def stub() -> Iterator[StubServer]:
    server = StubServer(("127.0.0.1", 0))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def config_path(tmp_path: Path, stub: StubServer) -> Path:
    """The production config, pointed at the stub and with no other network calls."""
    data = yaml.safe_load((REPO / "config" / "agents.yaml").read_text(encoding="utf-8"))
    data["enable_identifier_enrichment"] = False
    data["validate_pids_live"] = False
    path = tmp_path / "agents.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def providers_file(
    tmp_path: Path, stub: StubServer, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The production providers, all pointed at the stub."""
    data = yaml.safe_load((REPO / "config" / "providers.yaml").read_text(encoding="utf-8"))
    for provider in data["providers"]:
        if provider["name"] != "anthropic":
            provider["base_url"] = f"http://127.0.0.1:{stub.server_address[1]}/v1"
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("GEMA_SERVICE_PROVIDERS", str(path))
    monkeypatch.setenv("GEMA_SERVICE_ALLOW_LOOPBACK", "1")
    return path


@pytest.fixture(autouse=True)
def page(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    """No page is really fetched; tests set ``page["text"]``."""
    content: dict[str, str | None] = {"text": "A page about municipal spending."}
    monkeypatch.setattr(runner, "fetch_page_content", lambda url, **kwargs: content["text"])
    # The lookup_organization tool is never called by the stub, so ROR stays untouched.
    return content


def payload(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "resource": {"url": "https://example.org/dataset"},
        "provider": "opencode",
        "model": "deepseek-v4.1-flash",
        "api_key": CANARY,
        "exports": ["datacite", "croissant"],
    }
    body.update(changes)
    return body


def events(text: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in filter(None, text.split("\n\n")):
        name, data = block.split("\n", 1)
        out.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return out


def test_one_record_end_to_end(config_path: Path, stub: StubServer) -> None:
    client = TestClient(create_app(config_path))
    response = client.post("/generate", json=payload())
    assert response.headers["content-type"].startswith("text/event-stream")
    stream = events(response.text)
    kinds = [data.get("kind") for name, data in stream if name == "progress"]
    assert kinds.count("wave_started") == 3
    assert kinds.count("agent_finished") == 5
    name, result = stream[-1]
    assert name == "result", result
    assert result["cdif"]["schema:name"] == "Stub dataset"
    assert set(result["exports"]) == {"datacite", "croissant"}
    headers, body = stub.requests[0]
    assert headers["authorization"] == f"Bearer {CANARY}"
    assert headers["x-opencode-session"]
    assert body["thinking"] == {"type": "disabled"}
    assert body["model"] == "deepseek-v4.1-flash"


def test_openrouter_preset(config_path: Path, stub: StubServer) -> None:
    client = TestClient(create_app(config_path))
    changes = {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash"}
    assert events(client.post("/generate", json=payload(**changes)).text)[-1][0] == "result"
    assert stub.requests[0][1]["reasoning"] == {"enabled": False}


@pytest.mark.parametrize("status", [None, 401, 500])
def test_secrets_never_leak(
    status: int | None,
    config_path: Path,
    stub: StubServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Success, a rejected key and a server error, each with the provider echoing secrets."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("GEMA_CACHE_DIR", str(cache))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    if status is not None:
        stub.failure = (status, json.dumps({"error": {"message": f"bad key {CANARY}"}}))
    before = dict(os.environ)
    # A short deadline cuts the retry backoff of the 500 case.
    app = create_app(config_path, limits=Limits(deadline_seconds=8), exit_process=lambda: None)
    client = TestClient(app)
    changes = {
        "orcid_client_id": "APP-123",
        "orcid_client_secret": ORCID_CANARY,
        "exports": ["datacite", "croissant", "dataverse"],
        "classify_subject": True,
    }
    response = client.post("/generate", json=payload(**changes))
    assert events(response.text)[-1][0] == ("result" if status is None else "error")
    assert stub.requests, "the key was really used"
    out, err = capfd.readouterr()
    written = [p.read_bytes().decode(errors="replace") for p in tmp_path.rglob("*") if p.is_file()]
    seen = [response.text, str(response.headers), caplog.text, out, err, *written]
    seen += [str(dict(os.environ))]
    for secret in (CANARY, ORCID_CANARY):
        assert not [s for s in seen if secret in s]
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "body",
    [
        payload(fetched_content="x"),
        payload(**{CANARY: "x"}),
        payload(resource={"url": "https://example.org", CANARY: "x"}),
        payload(resource={"url": "https://example.org", "title": "x" * 501}),
        payload(resource={"doi": "10.1/x"}),
        payload(resource={"url": "  "}),
        payload(provider="anthropic"),
        payload(provider="ollama"),
        payload(model="bad model"),
        payload(model="x" * 201),
        payload(model=""),
        payload(model=CANARY),
        payload(base_url="http://169.254.169.254/"),
        payload(api_key=f"{CANARY} with spaces"),
        payload(api_key=""),
        payload(resource={"url": "file:///etc/passwd"}),
        payload(orcid_client_id="APP-123"),
        payload(orcid_client_secret=ORCID_CANARY),
        payload(exports=[CANARY]),
        payload(exports=["cdif"]),
    ],
)
def test_invalid_requests(
    body: dict[str, Any], config_path: Path, stub: StubServer, caplog: pytest.LogCaptureFixture
) -> None:
    response = TestClient(create_app(config_path)).post("/generate", json=body)
    assert response.status_code == 422
    for secret in (CANARY, ORCID_CANARY):
        assert secret not in response.text + caplog.text
    assert not stub.requests


def test_broken_json_and_large_body(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    broken = client.post("/generate", content=f'{{"api_key": "{CANARY}"'.encode())
    assert broken.status_code == 422 and CANARY not in broken.text
    assert client.post("/generate", content=b"x" * (MAX_BODY_BYTES + 1)).status_code == 413


def test_unreadable_page(config_path: Path, stub: StubServer, page: dict[str, str | None]) -> None:
    page["text"] = None
    client = TestClient(create_app(config_path))
    name, data = events(client.post("/generate", json=payload()).text)[-1]
    assert (name, data["code"]) == ("error", "page_unreadable")
    assert not stub.requests
    titled = payload(resource={"url": "https://example.org", "title": "Spending"})
    name, data = events(client.post("/generate", json=titled).text)[-1]
    assert name == "result"
    assert any("could not be read" in w for w in data["warnings"])


def test_blank_orcid_is_none(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    body = payload(orcid_client_id="  ", orcid_client_secret="")
    assert events(client.post("/generate", json=body).text)[-1][0] == "result"


@pytest.mark.parametrize(
    ("limits", "code"),
    [
        # The run deadline passes while the LLM calls hang: threads outlive it.
        (Limits(deadline_seconds=0.5, heartbeat_seconds=0.1, exit_delay=0), "generation_failed"),
        # The outer request timeout, before any deadline.
        (Limits(request_timeout=0.5, heartbeat_seconds=0.1, exit_delay=0), "timeout"),
    ],
)
def test_stuck_work_exits_the_process(
    limits: Limits, code: str, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def stuck(url: str, **kwargs: Any) -> str:
        release.wait(10)
        return "late"

    if code == "timeout":
        monkeypatch.setattr(runner, "fetch_page_content", stuck)
    else:
        monkeypatch.setattr(
            "metadata_enricher.agents.base.BaseAgent.run", lambda *a, **k: stuck("")
        )
    exited = threading.Event()
    client = TestClient(create_app(config_path, limits=limits, exit_process=exited.set))
    try:
        stream = events(client.post("/generate", json=payload()).text)
        assert stream[-1][0] == "error" and stream[-1][1]["code"] == code, stream[-1]
        assert "heartbeat" in [name for name, _ in stream]
        assert exited.wait(2)
        time.sleep(0.05)
        assert client.post("/generate", json=payload()).status_code == 503
    finally:
        release.set()


def test_page_and_options(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    page = client.get("/")
    assert "Source code" in page.text and "AGPL-3.0" in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
    providers = client.get("/options").json()["providers"]
    assert [p["id"] for p in providers[:2]] == ["opencode", "openrouter"]
    assert [p["id"] for p in providers if p["verified"]] == ["opencode"]
    assert providers[0]["default_model"] == "deepseek-v4.1-flash"
    assert client.get("/app.js").status_code == client.get("/style.css").status_code == 200
    linked = re.findall(r'(?:src|href)="(/[^"]+)"', page.text)
    linked += re.findall(r'url\("(/[^"]+)"\)', client.get("/style.css").text)
    assert {"/logo-do.svg", "/favicon.svg", "/inter-latin-variable.woff2"} <= set(linked)
    assert all(client.get(path).status_code == 200 for path in linked)
    assert client.get("/healthz").status_code == 200


def test_about_is_the_landing_tab(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    page = client.get("/").text
    assert re.findall(r'id="tab-(\w+)"[^>]*?aria-selected="true"', page) == ["about"]
    assert re.findall(r'<section id="panel-(\w+)"[^>]*(?<! hidden)>', page) == ["about"]
    links = re.findall(r"<a [^>]*issues/new[^>]*>", page)
    assert len(links) == 2
    for link in links:
        assert 'target="_blank"' in link and 'rel="noopener noreferrer"' in link
    # Everything with code is for advanced users: collapsed until asked for.
    advanced = re.search(r'<details class="advanced">.*?</details>', page, re.DOTALL)
    assert advanced is not None
    assert page.count("<pre tabindex") == advanced[0].count("<pre tabindex") == 2


def result_of(response_text: str) -> dict[str, Any]:
    name, data = events(response_text)[-1]
    assert name == "result", data
    return data


def subject(result: dict[str, Any]) -> list[str]:
    citation = result["exports"]["dataverse"]["datasetVersion"]["metadataBlocks"]["citation"]
    return next(f["value"] for f in citation["fields"] if f["typeName"] == "subject")


@pytest.mark.parametrize("example", sorted((REPO / "examples").glob("*.json")), ids=lambda p: p.name)
def test_examples(
    example: Path, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_fetch(url: str, **kwargs: Any) -> str:
        raise AssertionError("a supplied fetched_content must skip the fetch")

    resource = json.loads(example.read_text(encoding="utf-8"))
    if resource.get("fetched_content"):
        monkeypatch.setattr(runner, "fetch_page_content", no_fetch)
    client = TestClient(create_app(config_path))
    response = client.post("/generate", json=payload(resource=resource))
    assert response.status_code == 200, response.text
    result_of(response.text)


def test_events_are_single_line_ascii(config_path: Path) -> None:
    """The page's parser stops at U+2028, which a page or a model can put in any text."""
    client = TestClient(create_app(config_path))
    title = "Gasto\u2028público"
    response = client.post("/generate", json=payload(resource={"title": title}))
    assert response.text.isascii()
    assert result_of(response.text)["cdif"]["schema:name"] == title


def test_title_without_url(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    stream = events(client.post("/generate", json=payload(resource={"title": "Spending"})).text)
    assert stream[-1][0] == "result", stream[-1]
    assert "fetching_page" not in [data.get("kind") for _, data in stream]


def test_rejected_key_has_its_own_code(config_path: Path, stub: StubServer) -> None:
    stub.failure = (401, json.dumps({"error": {"message": "bad key"}}))
    client = TestClient(create_app(config_path, exit_process=lambda: None))
    name, data = events(client.post("/generate", json=payload()).text)[-1]
    assert (name, data["code"]) == ("error", "auth_failed")


@pytest.mark.parametrize(
    ("provider", "model", "option"),
    [
        ("opencode", "deepseek-v4.1-flash", ("thinking", {"type": "disabled"})),
        ("openrouter", "deepseek/deepseek-v4.1-flash", ("reasoning", {"enabled": False})),
    ],
)
def test_dataverse_subject_is_opt_in(
    provider: str,
    model: str,
    option: tuple[str, dict[str, Any]],
    config_path: Path,
    stub: StubServer,
) -> None:
    client = TestClient(create_app(config_path))
    base = {"provider": provider, "model": model}
    client.post("/generate", json=payload(**base))
    own = len(stub.requests)

    stub.requests.clear()
    unticked = payload(**base, exports=["dataverse"])
    result = result_of(client.post("/generate", json=unticked).text)
    assert len(stub.requests) == own
    assert subject(result) == ["Other"]

    stub.requests.clear()
    ticked = payload(**base, exports=["dataverse"], classify_subject=True)
    result = result_of(client.post("/generate", json=ticked).text)
    assert len(stub.requests) == own + 1
    headers, body = stub.requests[-1]
    assert headers["authorization"] == f"Bearer {CANARY}"
    assert body["model"] == model
    assert body[option[0]] == option[1]
    assert subject(result) == ["Social Sciences"]
    assert result["models_used"]["dataverse_subject_classifier"] == model
    assert result["token_usage"]["total_tokens"] == 2 * (own + 1)


def test_failing_subject_call_keeps_the_result(
    config_path: Path, stub: StubServer, caplog: pytest.LogCaptureFixture
) -> None:
    stub.failure = (400, json.dumps({"error": {"message": f"no {CANARY}"}}))
    stub.failing_tool = "_SubjectClassification"
    client = TestClient(create_app(config_path, exit_process=lambda: None))
    body = payload(exports=["dataverse"], classify_subject=True)
    response = client.post("/generate", json=body)
    result = result_of(response.text)
    assert subject(result) == ["Other"]
    assert any("Subject classification failed" in w for w in result["warnings"])
    # The operator sees what failed, without the provider's text.
    logged = [r.getMessage() for r in caplog.records if r.name == "metadata_enricher.service"]
    assert any("HTTP 400" in message for message in logged)
    assert CANARY not in response.text + caplog.text


def test_quirks_follow_the_configured_models() -> None:
    """The shared rule must give what config/ pins for its own provider and model."""
    agents = yaml.safe_load((REPO / "config" / "agents.yaml").read_text(encoding="utf-8"))
    export = yaml.safe_load(
        (REPO / "config" / "dataverse_export.yaml").read_text(encoding="utf-8")
    )
    offered = load_providers(REPO / "config" / "providers.yaml")
    for agent in [*agents["agents"], export["agent"]]:
        assert offered[agent["provider"]].default_model == agent["model"]
        assert request_extra_body(agent["provider"], agent["model"]) == agent["extra_body"]


def test_offered_providers_are_hosted_https() -> None:
    offered = load_providers(REPO / "config" / "providers.yaml")
    assert len(offered) > 40
    assert "anthropic" not in offered
    for name, entry in offered.items():
        url = entry.config.base_url
        assert (url is None and name == "openai") or str(url).startswith("https://")


@pytest.mark.parametrize(
    ("name", "env", "url"),
    [
        ("anthropic", "ANTHROPIC_API_KEY", None),
        ("anthropic", "ANTHROPIC_API_KEY", "https://api.anthropic.com/v1/"),
        ("claude", "ANTHROPIC_API_KEY", None),
        ("claude", "B", "https://api.anthropic.com/v1/"),
    ],
)
def test_anthropic_is_not_offered(name: str, env: str, url: str | None, tmp_path: Path) -> None:
    entries = [
        {"name": "ok", "api_key_env": "A", "base_url": "https://api.example.com/v1"},
        {"name": name, "api_key_env": env, "base_url": url},
    ]
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump({"providers": entries}), encoding="utf-8")
    assert list(load_providers(path)) == ["ok"]


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1",
        "http://127.0.0.1:11434/v1",
        "https://localhost/v1",
        "https://10.0.0.1/v1",
        "https://[::1]/v1",
        "https://box.local/v1",
        "https://user@api.example.com/v1",
    ],
)
def test_private_endpoints_are_not_offered(url: str, tmp_path: Path) -> None:
    entries = [
        {"name": "ok", "api_key_env": "A", "base_url": "https://api.example.com/v1"},
        {"name": "private", "api_key_env": "B", "base_url": url},
    ]
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump({"providers": entries}), encoding="utf-8")
    assert list(load_providers(path)) == ["ok"]


def sent(client: TestClient, path: str, **body: Any) -> Any:
    return client.post(path, json=body)


def test_model_listing(config_path: Path, stub: StubServer) -> None:
    client = TestClient(create_app(config_path))
    stub.models = ["b-model", "a-model", "bad id", CANARY, f"x/{CANARY}"]
    response = sent(client, "/models", provider="groq", api_key=CANARY)
    assert response.json() == {"models": ["a-model", "b-model"]}
    assert stub.listings[0]["authorization"] == f"Bearer {CANARY}"
    assert "openai-organization" not in stub.listings[0]


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "auth_failed"), (404, "listing_failed"), (307, "listing_failed"), (200, "")],
)
def test_model_listing_never_leaks(
    status: int,
    code: str,
    config_path: Path,
    stub: StubServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A provider echoing the key, in its error body or in its list."""
    monkeypatch.setenv("GEMA_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    stub.failure = (status, json.dumps({"data": [{"id": CANARY}], "error": f"key {CANARY}"}))
    before = dict(os.environ)
    client = TestClient(create_app(config_path))
    response = sent(client, "/models", provider="opencode", api_key=CANARY)
    assert response.json().get("code", "") == code
    out, err = capfd.readouterr()
    written = [p.read_bytes().decode(errors="replace") for p in tmp_path.rglob("*") if p.is_file()]
    seen = [response.text, str(response.headers), caplog.text, out, err, *written]
    assert not [s for s in [*seen, str(dict(os.environ))] if CANARY in s]
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "body",
    [
        {"provider": CANARY, "api_key": CANARY},
        {"provider": "anthropic", "api_key": CANARY},
        {"provider": "groq", "api_key": ""},
        {"provider": "groq", "api_key": CANARY, "base_url": "https://evil.example"},
    ],
)
def test_invalid_listing_requests(
    body: dict[str, Any], config_path: Path, stub: StubServer
) -> None:
    response = TestClient(create_app(config_path)).post("/models", json=body)
    assert response.status_code == 422 and CANARY not in response.text
    assert not stub.listings


def test_any_offered_provider_and_model(config_path: Path, stub: StubServer) -> None:
    client = TestClient(create_app(config_path))
    changes = {"provider": "deepinfra", "model": "deepseek-ai/DeepSeek-V4.2-Flash"}
    result_of(client.post("/generate", json=payload(**changes)).text)
    headers, body = stub.requests[0]
    assert body["model"] == changes["model"]
    assert body["reasoning_effort"] == "none"
    assert "x-opencode-session" not in headers


def test_llm_call_follows_no_redirect(config_path: Path, stub: StubServer) -> None:
    stub.failure = (307, "{}")
    stub.location = "/elsewhere"
    client = TestClient(create_app(config_path, exit_process=lambda: None))
    assert events(client.post("/generate", json=payload()).text)[-1][0] == "error"
    assert stub.paths and "/elsewhere" not in stub.paths


def test_parity_with_the_shared_lists(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    options = client.get("/options").json()
    assert [f["name"] for f in options["fields"]] == [
        f.name for f in INPUT_FIELDS if f.name not in EXCLUDED_FIELDS
    ]
    assert [f["id"] for f in options["formats"]] == [f.id for f in EXPORT_FORMATS]
    for language, table in TRANSLATIONS.items():
        assert set(table) <= set(options["strings"][language])
    assert set(options["strings"]["es"]) == set(options["strings"]["en"])

    wanted = {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash"}
    view = client.post("/agents", json=wanted).json()
    assert [f["label_key"] for f in view["flags"]] == [f.label_key for f in BEHAVIOR_FLAGS]
    values = {f["label_key"]: f["value"] for f in view["flags"]}
    assert values["agents.checkbox.content_fetch"] is True
    assert values["agents.checkbox.js_render_fallback"] is False
    assert len(view["agents"]) == 5
    for agent in view["agents"]:
        assert (agent["provider"], agent["model"]) == (
            "openrouter",
            "deepseek/deepseek-v4.1-flash",
        )
        assert agent["rows"]["es"] and agent["rows"]["en"] and agent["prompt"]
    text = client.post("/agents", json=wanted).text
    assert "base_url" not in text and "api_key_env" not in text
    unknown = client.post("/agents", json={"provider": CANARY})
    assert unknown.status_code == 422 and CANARY not in unknown.text


def test_page_uses_known_strings_and_no_unsafe_dom(config_path: Path) -> None:
    client = TestClient(create_app(config_path))
    strings = client.get("/options").json()["strings"]
    script = client.get("/app.js").text
    # Every literal that looks like a key is one (passed to t, say, logLine or InputError).
    used = set(re.findall(r'"((?:app|settings|agents|run|service)\.[a-z0-9_.]+)"', script))
    used |= set(re.findall(r'data-i18n="([^"]+)"', client.get("/").text))
    assert used
    for language in ("es", "en"):
        assert not sorted(used - set(strings[language]))
    unsafe = (
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|localStorage|sessionStorage"
        r"|document\.cookie|eval\("
    )
    assert not re.findall(unsafe, script)
