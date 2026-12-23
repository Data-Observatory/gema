"""FastAPI app: the static page, the menu and the streaming ``POST /generate``."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from metadata_enricher.config.loader import load_config
from metadata_enricher.exporters.dataverse import load_dataverse_export_config
from metadata_enricher.exporters.registry import EXPORT_FORMATS
from metadata_enricher.ui_shared.agents import BEHAVIOR_FLAGS, advanced_rows
from metadata_enricher.ui_shared.fields import INPUT_FIELDS, REQUIRE_ONE_OF, json_template
from metadata_enricher.ui_shared.translations import DEFAULT_LANGUAGE, LANGUAGES
from pydantic import ValidationError

from service.menu import MENU, config_for
from service.models import SERVICE_FIELDS, GenerateRequest
from service.runner import Job, Limits
from service.strings import strings, translator

# Room for a pasted fetched_content at its field limit.
MAX_BODY_BYTES = 500_000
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


def _options(source_url: str) -> dict[str, object]:
    """Everything the page builds itself from."""
    return {
        "menu": [
            {"provider": e.provider, "label": e.label, "model": e.model} for e in MENU.values()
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
) -> FastAPI:
    path = config_path or Path(
        os.environ.get("GEMA_SERVICE_CONFIG") or _ROOT.parent / "config" / "agents.yaml"
    )
    config = load_config(path)
    missing = set(MENU) - {p.name for p in config.providers}
    if missing:
        raise ValueError(f"config has no provider entry for: {', '.join(sorted(missing))}")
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

    def static(name: str) -> Callable[[], Response]:
        def serve() -> Response:
            return FileResponse(_STATIC / name, headers=_HEADERS)

        return serve

    for route, name in (("/", "index.html"), ("/app.js", "app.js"), ("/style.css", "style.css")):
        app.add_api_route(route, static(name), methods=["GET"])

    page_options = _options(source_url)

    @app.get("/options")
    def options() -> JSONResponse:
        return JSONResponse(page_options, headers=_HEADERS)

    @app.get("/agents")
    def agents(provider: str = "") -> JSONResponse:
        entry = MENU.get(provider)
        if entry is None:
            return _error(422, "invalid_request", "Unknown provider.")
        shown = config_for(config, entry)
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
        job = Job(parsed, config, dataverse, run_limits, stop)
        headers = {**_HEADERS, "X-Accel-Buffering": "no"}
        return StreamingResponse(job.events(), media_type="text/event-stream", headers=headers)

    return app
