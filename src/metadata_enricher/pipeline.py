"""End-to-end pipeline wiring all components together."""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from metadata_enricher.agents.registry import AgentRegistry, LLMClientFactory
from metadata_enricher.config.models import PipelineConfig, ProviderConfig, ReasoningEffort
from metadata_enricher.enrichers.country_extractor import CountryExtractor
from metadata_enricher.enrichers.grounding import check_grounding, normalize_text
from metadata_enricher.enrichers.source_fields import enforce_source_fields
from metadata_enricher.input_sources.base import InputSource
from metadata_enricher.llm.base import LLMClient
from metadata_enricher.llm.budget import (
    BudgetExceededError,
    RunBudget,
    activate,
    current_budget,
)
from metadata_enricher.llm.factory import create_llm_client
from metadata_enricher.merger import MetadataMerger
from metadata_enricher.orchestrator import Orchestrator, ProgressCallback
from metadata_enricher.redaction import error_text, redacting, redacting_active
from metadata_enricher.run_options import RunOptions
from metadata_enricher.schemas import get_registry
from metadata_enricher.schemas.base import Schema, SchemaRegistry
from metadata_enricher.types import (
    AgentResult,
    GuardrailEvent,
    MetadataDocument,
    ResourceDescription,
    TokenUsage,
    jsonld_list_unwrap,
)
from metadata_enricher.validation import PreFlightValidator

if TYPE_CHECKING:
    from metadata_enricher.enrichers.doi_resolver import DOIResolverEnricher
    from metadata_enricher.enrichers.identifier_enricher import IdentifierEnricher

logger = logging.getLogger(__name__)

# See the copyrightHolder cascade in Pipeline._process_resource (step 3).
_DATOS_ABIERTOS_LICENSE = "Datos Abiertos del Estado de Chile"
_STATE_COPYRIGHT_HOLDER = "Estado de Chile"

# Same instance/behavior as agents/base.py's — reused here so identifier
# enrichment sees the same country hint the agents' own prompts were given.
_country_extractor = CountryExtractor()

# Trailing qualifiers config/agents.yaml's shared system prompt explicitly
# tells agents to strip from an org name (e.g. "Ministerio de Hacienda -
# Gobierno de Chile" -> "Ministerio de Hacienda") before it becomes
# schema:publisher/schema:creator's schema:name. resource.publisher (an
# input-supplied, unprocessed string) can carry these when used as a
# fallback below -- reapplying the same normalization keeps the fallback
# from reintroducing exactly what the prompt already forbids. Deliberately
# narrow (only the two forms observed in real fixtures) rather than a
# general free-text cleanup -- see Open Question O-4 in
# docs/codata_mcp_croissant_cdifspecs.md Appendix B if this needs to grow.
_TRAILING_GOBIERNO_SUFFIX_RE = re.compile(r"\s*-\s*Gobierno de Chile\s*$", re.IGNORECASE)
_TRAILING_COUNTRY_PAREN_RE = re.compile(r"\s*\(Chile\)\s*$", re.IGNORECASE)


def _normalize_fallback_org_name(name: str) -> str:
    name = _TRAILING_GOBIERNO_SUFFIX_RE.sub("", name)
    name = _TRAILING_COUNTRY_PAREN_RE.sub("", name)
    return name.strip()


class PipelineResult:
    """Result of processing a single resource."""

    def __init__(
        self,
        resource: ResourceDescription,
        document: MetadataDocument | None = None,
        error: str | None = None,
        source_path: str | None = None,
        warnings: list[str] | None = None,
        token_usage: TokenUsage | None = None,
        models_used: dict[str, str] | None = None,
        guardrail_events: list[GuardrailEvent] | None = None,
    ) -> None:
        self.resource = resource
        self.document = document
        self.error = error
        self.source_path = source_path
        self.warnings = warnings or []
        self.token_usage = token_usage if token_usage is not None else TokenUsage()
        self.models_used = models_used or {}
        # Advisory, never part of `warnings` (which drives the CLI exit code).
        self.guardrail_events = guardrail_events or []
        # Set only for runs with a request budget or deadline (RunOptions).
        # Non-empty alive_workers: a shared server should exit the process.
        self.alive_workers: list[str] = []
        self.budget_exhausted: str | None = None

    @property
    def success(self) -> bool:
        return self.error is None and self.document is not None


