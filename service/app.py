"""FastAPI app: the static page, the menu and the streaming ``POST /generate``."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from metadata_enricher.config.loader import load_config
from pydantic import ValidationError

from service.menu import MENU
from service.models import GenerateRequest, Resource
from service.runner import Job, Limits

MAX_BODY_BYTES = 32_000
_ROOT = Path(__file__).resolve().parent
_STATIC = _ROOT / "static"
_SOURCE_URL = "https://github.com/Data-Observatory/gema"
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_FIELDS = frozenset(GenerateRequest.model_fields) | frozenset(Resource.model_fields)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status, headers=_HEADERS)


def _describe(exc: ValidationError) -> str:
    """Field names and reasons only: never the submitted values or unknown field names."""
    parts = []
    for item in exc.errors(include_url=False, include_input=False, include_context=False):
        where = ".".join(
            str(p) if isinstance(p, int) or p in _FIELDS else "(unknown)" for p in item["loc"]
        )
        # A JSON syntax message can quote the body.
        reason = "invalid JSON" if item["type"] == "json_invalid" else item["msg"]
        parts.append(f"{where}: {reason}" if where else reason)
    return "; ".join(parts[:5])


def create_app(
    config_path: Path | None = None,
    limits: Limits | None = None,
    exit_process: Callable[[], None] | None = None,
) -> FastAPI:
    path = config_path or Path(
        os.environ.get("GEMA_SERVICE_CONFIG") or _ROOT.parent / "config" / "agents.yaml"
    )
    config = load_config(path)
    missing = set(MENU) - {p.name for p in config.providers}
    if missing:
        raise ValueError(f"config has no provider entry for: {', '.join(sorted(missing))}")
    run_limits = limits or Limits()
    source_url = os.environ.get("GEMA_SOURCE_URL") or _SOURCE_URL
    # Set once work outlives its time limit: the process is about to exit.
    draining = threading.Event()

    def exit_now() -> None:
        if exit_process is not None:
            exit_process()
        else:
            os._exit(1)

    def stop() -> None:
        draining.set()
        exit_now()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def static(name: str) -> Callable[[], Response]:
        def serve() -> Response:
            return FileResponse(_STATIC / name, headers=_HEADERS)

        return serve

    for route, name in (("/", "index.html"), ("/app.js", "app.js"), ("/style.css", "style.css")):
        app.add_api_route(route, static(name), methods=["GET"])

    @app.get("/options")
    def options() -> JSONResponse:
        menu = [{"provider": e.provider, "label": e.label, "model": e.model} for e in MENU.values()]
        return JSONResponse({"menu": menu, "source_url": source_url}, headers=_HEADERS)

    @app.get("/healthz")
    def healthz() -> Response:
        return Response(status_code=503 if draining.is_set() else 200)

    @app.post("/generate")
    async def generate(request: Request) -> Response:
        if draining.is_set():
            return _error(503, "restarting", "The service is restarting. Try again shortly.")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _error(413, "too_large", "The request is too large.")
        try:
            parsed = GenerateRequest.model_validate_json(bytes(body))
        except ValidationError as exc:
            return _error(422, "invalid_request", _describe(exc))
        job = Job(parsed, config, run_limits, stop)
        headers = {**_HEADERS, "X-Accel-Buffering": "no"}
        return StreamingResponse(job.events(), media_type="text/event-stream", headers=headers)

    return app
