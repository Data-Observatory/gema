"""Keep provider error text and user content out of logs and returned errors.

Opt-in per run (``RunOptions.redact_errors``). Inside ``redacting(True)``:

* every log record from this package keeps its format string but loses its arguments
  (numbers and ``Safe`` strings survive; exceptions become their class name);
* every record from any other library (instructor, openai, httpx, ...) is replaced
  whole, since those format provider and URL text into the message itself;
* ``error_text()`` returns only an error's class and HTTP status.

The state is a context variable, so other concurrent runs are unaffected. ``warnings.warn``
output is not covered.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_PACKAGE = "metadata_enricher"
_REDACTED = "[redacted]"
_active: ContextVar[bool] = ContextVar("gema_redacting", default=False)
_install_lock = threading.Lock()


class Safe(str):
    """A string that holds no user content (agent id, field name) and may be logged."""

    def __repr__(self) -> str:
        return str.__repr__(self)


class SafeError(Exception):
    """Mixin for this package's own errors, whose messages carry no user or provider text."""


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def describe_error(exc: BaseException) -> str:
    """Class name (and HTTP status) of *exc*'s underlying cause, without its message."""
    chain = list(_chain(exc))
    for item in chain:
        if isinstance(item, SafeError):
            return str(item)
    for item in chain:
        status = getattr(item, "status_code", None)
        if isinstance(status, int):
            return f"{type(item).__name__} (HTTP {status})"
    return type(chain[-1]).__name__


def error_text(exc: BaseException) -> str:
    """``str(exc)``, or ``describe_error(exc)`` while redacting."""
    return describe_error(exc) if _active.get() else str(exc)


def redacting_active() -> bool:
    return _active.get()


def _scrub(value: Any) -> Any:
    """Idempotent: whatever it returns, it returns unchanged when given again."""
    if isinstance(value, (int, float, Safe)) or value is None:
        return value
    if isinstance(value, BaseException):
        return Safe(describe_error(value))
    return Safe(_REDACTED)


def _scrub_record(record: logging.LogRecord) -> None:
    ours = record.name == _PACKAGE or record.name.startswith(f"{_PACKAGE}.")
    if not ours:
        record.msg, record.args = f"[redacted log record from {record.name}]", ()
    elif not isinstance(record.msg, str):
        record.msg, record.args = str(_scrub(record.msg)), ()
    elif isinstance(record.args, tuple):
        record.args = tuple(_scrub(a) for a in record.args)
    elif record.args:  # a mapping: keep the template only
        record.args = ()
    record.exc_info = record.exc_text = record.stack_info = None


def _install() -> None:
    """Wrap ``Logger.makeRecord``: it sees the record after ``extra=`` is applied and
    after whatever record factory is installed, including one installed later. Checked
    on every use, in case something replaced the method without calling the previous one."""
    with _install_lock:
        previous = logging.Logger.makeRecord
        if getattr(previous, "_gema_redaction", False):
            return

        def make_record(
            self: logging.Logger, *args: Any, **kwargs: Any
        ) -> logging.LogRecord:
            record = previous(self, *args, **kwargs)
            if _active.get():
                _scrub_record(record)
                # makeRecord(name, level, fn, lno, msg, args, exc_info, func, extra, sinfo)
                extra = args[8] if len(args) > 8 else kwargs.get("extra")
                for key in extra or ():
                    record.__dict__[key] = _scrub(record.__dict__[key])
            return record

        make_record._gema_redaction = True  # type: ignore[attr-defined]  # marker read above
        logging.Logger.makeRecord = make_record  # type: ignore[method-assign]  # deliberate patch


@contextmanager
def redacting(enabled: bool = True) -> Iterator[None]:
    """Redact for the duration of the block (and in threads started with its context)."""
    if not enabled:
        yield
        return
    _install()
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)
