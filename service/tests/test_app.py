"""The service end to end, with the real pipeline and a stub LLM endpoint on loopback."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from service import runner
from service.app import MAX_BODY_BYTES, create_app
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
    for provider in data["providers"]:
        provider["base_url"] = f"http://127.0.0.1:{stub.server_address[1]}/v1"
    path = tmp_path / "agents.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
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
    changes = {"orcid_client_id": "APP-123", "orcid_client_secret": ORCID_CANARY}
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
        payload(resource={"url": "https://example.org", "fetched_content": "x"}),
        payload(provider="anthropic"),
        payload(model="gpt-5"),
        payload(api_key=f"{CANARY} with spaces"),
        payload(api_key=""),
        payload(resource={"url": "file:///etc/passwd"}),
        payload(orcid_client_id="APP-123"),
        payload(orcid_client_secret=ORCID_CANARY),
        payload(exports=["dataverse"]),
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
    menu = client.get("/options").json()["menu"]
    assert [m["provider"] for m in menu] == ["opencode", "openrouter"]
    assert client.get("/app.js").status_code == client.get("/style.css").status_code == 200
    assert client.get("/healthz").status_code == 200
