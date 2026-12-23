"""Run one request through the pipeline on its own thread, as a stream of events.

The caller's secrets live only in this job's objects: they are never logged, written to
disk or put in the environment, and every outgoing event is scrubbed of them.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from typing import Any

from metadata_enricher.config.models import (
    DataverseExportConfig,
    PipelineConfig,
    ProviderConfig,
)
from metadata_enricher.enrichers.content_fetcher import fetch_page_content
from metadata_enricher.enrichers.net_guard import FetchGuard
from metadata_enricher.exporters.registry import (
    EXPORT_FORMATS,
    ExportContext,
    ExportFormat,
    ExportPayload,
)
from metadata_enricher.input_sources.base import InputSource
from metadata_enricher.llm.budget import RunBudget, activate, run_bounded
from metadata_enricher.orchestrator import ProgressEvent
from metadata_enricher.pipeline import Pipeline, PipelineResult
from metadata_enricher.redaction import Safe, describe_error, redacting
from metadata_enricher.run_options import OrcidCredentials, RunOptions
from metadata_enricher.schemas import get_registry
from metadata_enricher.types import MetadataDocument, ResourceDescription, TokenUsage
from metadata_enricher.ui_shared.errors import is_auth_error

from service.models import GenerateRequest
from service.providers import config_for, dataverse_for

# Under the package's name: while redacting, records of any other logger are replaced whole,
# which would hide even the error class from the operator.
logger = logging.getLogger("metadata_enricher.service")

_MAX_WORKERS = 5
_FETCH_SECONDS = 30.0
_REDACTED = "[redacted]"
_FORMATS = {f.id: f for f in EXPORT_FORMATS}
_PRIMARY = next(f for f in EXPORT_FORMATS if f.primary)
# The Dataverse Subject call, made after the run's own budget is closed.
_SUBJECT_REQUESTS = 3
_SUBJECT_SECONDS = 30.0
_SUBJECT_MIN_SECONDS = 5.0


@dataclass(frozen=True)
class Limits:
    deadline_seconds: float = 240.0
    # Outer limit of a request, above the deadline: past it the process exits.
    request_timeout: float = 270.0
    heartbeat_seconds: float = 10.0
    exit_delay: float = 1.0  # lets the last event reach the client


class _OneResource(InputSource):
    def __init__(self, resource: ResourceDescription) -> None:
        self._resource = resource

    def list_sources(self, pattern: str = "*") -> list[str]:
        return ["request"]

    def fetch(self, source: str) -> ResourceDescription:
        return self._resource


class Job:
    def __init__(
        self,
        request: GenerateRequest,
        provider: ProviderConfig,
        config: PipelineConfig,
        dataverse: DataverseExportConfig,
        limits: Limits,
        exit_process: Callable[[], None],
    ) -> None:
        self._request = request
        self._provider = provider
        self._config = config_for(config, provider, request.model)
        self._dataverse = dataverse
        self._limits = limits
        self._exit_process = exit_process
        self._events: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._lock = threading.Lock()
        self._finished = False
        self._exiting = False
        # Workers still running after the run; any of them means the process must exit.
        self._alive: list[str] = []
        secrets = [request.api_key, request.orcid_client_secret]
        # As they would appear inside a JSON string.
        self._secrets = [json.dumps(s.get_secret_value())[1:-1] for s in secrets if s is not None]

    def events(self) -> Iterator[str]:
        """Start the job and yield server-sent events up to ``result`` or ``error``."""
        started = time.monotonic()
        # The watchdog holds even if the client disconnects and nobody reads this stream.
        watchdog = threading.Timer(self._limits.request_timeout, self._time_out)
        watchdog.daemon = True
        watchdog.start()
        threading.Thread(target=self._run, args=(watchdog,), name="job", daemon=True).start()
        while True:
            try:
                name, data = self._events.get(timeout=self._limits.heartbeat_seconds)
            except queue.Empty:
                name, data = "heartbeat", {"elapsed": round(time.monotonic() - started)}
            yield self._format(name, data)
            if name in ("result", "error"):
                if self._exiting or self._alive:
                    # Lambda freezes the process once the response ends: stay open
                    # until it has exited, so the work cannot resume in a later request.
                    time.sleep(self._limits.exit_delay * 2)
                return

    def _format(self, name: str, data: dict[str, Any]) -> str:
        # ASCII only: a raw U+2028 ends the line for the page's parser, and a lone
        # surrogate cannot be encoded. Either would lose a finished run.
        text = json.dumps(data, default=str)
        for secret in self._secrets:
            text = text.replace(secret, _REDACTED)
        return f"event: {name}\ndata: {text}\n\n"

    def _finish(self, name: str, data: dict[str, Any]) -> None:
        """Send the terminal event, once."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
        self._events.put((name, data))

    def _exit_soon(self) -> None:
        logger.error("Work outlived its time limit: exiting the process")
        timer = threading.Timer(self._limits.exit_delay, self._exit_process)
        timer.daemon = True
        timer.start()

    def _time_out(self) -> None:
        self._exiting = True
        self._finish("error", {"code": "timeout", "message": "The request took too long."})
        self._exit_soon()

    def _run(self, watchdog: threading.Timer) -> None:
        alive = self._alive
        try:
            with redacting(True):
                try:
                    self._generate(alive)
                except Exception as exc:
                    logger.error("Run failed: %s", Safe(describe_error(exc)))
                    self._finish(
                        "error",
                        {"code": "internal", "message": f"Run failed: {describe_error(exc)}"},
                    )
        finally:
            watchdog.cancel()
            if alive:
                self._exit_soon()

    def _generate(self, alive: list[str]) -> None:
        request = self._request
        deadline = time.monotonic() + self._limits.deadline_seconds
        fields = {k: v for k, v in request.resource.items() if v is not None}
        warnings: list[str] = []
        url = fields.get("url")
        if url and not fields.get("fetched_content"):
            self._events.put(("progress", {"kind": "fetching_page"}))
            content = self._fetch_page(url, alive)
            if content:
                fields["fetched_content"] = content
            elif fields.get("title") or fields.get("description"):
                warnings.append("The page could not be read; only the given details were used.")
            else:
                self._finish(
                    "error",
                    {
                        "code": "page_unreadable",
                        "message": "The page could not be read. Add a title or a description.",
                    },
                )
                return

        orcid = None
        if request.orcid_client_id and request.orcid_client_secret:
            orcid = OrcidCredentials(request.orcid_client_id, request.orcid_client_secret)
        options = RunOptions.public_service(
            api_keys={request.provider: request.api_key.get_secret_value()},
            orcid_credentials=orcid,
            deadline_seconds=max(1.0, deadline - time.monotonic()),
        )
        pipeline = Pipeline(
            self._config,
            max_workers=self._provider.max_workers or _MAX_WORKERS,
            options=options,
            on_progress=self._progress,
        )
        result = pipeline.run(_OneResource(ResourceDescription(**fields)))[0]
        alive.extend(result.alive_workers)
        self._report(result, warnings, deadline, alive)

    def _fetch_page(self, url: str, alive: list[str]) -> str | None:
        budget = RunBudget(None, min(_FETCH_SECONDS, self._limits.deadline_seconds))
        guard = FetchGuard()
        try:
            with activate(budget):
                return run_bounded(lambda: fetch_page_content(url, guard=guard), "gema-content")
        except Exception as exc:
            logger.warning("Content fetch failed: %s", Safe(describe_error(exc)))
            return None
        finally:
            alive.extend(budget.alive_workers())

    def _progress(self, event: ProgressEvent) -> None:
        self._events.put(("progress", asdict(event)))

    def _report(
        self, result: PipelineResult, warnings: list[str], deadline: float, alive: list[str]
    ) -> None:
        if not result.success or result.document is None:
            message = result.error or "No metadata was produced."
            if result.budget_exhausted:
                message = f"{result.budget_exhausted}. {message}"
            code = "auth_failed" if is_auth_error(message) else "generation_failed"
            self._finish("error", {"code": code, "message": message})
            return
        document = result.document
        context = ExportContext(schema=get_registry().get(self._config.schema_name))
        cdif = _PRIMARY.convert(document, context).data
        warnings = warnings + result.warnings
        exports: dict[str, Any] = {}
        usage = result.token_usage.model_dump(exclude={"model"})
        models = dict(result.models_used)
        for name in dict.fromkeys(self._request.exports):
            export = _FORMATS[name]
            try:
                if name == "dataverse":
                    payload = self._to_dataverse(
                        export, document, deadline, alive, warnings, models
                    )
                else:
                    payload = export.convert(document, context)
            except Exception as exc:
                warnings.append(f"{name} export failed: {describe_error(exc)}")
                continue
            exports[name] = payload.data
            warnings += payload.warnings
            for key in usage:
                usage[key] += getattr(payload.token_usage, key)
        self._finish(
            "result",
            {
                "cdif": cdif,
                "exports": exports,
                "warnings": warnings,
                "guardrail_events": [e.model_dump() for e in result.guardrail_events],
                "models_used": models,
                "token_usage": TokenUsage(**usage, model=result.token_usage.model).model_dump(),
            },
        )

    def _to_dataverse(
        self,
        export: ExportFormat,
        document: MetadataDocument,
        deadline: float,
        alive: list[str],
        warnings: list[str],
        models: dict[str, str],
    ) -> ExportPayload:
        """The Dataverse export, with the Subject call only if asked for and there is time."""
        request = self._request
        plain = ExportContext(
            dataverse=dataverse_for(self._dataverse, self._provider, request.model, False)
        )
        if not request.classify_subject:
            return export.convert(document, plain)
        left = deadline - time.monotonic()
        if left < _SUBJECT_MIN_SECONDS:
            warnings.append("No time left to classify the Dataverse Subject.")
            return export.convert(document, plain)
        budget = RunBudget(_SUBJECT_REQUESTS, min(_SUBJECT_SECONDS, left))
        context = ExportContext(
            dataverse=dataverse_for(self._dataverse, self._provider, request.model, True),
            provider=self._provider,
            api_key=request.api_key.get_secret_value(),
            isolated=True,
            budget=budget,
        )
        try:
            payload = export.convert(document, context)
        except Exception as exc:
            logger.warning("Subject classification failed: %s", Safe(describe_error(exc)))
            warnings.append(f"Dataverse: {describe_error(exc)}")
            return export.convert(document, plain)
        finally:
            alive.extend(budget.alive_workers())
        models[self._dataverse.agent.id] = payload.token_usage.model or request.model
        return payload
