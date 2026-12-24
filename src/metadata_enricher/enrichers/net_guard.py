"""Guarded outbound GET for URLs a stranger can influence (opt-in).

Refuses anything that is not a public http(s) address, re-checks every redirect hop,
connects to the address it checked (so a second DNS answer cannot redirect it), caps the
response size and bounds the total time.
"""

from __future__ import annotations

import contextvars
import ipaddress
import socket
import threading
import time
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from metadata_enricher.llm.budget import current_budget

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Globally routable on paper, but a cloud metadata/platform endpoint in practice.
_EXTRA_BLOCKED = {ipaddress.ip_address("168.63.129.16")}
# 6to4 relay anycast, and the deprecated IPv6 site-local range.
_BLOCKED_NETWORKS = (ipaddress.ip_network("192.88.99.0/24"), ipaddress.ip_network("fec0::/10"))
_ISATAP_MARKERS = (0x00005EFE, 0x02005EFE)


@dataclass(frozen=True)
class FetchGuard:
    """Limits applied to guarded fetches."""

    max_bytes: int = 5_000_000
    max_redirects: int = 5
    total_timeout: float = 30.0
    max_html_chars: int = 1_000_000  # HTML decoded and handed to the text extractor
    max_content_chars: int = 100_000  # caller-supplied fetched_content
    allowed_ports: tuple[int, ...] | None = (80, 443)  # None allows any port


class BlockedAddressError(httpx.RequestError):
    """The URL, or an address it leads to, is not allowed."""


class ResponseTooLargeError(httpx.RequestError):
    """The response body exceeds the size cap."""


class _Abort:
    """Shuts down a fetch's sockets from another thread. Closing the client does not
    interrupt a read in progress; shutting the connection down does."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self.fired = False

    def trace(self, event: str, info: Mapping[str, Any]) -> None:
        """httpcore "trace" extension."""
        if event != "connection.connect_tcp.complete":
            return
        sock = info["return_value"].get_extra_info("socket")
        with self._lock:
            # A duplicate stays valid when TLS wraps (and detaches) the original.
            duplicate = sock.dup()
            self._sockets.append(duplicate)
            if self.fired:
                self._shut(duplicate)

    @staticmethod
    def _shut(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:  # already closed by the peer
            pass

    def fire(self) -> None:
        with self._lock:
            self.fired = True
            for sock in self._sockets:
                self._shut(sock)

    def close(self) -> None:
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()


def is_blocked_address(address: str) -> bool:
    """True unless *address* is a globally routable unicast IP."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_blocked_address(str(embedded))
        if ip.teredo is not None:
            return True
        # ISATAP carries an IPv4 address in the interface identifier.
        if (int(ip) >> 32) & 0xFFFFFFFF in _ISATAP_MARKERS:
            if is_blocked_address(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))):
                return True
    if ip in _EXTRA_BLOCKED or any(ip in network for network in _BLOCKED_NETWORKS):
        return True
    return not ip.is_global or ip.is_multicast or ip.is_reserved


def _checked_addresses(host: str, port: int) -> list[str]:
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise httpx.ConnectError(f"DNS lookup failed for {host}") from exc
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or any(is_blocked_address(a) for a in addresses):
        raise BlockedAddressError(f"refusing non-public address for {host}")
    return addresses


def _read_capped(response: httpx.Response, max_bytes: int, deadline: float) -> bytes:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    decoder = None
    if encoding in ("gzip", "deflate"):
        decoder = zlib.decompressobj(wbits=47)  # auto-detects gzip or zlib framing
    elif encoding not in ("", "identity"):
        raise httpx.DecodingError(f"unsupported content-encoding {encoding!r}")
    body = bytearray()
    received = 0
    for chunk in response.iter_raw():
        received += len(chunk)
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk, max_bytes - len(body) + 1)
            except zlib.error as exc:
                raise httpx.DecodingError("corrupt compressed response") from exc
        body += chunk
        if received > max_bytes or len(body) > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("fetch exceeded its total timeout")
    return bytes(body)


