"""Tests for llm.budget and its wiring into the LLM client stack."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import BaseModel

from metadata_enricher.config.models import ProviderConfig
from metadata_enricher.llm.budget import BudgetExceededError, RunBudget
from metadata_enricher.llm.factory import create_llm_client, reset_client_cache


class _Out(BaseModel):
    x: str


class _Server:
    def __init__(self, status: int = 500, delay: float = 0.0) -> None:
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                outer.hits += 1
                self.rfile.read(int(self.headers["content-length"]))
                time.sleep(delay)
                self.send_response(status)
                self.send_header("content-length", "2")
                self.send_header("retry-after-ms", "1")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.handle_error = lambda *args: None  # type: ignore[method-assign]  # client gave up
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.provider = ProviderConfig(
            name="local",
            api_key_env="GEMA_TEST_UNSET",
            base_url=f"http://127.0.0.1:{self.httpd.server_address[1]}/v1",
        )


@pytest.fixture
def server() -> Iterator[_Server]:
    reset_client_cache()
    srv = _Server()
    yield srv
    srv.httpd.shutdown()
    reset_client_cache()


def _client(srv: _Server, budget: RunBudget) -> object:
    return create_llm_client(srv.provider, "m", api_key="k", use_cache=False, budget=budget)


def test_total_request_budget_bounds_all_retry_layers(server: _Server) -> None:
    budget = RunBudget(max_llm_requests=2)
    client = _client(server, budget)
    start = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 - SDK/instructor wrapper type varies
        client.complete("p", _Out)  # type: ignore[attr-defined]  # LLMClient
    assert server.hits == 2
    assert budget.llm_requests == 2
    assert budget.exhausted
    assert time.monotonic() - start < 10


def test_budget_is_shared_across_clients(server: _Server) -> None:
    budget = RunBudget(max_llm_requests=1)
    for _ in range(2):
        with pytest.raises(Exception):  # noqa: B017
            _client(server, budget).complete("p", _Out)  # type: ignore[attr-defined]  # LLMClient
    assert server.hits == 1


def test_deadline_clamps_llm_timeout() -> None:
    reset_client_cache()
    srv = _Server(status=500, delay=5.0)
    try:
        budget = RunBudget(deadline_seconds=0.5)
        start = time.monotonic()
        with pytest.raises(Exception):  # noqa: B017
            _client(srv, budget).complete("p", _Out)  # type: ignore[attr-defined]  # LLMClient
        assert time.monotonic() - start < 3
    finally:
        srv.httpd.shutdown()


def test_expired_budget_refuses_and_clamps() -> None:
    budget = RunBudget(deadline_seconds=0.0)
    assert budget.expired
    with pytest.raises(BudgetExceededError):
        budget.clamp(10.0)


def test_alive_workers_reports_stragglers() -> None:
    budget = RunBudget(deadline_seconds=1.0)
    release = threading.Event()
    budget.spawn(release.wait, "gema-stuck")
    assert budget.alive_workers() == ["gema-stuck"]
    release.set()
    time.sleep(0.05)
    assert budget.alive_workers() == []
