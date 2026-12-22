"""Where GEMA keeps its on-disk caches."""

from __future__ import annotations

import os
from pathlib import Path


def cache_root() -> Path:
    """``$GEMA_CACHE_DIR`` if set, else ``~/.cache/gema``.

    Set the variable where the home directory is read-only (e.g. ``/tmp/gema`` on Lambda).
    Raises ``RuntimeError`` if unset and there is no home directory at all.
    """
    override = os.environ.get("GEMA_CACHE_DIR", "").strip()
    return Path(override) if override else Path.home() / ".cache" / "gema"
