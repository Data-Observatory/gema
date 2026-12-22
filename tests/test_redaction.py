"""Tests for redaction of provider error text and user content."""

from __future__ import annotations

import logging

import pytest

from metadata_enricher.redaction import Safe, describe_error, error_text, redacting


class _ProviderError(Exception):
    status_code = 401


def test_error_text_only_redacts_when_active() -> None:
    exc = _ProviderError("Incorrect API key provided: sk-secret")
    assert "sk-secret" in error_text(exc)
    with redacting(True):
        assert error_text(exc) == "_ProviderError (HTTP 401)"


def test_describe_error_names_root_cause() -> None:
    try:
        try:
            raise _ProviderError("secret")
        except _ProviderError as inner:
            raise RuntimeError("secret wrapper") from inner
    except RuntimeError as exc:
        assert describe_error(exc) == "_ProviderError (HTTP 401)"


def test_log_records_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    ours = logging.getLogger("metadata_enricher.test_redaction")
    third = logging.getLogger("instructor.test_redaction")
    with caplog.at_level(logging.DEBUG):
        with redacting(True):
            ours.warning("fetch %s for %s took %.1fs", Safe("agent1"), "http://user.url", 2.0)
            ours.error("boom: %s", _ProviderError("sk-secret"))
            third.error("API call failed: sk-secret")
            try:
                raise _ProviderError("sk-secret")
            except _ProviderError:
                ours.exception("oops")
        ours.warning("after %s", "http://user.url")
    text = caplog.text
    assert "sk-secret" not in text
    assert "fetch agent1 for [redacted] took 2.0s" in text
    assert "_ProviderError (HTTP 401)" in text
    assert "after http://user.url" in text
