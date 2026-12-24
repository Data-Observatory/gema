"""Recognising failures that a user can fix."""

from __future__ import annotations

# Providers report an invalid or revoked key as a bare HTTP 401 with wording that
# varies (OpenRouter's "No auth credentials found" reads nothing like a key problem).
_AUTH_ERROR_MARKERS = (
    "401",
    "unauthorized",
    "invalid api key",
    "incorrect api key",
    "no auth credentials",
    "authenticationerror",
)


def is_auth_error(message: str) -> bool:
    """Whether *message* looks like the provider rejecting the API key."""
    lowered = message.lower()
    return any(marker in lowered for marker in _AUTH_ERROR_MARKERS)
