"""Tests for enrichers.net_guard (guarded outbound fetching)."""

from __future__ import annotations

import gzip
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from metadata_enricher.enrichers import net_guard
from metadata_enricher.enrichers.content_fetcher import fetch_page_content
from metadata_enricher.enrichers.net_guard import (
    BlockedAddressError,
    FetchGuard,
    ResponseTooLargeError,
    guarded_get,
    is_blocked_address,
)
from metadata_enricher.enrichers.pid_validator import validate_pids


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "172.16.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "168.63.129.16",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "fe80::1%eth0",
        "fd00:ec2::254",
        "::ffff:127.0.0.1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
        "not-an-ip",
    ],
)
def test_blocked_addresses(addr: str) -> None:
    assert is_blocked_address(addr)


@pytest.mark.parametrize("addr", ["93.184.216.34", "2606:4700::6810:84e5"])
def test_public_addresses(addr: str) -> None:
    assert not is_blocked_address(addr)


PAGE = b"<html><body><main>" + b"word " * 100 + b"</main></body></html>"


class _Handler(BaseHTTPRequestHandler):
    hosts: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).hosts.append(self.headers["host"])
        body, headers, status = PAGE, {"content-type": "text/html"}, 200
        if self.path == "/redirect-internal":
            status, headers = 302, {"location": "http://internal.test/secret"}
        elif self.path == "/big":
            body = b"x" * 5000
        elif self.path == "/bomb":
            body = gzip.compress(b"x" * 5_000_000)
            headers["content-encoding"] = "gzip"
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            for _ in range(50):
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.1)
            return
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def site() -> Iterator[int]:
    """A local server reachable as ``public.test`` (loopback is allowed for that name
    only); ``internal.test`` stays a blocked private address."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    names = {"public.test": "127.0.0.1", "internal.test": "10.0.0.5"}
    real_blocked = net_guard.is_blocked_address
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host: str, *args: object, **kwargs: object) -> list[object]:
        if host not in names:
            return list(real_getaddrinfo(host, *args, **kwargs))  # type: ignore[arg-type]  # passthrough
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (names[host], args[0]))]

    _Handler.hosts = []
    with (
        patch.object(net_guard.socket, "getaddrinfo", fake_getaddrinfo),
        patch.object(
            net_guard,
            "is_blocked_address",
            lambda a: False if a == "127.0.0.1" else real_blocked(a),
        ),
    ):
        yield port
    httpd.shutdown()


def test_connects_to_checked_ip_keeping_host_header(site: int) -> None:
    response = guarded_get(f"http://public.test:{site}/", allowed_ports=None)
    assert response.status_code == 200
    assert response.content == PAGE
    assert _Handler.hosts == [f"public.test:{site}"]


def test_redirect_to_private_address_is_blocked(site: int) -> None:
    with pytest.raises(BlockedAddressError):
        guarded_get(f"http://public.test:{site}/redirect-internal", allowed_ports=None)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/", "file:///etc/passwd", "http://u:p@public.test/", "http://"]
)
def test_refused_urls(url: str) -> None:
    with pytest.raises(BlockedAddressError):
        guarded_get(url)


# /bomb's compressed body is about 5 KB: only the decompressed size is over its cap.
@pytest.mark.parametrize(("path", "cap"), [("/big", 1000), ("/bomb", 100_000)])
def test_size_cap(site: int, path: str, cap: int) -> None:
    with pytest.raises(ResponseTooLargeError):
        guarded_get(f"http://public.test:{site}{path}", max_bytes=cap, allowed_ports=None)


def test_total_timeout(site: int) -> None:
    start = time.monotonic()
    with pytest.raises(net_guard.httpx.TimeoutException):
        guarded_get(f"http://public.test:{site}/slow", total_timeout=0.5, allowed_ports=None)
    assert time.monotonic() - start < 2


def test_fetch_page_content_guarded(site: int) -> None:
    guard = FetchGuard(allowed_ports=None)
    assert "word word" in (fetch_page_content(f"http://public.test:{site}/", guard=guard) or "")
    assert fetch_page_content(f"http://public.test:{site}/redirect-internal", guard=guard) is None
    assert fetch_page_content("http://127.0.0.1:1/", guard=guard) is None


def test_guarded_mode_never_runs_js_render(site: int) -> None:
    with patch("metadata_enricher.enrichers.content_fetcher._fetch_via_obscura") as render:
        fetch_page_content(
            f"http://public.test:{site}/redirect-internal",
            guard=FetchGuard(allowed_ports=None),
            js_render_fallback=True,
        )
    render.assert_not_called()


def test_live_pid_validation_is_guarded() -> None:
    seen: list[str] = []

    def fake_get(url: str, **kwargs: object) -> None:
        seen.append(url)
        raise BlockedAddressError("blocked")

    doc = {"schema:identifier": {"schema:propertyID": "DOI", "schema:value": "10.5281/x"}}
    with patch("metadata_enricher.enrichers.pid_validator.guarded_get", fake_get):
        checks = validate_pids(doc, guard=FetchGuard())
    assert seen == ["https://doi.org/10.5281/x"]
    assert checks[0].resolved is None
