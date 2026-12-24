"""FastAPI app: the static page, the providers and the streaming ``POST /generate``."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from metadata_enricher.config.loader import load_config
from metadata_enricher.exporters.dataverse import load_dataverse_export_config
from metadata_enricher.exporters.registry import EXPORT_FORMATS
from metadata_enricher.redaction import Safe, describe_error, redacting
from metadata_enricher.ui_shared.agents import BEHAVIOR_FLAGS, advanced_rows
from metadata_enricher.ui_shared.fields import INPUT_FIELDS, REQUIRE_ONE_OF, json_template
from metadata_enricher.ui_shared.model_catalog import fetch_provider_models
from metadata_enricher.ui_shared.translations import DEFAULT_LANGUAGE, LANGUAGES
from pydantic import BaseModel, ValidationError

from service.models import (
    SERVICE_FIELDS,
    AgentsRequest,
    GenerateRequest,
    KeyedRequest,
)
from service.providers import ServiceProvider, config_for, load_providers
from service.runner import Job, Limits
from service.strings import strings, translator

# Under the package's name, so that it survives redaction (see runner.py).
logger = logging.getLogger("metadata_enricher.service")

# Room for a pasted fetched_content at its field limit.
MAX_BODY_BYTES = 500_000
_ROOT = Path(__file__).resolve().parent
_STATIC = _ROOT / "static"
_SOURCE_URL = "https://github.com/Data-Observatory/gema"
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; font-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
# The page's files. The media types are given: a slim image may not know all the extensions.
_PAGE = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/logo-do.svg": ("logo-do.svg", "image/svg+xml"),
    "/inter-latin-variable.woff2": ("inter-latin-variable.woff2", "font/woff2"),
    "/space-grotesk-latin-variable.woff2": ("space-grotesk-latin-variable.woff2", "font/woff2"),
    "/fonts-OFL.txt": ("fonts-OFL.txt", "text/plain"),
}
_FIELDS = frozenset(GenerateRequest.model_fields) | {f.name for f in INPUT_FIELDS}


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


_Request = TypeVar("_Request", bound=BaseModel)


async def _parse(
    request: Request, schema: type[_Request], providers: dict[str, ServiceProvider]
) -> _Request | JSONResponse:
    """The bounded body as *schema*, or the response refusing it."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return _error(413, "too_large", "The request is too large.")
    try:
        return schema.model_validate_json(bytes(body), context={"providers": providers})
    except ValidationError as exc:
        return _error(422, "invalid_request", _describe(exc))


def _list_models(provider: ServiceProvider, api_key: str) -> JSONResponse:
    """The provider's model ids, as seen by the caller's key."""
    with redacting(True):
        try:
            models = fetch_provider_models(provider.config, api_key, isolated=True)
        except Exception as exc:
            logger.warning("Model listing failed: %s", Safe(describe_error(exc)))
            status = getattr(exc, "status_code", None)
            if status in (401, 403):
                return _error(502, "auth_failed", describe_error(exc))
            return _error(502, "listing_failed", describe_error(exc))
    # A provider could answer with the key itself.
    return JSONResponse({"models": [m for m in models if api_key not in m]}, headers=_HEADERS)


def _options(source_url: str, providers: dict[str, ServiceProvider]) -> dict[str, object]:
    """Everything the page builds itself from."""
    return {
        "providers": [
            {
                "id": name,
                "label": p.label,
                "verified": p.verified,
                "default_model": p.default_model,
            }
            for name, p in providers.items()
        ],
        "source_url": source_url,
        "languages": LANGUAGES,
        "default_language": DEFAULT_LANGUAGE,
        "strings": strings(),
        "fields": [
            {
                "name": f.name,
                "label_key": f.label_key,
                "hint_key": f.hint_key,
                "placeholder": f.placeholder,
                "multiline": f.multiline,
                "max_length": f.max_length,
            }
            for f in SERVICE_FIELDS
        ],
        "require_one_of": REQUIRE_ONE_OF,
        "json_template": {
            lang: {
                name: value
                for name, value in json_template(translator(lang)).items()
                if name in {f.name for f in SERVICE_FIELDS}
            }
            for lang in LANGUAGES
        },
        "formats": [
            {
                "id": f.id,
                "label_key": f.label_key,
                "filename": f.filename,
                "media_type": f.media_type,
                "primary": f.primary,
                "uses_llm": f.uses_llm,
            }
            for f in EXPORT_FORMATS
        ],
    }


