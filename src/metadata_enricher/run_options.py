"""Per-run safety options for running GEMA in a process shared by strangers.

Every default leaves behaviour as it is for the CLI and Visor.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import SecretStr

from metadata_enricher.enrichers.net_guard import FetchGuard


@dataclass(frozen=True)
class OrcidCredentials:
    """A caller's own ORCID public API client. A plain string secret is wrapped."""

    client_id: str
    client_secret: SecretStr = field(repr=False)

    def __post_init__(self) -> None:
        secret: object = self.client_secret
        if isinstance(secret, str):
            secret = SecretStr(secret)
            object.__setattr__(self, "client_secret", secret)
        if not (
            isinstance(self.client_id, str)
            and self.client_id.strip()
            and isinstance(secret, SecretStr)
            and secret.get_secret_value().strip()
        ):
            raise ValueError("ORCID credentials need both a client id and a client secret")


@dataclass(frozen=True)
class RunOptions:
    """Pass to ``Pipeline(config, options=...)``."""

    # Disk cache of LLM responses (keyed without provider or caller).
    use_response_cache: bool = True
    # Process-global cache of LLM clients (each holds its key in plain text).
    use_client_cache: bool = True
    # Provider name -> API key for this run. Never logged or shown in repr().
    api_keys: Mapping[str, str] | None = field(default=None, repr=False)
    # Fail closed: a missing or blank entry in api_keys is an error; no environment fallback.
    require_explicit_keys: bool = False
    # Per resource: total LLM HTTP requests across all agents and retry layers.
    max_llm_requests: int | None = None
    # Per resource: wall-clock limit, passed into LLM and HTTP timeouts.
    deadline_seconds: float | None = None
    # Guard fetches of user-influenced URLs (disables the JS render and SHACL steps).
    guard_fetch: FetchGuard | None = None
    # Look up ORCID iDs with the ORCID_CLIENT_ID/SECRET of the server's environment.
    use_server_orcid: bool = True
    # The caller's own ORCID client, used instead of the server's (which is then ignored).
    orcid_credentials: OrcidCredentials | None = None
    # Disk cache of identifier lookups, which holds names taken from users' records.
    share_identifier_cache: bool = True
    # Keep provider error text and user content out of logs and returned errors.
    redact_errors: bool = False

    @classmethod
    def public_service(
        cls,
        api_keys: Mapping[str, str],
        *,
        max_llm_requests: int = 20,
        deadline_seconds: float = 240.0,
        guard: FetchGuard | None = None,
        orcid_credentials: OrcidCredentials | None = None,
    ) -> RunOptions:
        """Everything on: for a bring-your-own-key service."""
        return cls(
            use_response_cache=False,
            use_client_cache=False,
            api_keys=dict(api_keys),
            require_explicit_keys=True,
            max_llm_requests=max_llm_requests,
            deadline_seconds=deadline_seconds,
            guard_fetch=guard or FetchGuard(),
            redact_errors=True,
            use_server_orcid=False,
            orcid_credentials=orcid_credentials,
            share_identifier_cache=False,
        )

    @property
    def limited(self) -> bool:
        return self.max_llm_requests is not None or self.deadline_seconds is not None

    @property
    def changes_llm_clients(self) -> bool:
        return (
            not self.use_response_cache
            or not self.use_client_cache
            or self.api_keys is not None
            or self.require_explicit_keys
            or self.limited
        )