def _fetch(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    deadline: float,
    max_bytes: int,
    max_redirects: int,
    read_body: bool,
    allowed_ports: tuple[int, ...] | None,
    abort: _Abort,
) -> httpx.Response:
    for _ in range(max_redirects + 1):
        try:
            target = httpx.URL(url)
        except httpx.InvalidURL as exc:
            raise BlockedAddressError("invalid URL") from exc
        if target.scheme not in ("http", "https") or not target.host or target.userinfo:
            raise BlockedAddressError("only http(s) URLs without credentials are allowed")
        host = target.raw_host.decode("ascii")
        port = target.port or (443 if target.scheme == "https" else 80)
        if allowed_ports is not None and port not in allowed_ports:
            raise BlockedAddressError(f"refusing port {port}")
        addresses = _checked_addresses(host, port)
        for index, address in enumerate(addresses):
            left = deadline - time.monotonic()
            if left <= 0:
                raise httpx.ConnectTimeout("fetch exceeded its total timeout")
            # A fresh client per hop: pooled connections are keyed by IP, not host name.
            # trust_env=False: an environment proxy would do its own, unchecked, lookup.
            with httpx.Client(trust_env=False, timeout=min(timeout, left)) as client:
                request = client.build_request(
                    "GET",
                    target.copy_with(host=address),
                    headers={
                        **headers,
                        "Host": target.netloc.decode("ascii"),
                        "Accept-Encoding": "identity",
                    },
                    extensions={"sni_hostname": host, "trace": abort.trace},
                )
                try:
                    response = client.send(request, stream=True)
                except httpx.ConnectError:
                    if index + 1 < len(addresses):
                        continue
                    raise
                try:
                    location = response.headers.get("location")
                    if response.is_redirect and location:
                        url = str(target.join(location))
                        break
                    body = _read_capped(response, max_bytes, deadline) if read_body else b""
                finally:
                    response.close()
                kept = {
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() not in ("content-encoding", "content-length")
                }
                return httpx.Response(response.status_code, headers=kept, content=body)
    raise httpx.TooManyRedirects("too many redirects")


def guarded_get(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
    total_timeout: float = 30.0,
    max_bytes: int = 5_000_000,
    max_redirects: int = 5,
    read_body: bool = True,
    allowed_ports: tuple[int, ...] | None = (80, 443),
) -> httpx.Response:
    """GET *url* under the guard. Every failure is an ``httpx.HTTPError``.

    *timeout* bounds one network operation, *total_timeout* (cut to the run deadline,
    if any) the whole call including DNS and redirects.
    """
    budget = current_budget()
    if budget is not None:
        total_timeout = budget.clamp(total_timeout)
    deadline = time.monotonic() + total_timeout
    done: list[httpx.Response] = []
    failed: list[BaseException] = []
    abort = _Abort()

    def work() -> None:
        try:
            done.append(
                _fetch(
                    url,
                    headers or {},
                    timeout,
                    deadline,
                    max_bytes,
                    max_redirects,
                    read_body,
                    allowed_ports,
                    abort,
                )
            )
        except BaseException as exc:  # handed to the caller below
            failed.append(exc)
        finally:
            abort.close()

    # A thread, because neither DNS nor a server trickling headers honours a total timeout.
    if budget is not None:
        thread = budget.spawn(work, "gema-fetch")
    else:
        thread = threading.Thread(
            target=contextvars.copy_context().run, args=(work,), name="gema-fetch", daemon=True
        )
        thread.start()
    thread.join(total_timeout)
    if thread.is_alive():
        abort.fire()
        thread.join(0.5)  # unwinds at once unless it is stuck in DNS
        raise httpx.ReadTimeout("fetch exceeded its total timeout")
    if failed:
        raise failed[0]
    if not done:
        raise httpx.ReadTimeout("fetch exceeded its total timeout")
    return done[0]
