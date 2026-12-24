"""A stand-in OpenAI-compatible endpoint: tests and keyless local runs.

``python -m service.tests.stub_llm [port] [host]``, then point a provider's ``base_url`` at it.
"""

from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

ANSWER: dict[str, Any] = {
    "schema:name": "Stub dataset",
    "schema:description": "Produced by the stub endpoint.",
    "subject": "Social Sciences",
}


class StubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _Handler)
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        # Set to answer every request with this status and body instead.
        self.failure: tuple[int, str] | None = None
        # Limits the failure to the structured-output call of this response model.
        self.failing_tool: str | None = None
        self.delay = 0.0
        # Sent as the Location of a failure; paths of the POSTs received.
        self.location: str | None = None
        self.paths: list[str] = []
        # Headers of each GET /models, and what it lists.
        self.listings: list[dict[str, str]] = []
        self.models = ["deepseek-v4.1-flash", "deepseek-v4.2-flash", "other/model"]


class _Handler(BaseHTTPRequestHandler):
    server: StubServer

    def do_GET(self) -> None:  # noqa: N802 - name set by http.server
        self.server.listings.append({k.lower(): v for k, v in self.headers.items()})
        if self.server.failure is not None:
            self._send(*self.server.failure)
            return
        self._send(200, json.dumps({"data": [{"id": m} for m in self.server.models]}))

    def do_POST(self) -> None:  # noqa: N802 - name set by http.server
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.paths.append(self.path)
        self.server.requests.append((headers, body))
        if self.server.delay:
            time.sleep(self.server.delay)
        only = self.server.failing_tool
        if self.server.failure is not None and (only is None or only == _forced_tool(body)):
            self._send(*self.server.failure)
            return
        self._send(200, json.dumps(_completion(body)))

    def _send(self, status: int, payload: str) -> None:
        data = payload.encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        if self.server.location:
            self.send_header("location", self.server.location)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _forced_tool(body: dict[str, Any]) -> str | None:
    """The function a forced tool_choice names; "auto" is the lookup loop."""
    choice = body.get("tool_choice")
    return choice["function"]["name"] if isinstance(choice, dict) else None


def _completion(body: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": "ok"}
    name = _forced_tool(body)
    # A forced tool_choice is the structured-output call.
    if name is not None:
        schema = next(t for t in body["tools"] if t["function"]["name"] == name)["function"]
        wanted = schema["parameters"].get("properties", {})
        arguments = {k: v for k, v in ANSWER.items() if k in wanted}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        }
    return {
        "id": "stub",
        "object": "chat.completion",
        "created": 0,
        "model": body["model"],
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    host = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    StubServer((host, port)).serve_forever()