def _options_llm_factory(options: RunOptions, budget: RunBudget | None) -> LLMClientFactory:
    """The client factory for one resource of a run with non-default client options."""

    def factory(
        provider: ProviderConfig,
        model: str,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        extra_body: dict[str, Any] | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> LLMClient:
        return create_llm_client(
            provider,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
            reasoning_effort=reasoning_effort,
            api_key=(options.api_keys or {}).get(provider.name),
            require_api_key=options.require_explicit_keys,
            use_cache=options.use_response_cache,
            use_client_cache=options.use_client_cache,
            budget=budget,
        )

    return factory


_T = TypeVar("_T")


def _bounded(call: Callable[[], _T]) -> _T:
    """Run *call*, but give up when the run deadline passes.

    Per-request timeouts do not bound a registry that trickles its answer, or a chain of
    lookups. The abandoned thread is reported by ``RunBudget.alive_workers()``, so *call*
    must not mutate anything the caller keeps using. Without a deadline, just calls it.
    """
    budget = current_budget()
    if budget is None or budget.deadline is None:
        return call()
    done: list[_T] = []
    failed: list[Exception] = []

    def work() -> None:
        try:
            done.append(call())
        except Exception as exc:  # re-raised on the calling thread
            failed.append(exc)

    budget.spawn(work, "gema-enrich").join(budget.remaining())
    if failed:
        raise failed[0]
    if not done:
        raise BudgetExceededError("run deadline exceeded")
    return done[0]


def _aggregate_token_usage(agent_results: list[AgentResult]) -> TokenUsage:
    """Sum token usage across agent_results, once per underlying LLM call.

    BaseAgent.run() attaches the *same* TokenUsage instance to every
    AgentResult it produces for a single call (one call -> N fields -> N
    AgentResults) — summing naively would multiply every agent's real cost
    by its field count. Dedup by object identity instead, which is exactly
    what's shared across those N results (confirmed: pydantic reuses the
    instance passed to a model field rather than copying it).
    """
    seen: set[int] = set()
    total = TokenUsage()
    for result in agent_results:
        usage = result.token_usage
        if id(usage) in seen:
            continue
        seen.add(id(usage))
        total = TokenUsage(
            prompt_tokens=total.prompt_tokens + usage.prompt_tokens,
            completion_tokens=total.completion_tokens + usage.completion_tokens,
            total_tokens=total.total_tokens + usage.total_tokens,
        )
    return total


def _build_models_used(agent_results: list[AgentResult], registry: AgentRegistry) -> dict[str, str]:
    """Map agent id -> the resolved model it actually ran with (e.g. what an
    OpenRouter "~...-latest" alias actually served), for display -- so a
    user relying on an auto-updating alias can confirm the real version.

    Skips an agent entirely when its TokenUsage carries no model (a mock/
    fake client, or a cache hit -- both already report zero usage for the
    same reason, see _aggregate_token_usage's docstring).
    """
    field_to_agent = {
        field_name: config.id
        for config in registry.get_agent_configs()
        for field_name in config.fields
    }
    models: dict[str, str] = {}
    seen: set[int] = set()
    for result in agent_results:
        agent_id = field_to_agent.get(result.field_name)
        if agent_id is None or id(result.token_usage) in seen:
            continue
        seen.add(id(result.token_usage))
        if result.token_usage.model:
            models[agent_id] = result.token_usage.model
    return models


class Pipeline:
    """End-to-end metadata enrichment pipeline.

    Wires together:
        InputSource -> PreFlightValidator -> AgentRegistry -> Orchestrator -> Merger

    Errors are isolated per resource so that a single failure never blocks
    the rest of the batch.
    """

    def __init__(
        self,
        config: PipelineConfig,
        schema_registry: SchemaRegistry | None = None,
        llm_factory: LLMClientFactory | None = None,
        max_workers: int = 4,
        allow_partial: bool = False,
        identifier_enricher: IdentifierEnricher | None = None,
        doi_resolver: DOIResolverEnricher | None = None,
        options: RunOptions | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self._config = config
        self._registry = schema_registry or get_registry()
        self._schema: Schema = self._registry.get(config.schema_name)
        self._llm_factory = llm_factory
        self._options = options or RunOptions()
        if llm_factory is not None and self._options.changes_llm_clients:
            raise ValueError(
                "RunOptions key, cache and budget settings cannot be applied to a custom "
                "llm_factory; pass one or the other"
            )
        self._on_progress = on_progress
        self._max_workers = max_workers
        self._allow_partial = allow_partial
        self._validator = PreFlightValidator()
        # Explicit injection (e.g. a fake in tests) always wins. Otherwise, build
        # the real ROR/ISNI/ORCID-backed enricher only if the config asks for it —
        # constructing it unconditionally would mean every Pipeline() call
        # touches the network-backed IdentifierResolver's clients.
        self._enricher = identifier_enricher
        if self._enricher is None and config.enable_identifier_enrichment:
            from metadata_enricher.enrichers.identifier_enricher import IdentifierEnricher
            from metadata_enricher.enrichers.identifier_overrides import IdentifierOverrides
            from metadata_enricher.enrichers.identifier_resolver import IdentifierResolver

            overrides_path = (
                Path(config.identifier_overrides_path)
                if config.identifier_overrides_path
                else None
            )
            private: dict[str, Any] = {}
            own_orcid = self._options.orcid_credentials
            if own_orcid is not None or not self._options.use_server_orcid:
                from metadata_enricher.enrichers.orcid_client import ORCIDClient

                private["orcid_client"] = (
                    ORCIDClient(use_env=False)
                    if own_orcid is None
                    else ORCIDClient(
                        client_id=own_orcid.client_id,
                        client_secret=own_orcid.client_secret.get_secret_value(),
                        use_env=False,
                    )
                )
            if not self._options.share_identifier_cache:
                private["use_cache"] = False
            self._enricher = IdentifierEnricher(
                IdentifierResolver(overrides=IdentifierOverrides(overrides_path), **private)
            )

        # Same explicit-injection-wins, opt-in-only-if-configured pattern as
        # the identifier enricher above.
        self._doi_resolver = doi_resolver
        if self._doi_resolver is None and config.enable_doi_resolution:
            from metadata_enricher.enrichers.crossref_client import CrossrefClient
            from metadata_enricher.enrichers.doi_resolver import DOIResolverEnricher

            self._doi_resolver = DOIResolverEnricher(CrossrefClient())

    def run(self, input_source: InputSource, pattern: str = "*.json") -> list[PipelineResult]:
        """Run the full pipeline on all resources matching *pattern*.

        For each resource:
        1. Fetch resource data from the input source.
        2. Validate the resource (PreFlightValidator).
        3. Build an AgentRegistry from pipeline config.
        4. Execute the Orchestrator (parallel agents).
        5. Merge agent results into a MetadataDocument.

        Every resource is processed independently — a failure in one does
        not affect the others.
        """
        with redacting(self._options.redact_errors):
            sources = input_source.list_sources(pattern)
            if not sources:
                logger.warning("No input sources found matching pattern '%s'", pattern)
                return []
            return [self._run_source(input_source, source_path) for source_path in sources]

    def _run_source(self, input_source: InputSource, source_path: str) -> PipelineResult:
        """Fetch and process one source, under its own budget if limits are set."""
        logger.info("Processing: %s", source_path)
        try:
            resource = input_source.fetch(source_path)
        except Exception as exc:
            logger.error("Failed to fetch %s: %s", source_path, exc)
            return PipelineResult(
                resource=ResourceDescription(),
                error=f"Fetch failed: {error_text(exc)}",
                source_path=source_path,
            )

        budget = (
            RunBudget(self._options.max_llm_requests, self._options.deadline_seconds)
            if self._options.limited
            else None
        )
        with activate(budget):
            # Auto-fetch page content (opt-in) BEFORE orchestration — agents read
            # resource.fetched_content synchronously while formatting their prompt,
            # so it must be populated before the orchestrator's wave executes.
            resource = self._maybe_fetch_content(resource)
            result = self._process_resource(resource)
        result.source_path = source_path
        if budget is not None:
            result.alive_workers = budget.alive_workers()
            result.budget_exhausted = budget.refused
        return result

    def _maybe_fetch_content(self, resource: ResourceDescription) -> ResourceDescription:
        """Best-effort, opt-in auto-fetch of *resource.url*'s page text into
        ``resource.fetched_content``.

        Only fetches when all of the following hold:
        - ``config.enable_content_fetch`` is True (off by default — no
          behavior/cost/determinism change for existing users unless they
          explicitly opt in).
        - ``resource.fetched_content`` is empty/None — caller-supplied content
          is never overwritten; this stays a passthrough field by default.
        - ``resource.url`` is non-empty — nothing to fetch otherwise.

        ``config.enable_js_render_fallback`` (also off by default, and only
        consulted when the static fetch above is already enabled) additionally
        retries a too-thin/failed static fetch through a real JS engine — see
        content_fetcher.py's module docstring.

        A fetch failure (``fetch_page_content`` returns None on any error, by
        contract) is silently tolerated: resource processing continues with
        no ``fetched_content``, exactly as it does today. Wrapped in a
        try/except anyway — defense in depth, since this must never become a
        new way for a single resource's failure to abort the batch.
        """
        if not self._config.enable_content_fetch:
            return resource
        if resource.fetched_content or not resource.url:
            return resource
        try:
            from metadata_enricher.enrichers.content_fetcher import fetch_page_content

            guarded: dict[str, Any] = {}
            if self._options.guard_fetch is not None:
                guarded["guard"] = self._options.guard_fetch
            content = fetch_page_content(
                resource.url,
                js_render_fallback=self._config.enable_js_render_fallback,
                **guarded,
            )
        except Exception as exc:
            logger.warning("Content fetch failed for %s: %s", resource.url, exc)
            return resource
        if content:
            resource.fetched_content = content
        return resource

    def _process_resource(self, resource: ResourceDescription) -> PipelineResult:
        """Process a single resource through the full pipeline."""
        # 1. Validate resource
        validation = self._validator.validate_resource(resource)
        if not validation.valid:
            errors_str = "; ".join(validation.errors)
            logger.warning("Resource failed validation: %s", errors_str)
            return PipelineResult(resource=resource, error=f"Validation failed: {errors_str}")

        # 2. Build agent registry
        budget = current_budget()
        llm_factory = self._llm_factory
        if self._options.changes_llm_clients:
            llm_factory = _options_llm_factory(self._options, budget)
        try:
            registry = AgentRegistry(
                config=self._config,
                schema=self._schema,
                schema_registry=self._registry,
                llm_factory=llm_factory,
            )
        except Exception as exc:
            logger.error("Failed to build agent registry: %s", exc)
            return PipelineResult(
                resource=resource, error=f"Registry build failed: {error_text(exc)}"
            )

        # 3. Execute orchestrator (parallel agent waves)
        try:
            orchestrator = Orchestrator(
                registry, max_workers=self._max_workers, on_progress=self._on_progress
            )
            agent_results = orchestrator.run(resource)
        except Exception as exc:
            logger.error("Orchestrator failed: %s", exc)
            return PipelineResult(
                resource=resource, error=f"Orchestration failed: {error_text(exc)}"
            )

        token_usage = _aggregate_token_usage(agent_results)
        models_used = _build_models_used(agent_results, registry)

        # Every agent errored (e.g. bad API key, unreachable provider) — this must
        # surface as a failure, not a "successful" empty document.
        if agent_results and all(r.error for r in agent_results):
            distinct_errors = sorted({r.error for r in agent_results if r.error})
            summary = "; ".join(distinct_errors[:3])
            logger.error("All agents failed for resource: %s", summary)
            return PipelineResult(
                resource=resource,
                error=f"All agents failed: {summary}",
                token_usage=token_usage,
                models_used=models_used,
            )

        # 4. Merge agent results into a MetadataDocument
        try:
            merger = MetadataMerger(self._schema)
            document = merger.merge(agent_results)
        except Exception as exc:
            logger.error("Merge failed: %s", exc)
            return PipelineResult(
                resource=resource,
                error=f"Merge failed: {error_text(exc)}",
                token_usage=token_usage,
                models_used=models_used,
            )

        # schema:url fallback (Open Question #20, resolved): no agent's
        # `fields:` list in config/agents.yaml ever populates schema:url, so
        # the CDIF required floor's url|distribution OR-group could
        # previously only ever be satisfied via schema:distribution from
        # real generated output -- schema:url sat unreachable even though
        # CDIFDiscoveryOutputModel/exporters/datacite.py/exporters/
        # croissant.py all already read it. resource.url (the URL this
        # pipeline run was actually given) is a reasonable, deliberate
        # default here -- NOT a separately-verified "documented landing
        # page" the way a real schema:url extraction would be, just the
        # input page the resource description already carries. Only fires
        # when no agent produced a schema:url of its own (defensive: no
        # agent does today, but this must never clobber one that does) and
        # never invents a URL the resource didn't already have.
        #
        # resource.url is only ever a real http(s) URL, not a DOI --
        # ResourceDescription has a separate `doi` field for that (a bare
        # DOI like "10.5880/GFZ.4.1.2020.012" is a valid `resource.url`
        # value for some input sources, though, so this must still be
        # checked defensively). schema:url is typed `{"format": "uri"}` in
        # the vendored schema and both exporters treat it as a resolvable
        # web location, preferring it over their own DOI-to-URL resolution
        # -- writing a bare DOI there pre-empted that resolution and
        # regressed two real exporters (found on review).
        url = resource.url
        if not document.get_field("schema:url") and url and url.startswith(("http://", "https://")):
            document.set_field("schema:url", url)

        # Actor fallback cascade (live-eval quality gap — see
        # docs/codata_mcp_croissant_cdifspecs.md Appendix B O-4):
        # schema:publisher, schema:creator, and
        # schema:copyrightHolder came back empty on a real live run
        # (sample_input04) despite resource.publisher carrying a
        # hand-verified name — the shared system prompt already tells every
        # agent this field is authoritative when present, but a live model
        # doesn't always apply that reliably. This is the same class of
        # fix as the schema:url fallback above: fires only when the slot is
        # genuinely empty, never overrides a real agent-produced value, and
        # is deterministic (no extra LLM call).
        #
        # 1. resource.publisher -> schema:publisher, when no agent produced one.
        publisher = document.get_field("schema:publisher")
        if not publisher and resource.model_extra:
            raw_publisher = resource.model_extra.get("publisher")
            if isinstance(raw_publisher, str) and raw_publisher.strip():
                publisher_name = _normalize_fallback_org_name(raw_publisher)
                if publisher_name:
                    publisher = {"@type": ["schema:Organization"], "schema:name": publisher_name}
                    document.set_field("schema:publisher", publisher)

        publisher_display_name = publisher.get("schema:name") if isinstance(publisher, dict) else None
        if publisher_display_name:
            # 2. schema:publisher -> schema:creator, when creator is empty.
            # schema:creator is always {"@list": [...]}-wrapped by this point
            # (done in CDIFDiscoveryProfile.merge_agent_results, one layer
            # up from this method). Deep-copy publisher -- it can be the
            # very object already stored at schema:publisher (the fallback
            # branch above) or an agent-produced dict with nested values
            # (schema:identifier, schema:address, ...); a shallow dict()
            # would alias those nested values between the two fields, so a
            # future in-place mutation of one (e.g. an enricher appending
            # to a shared "@type" list) would silently corrupt the other.
            if not jsonld_list_unwrap(document.get_field("schema:creator")):
                document.set_field("schema:creator", {"@list": [copy.deepcopy(publisher)]})

        # 3. "Datos Abiertos del Estado de Chile" license -> deterministic
        # copyrightHolder "Estado de Chile", mirroring rights_funding_citations's
        # PRIORIDAD 3 (config/agents.yaml), made code so it holds when a live
        # model forgets or contradicts its own instruction. It is the specific
        # rule (the license itself names the holder), so it beats the generic
        # "holder = publisher" fallback (step 4 below, also Paso 2b of that
        # prompt) -- in both forms: when the slot is empty, and when the model
        # filled it with just the publisher's name (accent/case/whitespace
        # folded). A distinct model-produced holder is never overridden.
        # Recorded as a GuardrailEvent so the override rate is measurable.
        cascade_events: list[GuardrailEvent] = []
        licenses = document.get_field("schema:license")
        if isinstance(licenses, list) and any(
            isinstance(entry, dict) and entry.get("schema:name") == _DATOS_ABIERTOS_LICENSE
            for entry in licenses
        ):
            holder = document.get_field("schema:copyrightHolder")
            holder_action: Literal["filled", "overridden"] | None = None
            if not holder:
                holder_action = "filled"
            elif (
                isinstance(holder, str)
                and publisher_display_name
                and normalize_text(holder) == normalize_text(str(publisher_display_name))
                and holder != _STATE_COPYRIGHT_HOLDER
            ):
                holder_action = "overridden"
            if holder_action is not None:
                document.set_field("schema:copyrightHolder", _STATE_COPYRIGHT_HOLDER)
                cascade_events.append(
                    GuardrailEvent(
                        guardrail="copyright_holder",
                        action=holder_action,
                        field="schema:copyrightHolder",
                        location="schema:copyrightHolder",
                        value=holder[:200] if isinstance(holder, str) else "",
                        detail=f"license {_DATOS_ABIERTOS_LICENSE!r} -> {_STATE_COPYRIGHT_HOLDER!r}",
                    )
                )

        # 4. schema:publisher -> schema:copyrightHolder, when still empty.
        # schema:copyrightHolder is a plain string field, not a dict.
        if publisher_display_name and not document.get_field("schema:copyrightHolder"):
            document.set_field("schema:copyrightHolder", publisher_display_name)

        if not document.fields:
            logger.error("No fields extracted for resource — refusing to report success")
            return PipelineResult(
                resource=resource,
                error="No fields extracted — all agents returned empty results",
                token_usage=token_usage,
                models_used=models_used,
            )

        # Some (not all — that case returned earlier) agents failed. The resulting
        # document is missing whatever those agents were responsible for. Default
        # is to treat this as a failure too — a half-complete DataCite record
        # written to disk looks legitimate and could be published as-is. Callers
        # that want best-effort output anyway can opt in via allow_partial.
        failed = [r for r in agent_results if r.error]
        warnings: list[str] = []
        if failed:
            fields = sorted({r.field_name for r in failed})
            distinct_errors = sorted({r.error for r in failed if r.error})
            summary = "; ".join(distinct_errors[:3])
            if not self._allow_partial:
                logger.error("Partial agent failure for fields %s: %s", fields, summary)
                return PipelineResult(
                    resource=resource,
                    error=f"Fields failed: {', '.join(fields)} ({summary})",
                    token_usage=token_usage,
                    models_used=models_used,
                )
            warnings = [f"field '{r.field_name}' failed: {r.error}" for r in failed]
            logger.warning("Resource has incomplete fields (allow_partial): %s", summary)

        # 4c. Deterministic guardrails. Must run BEFORE the DOI backfill and
        # identifier enrichment below: those legitimately add values (Crossref
        # creators, ROR/ISNI ids) that are not in the source text and would
        # otherwise all be flagged as ungrounded. Advisory only -- see
        # enrichers/source_fields.py and enrichers/grounding.py.
        guardrail_events: list[GuardrailEvent] = list(cascade_events)
        if self._config.enforce_source_fields:
            try:
                guardrail_events += enforce_source_fields(document, resource)
            except Exception as exc:
                logger.warning("Source-field enforcement failed: %s", exc)
        if self._config.validate_grounding:
            try:
                guardrail_events += check_grounding(document.fields, resource)
            except Exception as exc:
                logger.warning("Grounding check failed: %s", exc)
        self._record_guardrail_events(resource, guardrail_events)

        # Under a run deadline, skip the remaining network steps once it has passed.
        out_of_time = budget is not None and budget.expired
        if out_of_time:
            warnings.append("run deadline reached: identifier lookups skipped")

        # 5. Post-merge DOI resolution (Crossref) -- runs before identifier
        # enrichment so backfilled creators/publishers still get a chance at
        # ROR/ISNI resolution below.
        if self._doi_resolver is not None and not out_of_time:
            try:
                doi_resolver, draft = self._doi_resolver, document.model_copy(deep=True)
                document = _bounded(lambda: doi_resolver.enrich(draft))
            except Exception as exc:
                logger.warning("DOI resolution failed: %s", exc)

        # 6. Post-merge identifier enrichment
        if self._enricher is not None and not out_of_time:
            try:
                detected_country = _country_extractor.extract_country(
                    html_content=resource.fetched_content, url=resource.url
                )
                enricher, draft_ids = self._enricher, document.model_copy(deep=True)
                document = _bounded(
                    lambda: enricher.enrich(draft_ids, country=detected_country)
                )
            except Exception as exc:
                logger.warning("Identifier enrichment failed: %s", exc)

        # 7. PID validation — every run, not just when explicitly requested.
        # Never blocks success: a bad/unresolvable PID becomes a warning, same
        # as an incomplete field. A registry being briefly unreachable must
        # not fail an otherwise-good resource.
        if self._config.validate_pids:
            try:
                from metadata_enricher.enrichers.pid_validator import validate_pids

                guarded: dict[str, Any] = {}
                if self._options.guard_fetch is not None:
                    guarded["guard"] = self._options.guard_fetch
                snapshot = copy.deepcopy(document.fields)
                live = self._config.validate_pids_live and not (
                    budget is not None and budget.expired
                )
                pid_checks = _bounded(lambda: validate_pids(snapshot, resolve=live, **guarded))
                warnings += [c.problem for c in pid_checks if c.problem is not None]
            except Exception as exc:
                logger.warning("PID validation failed: %s", exc)

        # 8. SHACL conformance check — opt-in, non-blocking, mirrors the
        # PID-validation step above. Duck-typed rather than importing
        # CDIFDiscoveryProfile directly: only the registered schema knows
        # whether it has a meaningful conformance check at all (see
        # PipelineConfig.validate_shacl_conformance's own docstring for why
        # this defaults off).
        if self._config.validate_shacl_conformance and self._options.guard_fetch is not None:
            # rdflib fetches any remote @context (http or file) in the document.
            warnings.append("SHACL check skipped: not available with guarded fetching")
        elif self._config.validate_shacl_conformance:
            shacl_check = getattr(self._schema, "check_shacl_conformance", None)
            if callable(shacl_check):
                try:
                    warnings += shacl_check(document)
                except Exception as exc:
                    logger.warning("SHACL conformance check failed: %s", exc)

        return PipelineResult(
            resource=resource,
            document=document,
            warnings=warnings,
            token_usage=token_usage,
            models_used=models_used,
            guardrail_events=guardrail_events,
        )

    def _record_guardrail_events(
        self, resource: ResourceDescription, events: list[GuardrailEvent]
    ) -> None:
        """Log each event and, if ``guardrail_log_path`` is set, append it as JSONL.

        Never raises: a log that cannot be written must not fail a resource.
        """
        for event in events:
            logger.info(
                "guardrail %s/%s on %s: %r (%s)",
                event.guardrail,
                event.action,
                event.location or event.field,
                event.value,
                event.detail,
            )
        log_path = self._config.guardrail_log_path
        if not events or not log_path:
            return
        try:
            path = Path(log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for event in events:
                    row = {"resource": resource.url or resource.title or "", **event.model_dump()}
                    if redacting_active():
                        row.update(resource="[redacted]", value="[redacted]", detail="[redacted]")
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Could not write guardrail log %s: %s", log_path, exc)
