"""One request budget and one deadline for a whole run (opt-in).

A ``RunBudget`` is shared by every LLM client of a run. It counts each HTTP request,
whichever retry layer (SDK, Instructor, tenacity, tool loop) issued it, and clamps each
request's timeout to the time left. It also tracks the threads started under a deadline,
so a server can tell that one is still running and exit the process.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from openai import DefaultHttpxClient

from metadata_enricher.redaction import SafeError


class BudgetExceededError(httpx.TimeoutException, SafeError):
    """The run's deadline or request budget is used up. Never retried."""


class RunBudget:
    """Thread-safe request counter and deadline. ``None`` means unlimited."""

    def __init__(
        self, max_llm_requests: int | None = None, deadline_seconds: float | None = None
    ) -> None:
        self.max_llm_requests = max_llm_requests
        self.deadline = (
            None if deadline_seconds is None else time.monotonic() + deadline_seconds
        )
        self.llm_requests = 0
        # Why a request was first refused, or None if none was.
        self.refused: str | None = None
        self._lock = threading.Lock()
        self._workers: list[threading.Thread] = []

    def remaining(self) -> float | None:
        return None if self.deadline is None else max(0.0, self.deadline - time.monotonic())

    @property
    def expired(self) -> bool:
        return self.remaining() == 0.0

    @property
    def exhausted(self) -> bool:
        """No further LLM request can be made."""
        return self.expired or (
            self.max_llm_requests is not None and self.llm_requests >= self.max_llm_requests
        )

    def _refuse(self, reason: str) -> BudgetExceededError:
        self.refused = self.refused or reason
        return BudgetExceededError(reason)

    def clamp(self, timeout: float) -> float:
        """*timeout* cut to the time left. Raises if there is none."""
        remaining = self.remaining()
        if remaining is None:
            return timeout
        if remaining <= 0:
            raise self._refuse("run deadline exceeded")
        return min(timeout, remaining)

    def clamp_request(self, request: httpx.Request) -> None:
        """httpx request hook: apply the deadline to every phase of one request."""
        if self.deadline is None:
            return
        timeouts: dict[str, Any] = dict(request.extensions.get("timeout") or {})
        request.extensions["timeout"] = {
            phase: self.clamp(timeouts.get(phase) or float("inf"))
            for phase in ("connect", "read", "write", "pool")
        }

    def llm_request_hook(self, request: httpx.Request) -> None:
        """httpx request hook for LLM clients: charge one request, then clamp it."""
        self.clamp_request(request)
        with self._lock:
            if self.max_llm_requests is not None and self.llm_requests >= self.max_llm_requests:
                raise self._refuse("run LLM request budget exhausted")
            self.llm_requests += 1

    def spawn(self, target: Callable[[], object], name: str) -> threading.Thread:
        """Start a tracked daemon thread carrying the caller's context."""
        thread = threading.Thread(
            target=contextvars.copy_context().run, args=(target,), name=name, daemon=True
        )
        with self._lock:
            self._workers.append(thread)
        thread.start()
        return thread

    def alive_workers(self) -> list[str]:
        """Names of spawned threads still running. Non-empty after a run means work
        outlived the deadline: a shared server should exit the process."""
        with self._lock:
            return [t.name for t in self._workers if t.is_alive()]


_current: contextvars.ContextVar[RunBudget | None] = contextvars.ContextVar(
    "gema_run_budget", default=None
)


def current_budget() -> RunBudget | None:
    return _current.get()


@contextmanager
def activate(budget: RunBudget | None) -> Iterator[None]:
    token = _current.set(budget)
    try:
        yield
    finally:
        _current.reset(token)


def budgeted_client_kwargs(budget: RunBudget) -> dict[str, Any]:
    """``OpenAI()`` arguments that put every request under *budget*. SDK retries are
    turned off so the budget is spent only by the retry layers GEMA controls."""
    return {
        "max_retries": 0,
        "http_client": DefaultHttpxClient(event_hooks={"request": [budget.llm_request_hook]}),
    }


def deadline_hook(request: httpx.Request) -> None:
    """httpx request hook for non-LLM clients; does nothing outside a budgeted run."""
    budget = _current.get()
    if budget is not None:
        budget.clamp_request(request)
