"""Visor's language choice and lookup.

The strings themselves live in metadata_enricher/ui_shared/translations.py, shared
with the public web page.

Language choice lives in NiceGUI's app.storage.user (a signed per-browser
cookie, see visor/settings.py's storage_secret()) rather than the shared
settings.json used for API keys -- keeping it per-browser matters for
hosted mode (see visor/AGENTS.md's session-isolation history): one
person's language choice must never change the UI language for anyone
else connected to the same process. current_language()/set_language()
must only be called from inside a NiceGUI page/event context (never at
import time), since that's what app.storage.user requires.
"""

from __future__ import annotations

from typing import Any

from metadata_enricher.ui_shared.translations import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    TRANSLATIONS,
    translate,
)
from nicegui import app

__all__ = ["DEFAULT_LANGUAGE", "LANGUAGES", "current_language", "set_language", "t"]


def current_language() -> str:
    """Normally called from inside a page render or event handler, where
    app.storage.user resolves via the request's session cookie. Falls back
    to the default language outside that context (e.g. a unit test calling
    a page-module function directly, with no app booted at all) instead of
    raising -- t() must stay safely callable from plain, non-UI code paths
    like _handle_upload's error branch."""
    try:
        value = app.storage.user.get("language", DEFAULT_LANGUAGE)
    except RuntimeError:
        return DEFAULT_LANGUAGE
    return value if value in TRANSLATIONS else DEFAULT_LANGUAGE


def set_language(language: str) -> None:
    app.storage.user["language"] = language if language in TRANSLATIONS else DEFAULT_LANGUAGE


def t(key: str, /, **kwargs: Any) -> str:
    """Look up *key* in the current language -- see translate() for the fallbacks."""
    return translate(current_language(), key, DEFAULT_LANGUAGE, **kwargs)