def create_app(
    config_path: Path | None = None,
    limits: Limits | None = None,
    exit_process: Callable[[], None] | None = None,
    providers_path: Path | None = None,
    allow_loopback: bool | None = None,
) -> FastAPI:
    path = config_path or Path(
        os.environ.get("GEMA_SERVICE_CONFIG") or _ROOT.parent / "config" / "agents.yaml"
    )
    config = load_config(path)
    providers = load_providers(
        providers_path
        or Path(
            os.environ.get("GEMA_SERVICE_PROVIDERS") or _ROOT.parent / "config" / "providers.yaml"
        ),
        # Only for a stub on this machine: see the README.
        allow_loopback=(
            os.environ.get("GEMA_SERVICE_ALLOW_LOOPBACK") == "1"
            if allow_loopback is None
            else allow_loopback
        ),
    )
    # Missing means a broken deployment: fail at startup.
    dataverse = load_dataverse_export_config(_ROOT.parent / "config" / "dataverse_export.yaml")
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

    def static(name: str, media_type: str) -> Callable[[], Response]:
        def serve() -> Response:
            return FileResponse(_STATIC / name, media_type=media_type, headers=_HEADERS)

        return serve

    for route, (name, media_type) in _PAGE.items():
        app.add_api_route(route, static(name, media_type), methods=["GET"])

    page_options = _options(source_url, providers)

    @app.get("/options")
    def options() -> JSONResponse:
        return JSONResponse(page_options, headers=_HEADERS)

    # POST, so that nothing typed on the page ends up in a URL.
    @app.post("/agents")
    async def agents(request: Request) -> Response:
        parsed = await _parse(request, AgentsRequest, providers)
        if isinstance(parsed, JSONResponse):
            return parsed
        shown = config_for(config, providers[parsed.provider].config, parsed.model)
        return JSONResponse(
            {
                "agents": [
                    {
                        "name": agent.name,
                        "description": agent.description,
                        "provider": agent.provider,
                        "model": agent.model,
                        "temperature": agent.temperature,
                        "prompt": agent.prompt,
                        "rows": {
                            lang: advanced_rows(agent, translator(lang)) for lang in LANGUAGES
                        },
                    }
                    for agent in shown.agents
                ],
                "flags": [
                    {
                        "label_key": flag.label_key,
                        "tooltip_key": flag.tooltip_key,
                        # The runner does the content fetch itself (see config_for).
                        "value": flag.field == "enable_content_fetch"
                        or getattr(shown, flag.field),
                    }
                    for flag in BEHAVIOR_FLAGS
                ],
            },
            headers=_HEADERS,
        )

    @app.post("/models")
    async def models(request: Request) -> Response:
        if draining.is_set():
            return _error(503, "restarting", "The service is restarting. Try again shortly.")
        parsed = await _parse(request, KeyedRequest, providers)
        if isinstance(parsed, JSONResponse):
            return parsed
        key = parsed.api_key.get_secret_value()
        return await run_in_threadpool(_list_models, providers[parsed.provider], key)

    @app.get("/healthz")
    def healthz() -> Response:
        return Response(status_code=503 if draining.is_set() else 200)

    @app.post("/generate")
    async def generate(request: Request) -> Response:
        if draining.is_set():
            return _error(503, "restarting", "The service is restarting. Try again shortly.")
        parsed = await _parse(request, GenerateRequest, providers)
        if isinstance(parsed, JSONResponse):
            return parsed
        provider = providers[parsed.provider].config
        job = Job(parsed, provider, config, dataverse, run_limits, stop)
        headers = {**_HEADERS, "X-Accel-Buffering": "no"}
        return StreamingResponse(job.events(), media_type="text/event-stream", headers=headers)

    return app
