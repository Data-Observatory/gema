"""Identifier resolver: ROR/ISNI fallback chain with disk caching."""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import diskcache

from metadata_enricher.llm.budget import current_budget
from metadata_enricher.paths import cache_root
from metadata_enricher.enrichers.fuzzy_matcher import match_organization, normalize_org_name
from metadata_enricher.enrichers.identifier_overrides import IdentifierOverrides
from metadata_enricher.enrichers.identifier_types import IdentifierMatch
from metadata_enricher.enrichers.isni_client import ISNIClient
from metadata_enricher.enrichers.orcid_client import ORCIDClient
from metadata_enricher.enrichers.ror_client import (
    RORClient,
    extract_country,
    extract_isni,
    extract_parent,
    get_display_name,
)

logger = logging.getLogger(__name__)

DEFAULT_TTL = timedelta(days=30)


class IdentifierResolver:
    """Resolves organization and person names to ROR/ISNI/ORCID identifiers.

    Organization resolution (``resolve``) checks, in order:
    0. A human-curated override (``IdentifierOverrides``), if one is
       configured — wins outright, no network call, not cached (it's
       already free).
    1. Check disk cache (key = SHA-256 of normalized name + country).
    2. ROR ?affiliation= endpoint, then ?query= + rapidfuzz fuzzy matching
       (threshold 90) if affiliation found nothing.
    3. If ROR found a match that already carries its own linked ISNI
       (``external_ids``), that ISNI is trusted outright and returned as-is
       — no independent ISNI SRU call is made. ROR's own linked ISNI is
       verified registry data; an independent ISNI SRU search can only ever
       demote the combined confidence/status (never raise it — see
       ``_merge_org_matches``), so it would add noise, not a real signal.
    4. Otherwise, ISNI SRU pica.nw search + fuzzy matching is attempted —
       whether or not ROR found a match, since ROR and ISNI cover different
       organizations and this is the only way to catch an ISNI when ROR's
       own record doesn't carry one (or ROR found nothing at all).
    5. If both ROR and ISNI found something at this point, the two matches
       are merged into one ``IdentifierMatch`` (``_merge_org_matches``). If
       only one source found something, that match is returned unchanged.
       If neither did, returns None (cached as a negative result).

    Person resolution (``resolve_person``) looks up ORCID by exact
    given-name/family-name (+ optional affiliation) — see its docstring for
    the ambiguity-handling policy.

    All API failures are caught and logged — the resolver never raises.
    Negative results are cached to avoid repeated API calls.
    """

    def __init__(
        self,
        ror_client: RORClient | None = None,
        isni_client: ISNIClient | None = None,
        orcid_client: ORCIDClient | None = None,
        cache_dir: Path | None = None,
        cache_ttl: timedelta = DEFAULT_TTL,
        fuzzy_threshold: float = 90.0,
        overrides: IdentifierOverrides | None = None,
        use_cache: bool = True,
    ) -> None:
        self._ror = ror_client or RORClient()
        self._isni = isni_client or ISNIClient()
        self._orcid = orcid_client or ORCIDClient()
        self._threshold = fuzzy_threshold
        self._overrides = overrides

        self._cache: diskcache.Cache | None = None
        self._cache_ttl = int(cache_ttl.total_seconds())
        if not use_cache:
            return
        try:
            cache_dir = cache_dir or cache_root() / "identifiers"
            cache_dir.mkdir(parents=True, exist_ok=True)
            self._cache = diskcache.Cache(str(cache_dir))
        except Exception as exc:
            logger.warning("Identifier cache unavailable, continuing without it: %s", exc)

    def resolve(self, name: str, country: str | None = None) -> IdentifierMatch | None:
        """Resolve an organization name, optionally boosted by a country hint.

        *country* (ISO 3166-1 alpha-2, e.g. ``"CL"`` — typically from
        ``country_extractor.CountryExtractor``) is a HINT, never a hard
        filter, reaching two different places with two different effects:
        on the ROR ``?query=``+fuzzy fallback path, a candidate whose own
        country disagrees is deprioritized during scoring (see
        ``fuzzy_matcher.match_organization``); on the ROR ``?affiliation=``
        path, it's a post-hoc sanity check on ROR's own ``chosen`` pick (see
        ``_try_ror_affiliation``) -- ROR's own disambiguation is still
        trusted over its ``score`` field per ROR's own guidance, a country
        mismatch only demotes confidence, never overrides the pick. Neither
        path reaches ISNI matching — ISNI SRU results carry no country field.

        A human-curated override (see ``IdentifierOverrides``) is checked
        first, before the disk cache and before any network call — it
        always wins over the heuristic chain below.
        """
        if not name or not name.strip():
            return None

        # Normalized once here so "cl" and "CL" share one cache entry --
        # match_organization() already normalizes internally for matching
        # purposes, but the cache key didn't, so two functionally-identical
        # hints used to cost two ROR/ISNI round-trips instead of one.
        country = country.strip().upper() if country and country.strip() else None

        if self._overrides is not None:
            override_match = self._overrides.lookup(name, country)
            if override_match is not None:
                return override_match

        normalized = normalize_org_name(name)
        if not normalized:
            return None

        cache_key = self._make_key("org", normalized, country)
        cached = self._cache_get(cache_key)
        if cached is not None:
            if cached.get("__negative__"):
                return None
            return IdentifierMatch.model_validate(cached)

        result = self._try_resolve(name, normalized, country)
        self._store(cache_key, result)
        return result

    def resolve_person(
        self, given_names: str, family_name: str, affiliation: str | None = None
    ) -> IdentifierMatch | None:
        """Resolve a person to an ORCID iD by exact given/family name.

        Ambiguity policy: if the search returns more than one hit (even after
        narrowing with *affiliation*), the top candidate is still returned but
        with ``status="review"`` — callers should treat that as "found, but
        don't auto-attach without a human check" (a wrong ORCID on a person is
        worse than a missing one). Exactly one hit returns ``status="auto"``.
        """
        if not given_names.strip() or not family_name.strip():
            return None

        normalized = normalize_org_name(f"{given_names} {family_name}")
        if affiliation:
            normalized += f"|{normalize_org_name(affiliation)}"
        cache_key = self._make_key("person", normalized)
        cached = self._cache_get(cache_key)
        if cached is not None:
            if cached.get("__negative__"):
                return None
            return IdentifierMatch.model_validate(cached)

        result = self._try_orcid(given_names, family_name, affiliation)
        self._store(cache_key, result)
        return result

    def close(self) -> None:
        if self._cache is not None:
            self._cache.close()
        self._ror.close()
        self._isni.close()
        self._orcid.close()

    def __enter__(self) -> IdentifierResolver:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _cache_get(self, cache_key: str) -> dict[str, Any] | None:
        if self._cache is None:
            return None
        try:
            return cast("dict[str, Any] | None", self._cache.get(cache_key))
        except Exception as exc:
            logger.warning("Identifier cache read failed: %s", exc)
            return None

    def _store(self, cache_key: str, result: IdentifierMatch | None) -> None:
        # A failure under a run deadline may be the deadline's doing: do not record
        # it as "no such organization" for later runs.
        if self._cache is None or (result is None and current_budget() is not None):
            return
        value = {"__negative__": True} if result is None else result.model_dump()
        try:
            self._cache.set(cache_key, value, expire=self._cache_ttl)
        except Exception as exc:
            logger.warning("Identifier cache write failed: %s", exc)

    def _make_key(self, kind: str, normalized_name: str, country: str | None = None) -> str:
        # Country folded in so the same org name in two countries never
        # collides on one cached result. Changing this key format is a
        # breaking cache change (as it was for temperature/seed in
        # llm/cache.py) — existing ~/.cache/gema/identifiers entries go
        # cold on deploy, which is expected, not a bug.
        return hashlib.sha256(f"{kind}:{normalized_name}:{country or ''}".encode()).hexdigest()

    def _try_resolve(
        self, original_name: str, normalized_name: str, country: str | None = None
    ) -> IdentifierMatch | None:
        ror_match = self._try_ror_affiliation(original_name, country)
        if ror_match is None or ror_match.status == "review":
            # A "review" affiliation match includes the country-mismatch
            # demotion (see _try_ror_affiliation's docstring) -- it never
            # overrides ROR's own chosen pick, only distrusts it, so
            # _try_ror_query (which DOES apply country as a fuzzy-match
            # deprioritizer) gets a real chance to find the correct org
            # instead of the demoted wrong-country one silently winning by
            # default. Only take the query result if it's strictly better
            # (auto beats review) or there was nothing at all before.
            query_match = self._try_ror_query(original_name, normalized_name, country)
            if query_match is not None and (
                ror_match is None or query_match.status == "auto"
            ):
                ror_match = query_match

        if ror_match is not None and ror_match.isni_id and ror_match.status == "auto":
            # ROR's own linked ISNI is verified registry data -- trust it
            # outright and skip the independent ISNI SRU check entirely.
            # The check below can only ever DEMOTE a match's confidence/
            # status (see _merge_org_matches), never confirm it, so skipping
            # it here removes noise, not a real signal -- but ONLY when
            # ror_match itself is already unambiguous ("auto"). If ror_match
            # is itself ambiguous ("review", e.g. two close-scoring ?query=
            # candidates), it stays ambiguous either way, so there's no
            # reason to skip the one extra corroborating data point.
            return ror_match

        isni_match = self._try_isni(original_name, normalized_name)

        if ror_match is None:
            return isni_match
        if isni_match is None:
            return ror_match
        return self._merge_org_matches(ror_match, isni_match)

    def _merge_org_matches(
        self, ror_match: IdentifierMatch, isni_match: IdentifierMatch
    ) -> IdentifierMatch:
        """Combine a ROR match with an independently-found ISNI SRU match.

        Normally reached only when *ror_match* has no ISNI of its own or is
        itself ambiguous (see ``_try_resolve``'s skip condition) — but
        ``ror_match.isni_id or isni_match.isni_id`` below is a defensive
        preference, not a caller-enforced invariant: a verified ROR-linked
        ISNI must never be silently discarded in favor of a lower-confidence
        independently-fuzzy-matched one, regardless of how this function is
        reached. The independent ISNI check can only ever demote the
        combined confidence/status below the ROR match's own, never raise it
        above — it's a corroborating signal at best, not a second vote of
        confidence.
        """
        return IdentifierMatch(
            ror_id=ror_match.ror_id,
            isni_id=ror_match.isni_id or isni_match.isni_id,
            org_name=ror_match.org_name,
            confidence=min(ror_match.confidence, isni_match.confidence),
            matched_via=f"{ror_match.matched_via}+{isni_match.matched_via}",
            parent_ror_id=ror_match.parent_ror_id,
            parent_name=ror_match.parent_name,
            status="review" if "review" in (ror_match.status, isni_match.status) else "auto",
        )

    def _try_ror_affiliation(
        self, name: str, country: str | None = None
    ) -> IdentifierMatch | None:
        """ROR's own ``?affiliation=`` disambiguation service -- its
        ``chosen: True`` pick is trusted over its own ``score`` field per
        ROR's own guidance (see ``ror_client.RORClient.search_affiliation``),
        so this never re-ranks or overrides that choice. But a real, verified
        bug (docs/codata_mcp_croissant_cdifspecs.md Appendix B O-5): ROR's
        own affiliation service can
        confidently pick a wrong-country organization when names share a
        distinctive word (e.g. "Oficina de Estudios y Políticas Agrarias",
        Chile's real agricultural-policy office, matched to "Instituto de
        Políticas y Bienes Públicos", an unrelated research facility in
        Madrid -- verified against ROR's real API, not assumed). *country*
        (the same hint threaded to the ``?query=`` fallback) is used here
        only as a post-hoc sanity check: a known country mismatch demotes
        the match to ``status="review"`` (never auto-attached downstream,
        see ``identifier_enricher._is_auto``) rather than silently embedding
        a wrong PID. A candidate with no known country (locations missing/
        empty) is never penalized -- unknown is not a mismatch, same
        philosophy ``fuzzy_matcher.match_organization``'s country_hint
        already uses.
        """
        try:
            org = self._ror.search_affiliation(name)
        except Exception as exc:
            logger.warning("ROR affiliation search failed for %r: %s", name, exc)
            return None
        if org is None:
            return None

        # extract_country() and the caller's *country* are both already
        # normalized uppercase -- direct comparison, no re-normalizing here.
        org_country = extract_country(org)
        if country and org_country and org_country != country:
            logger.info(
                "ROR affiliation match for %r has country %s, hint was %s — "
                "demoting to review rather than auto-attaching",
                name, org_country, country,
            )
            return self._build_match_from_ror(org, "ror_affiliation", confidence=0.5, status="review")

        return self._build_match_from_ror(org, "ror_affiliation")

    def _try_ror_query(
        self, name: str, normalized_name: str, country: str | None = None
    ) -> IdentifierMatch | None:
        try:
            candidates_raw = self._ror.search_query(name, limit=5)
        except Exception as exc:
            logger.warning("ROR query search failed for %r: %s", name, exc)
            return None
        if not candidates_raw:
            return None
        candidates = [
            # Raw record spread FIRST -- the computed name/country_code must
            # always win if a ROR record ever carries its own top-level
            # "name"/"country_code" keys (dormant today, since v2 records
            # nest these under "names"/"locations", but not guaranteed).
            {**o, "name": get_display_name(o), "country_code": extract_country(o)}
            for o in candidates_raw
        ]
        best, score, status = match_organization(
            name, candidates, name_key="name", threshold=self._threshold, country_hint=country
        )
        if best is None:
            return None
        return self._build_match_from_ror(best, "ror_query_fuzzy", score / 100.0, status)

    def _try_isni(self, name: str, normalized_name: str) -> IdentifierMatch | None:
        try:
            results = self._isni.search_organizations(name, max_records=5)
        except Exception as exc:
            logger.warning("ISNI search failed for %r: %s", name, exc)
            return None
        if not results:
            return None
        candidates = [{"name": r.get("name") or "", **r} for r in results]
        best, score, status = match_organization(
            name, candidates, name_key="name", threshold=self._threshold
        )
        if best is None:
            return None
        return IdentifierMatch(
            isni_id=best.get("isni"),
            org_name=best.get("name") or name,
            confidence=score / 100.0,
            matched_via="isni_sru",
            status=status,
        )

    def _try_orcid(
        self, given_names: str, family_name: str, affiliation: str | None
    ) -> IdentifierMatch | None:
        try:
            result = self._orcid.search_person(given_names, family_name, affiliation)
        except Exception as exc:
            logger.warning(
                "ORCID search failed for %r %r: %s", given_names, family_name, exc
            )
            return None
        orcids = result.get("orcids") or []
        if not orcids:
            return None
        status = "auto" if result.get("num_found") == 1 else "review"
        return IdentifierMatch(
            orcid_id=orcids[0],
            org_name=f"{given_names} {family_name}",
            confidence=1.0 if status == "auto" else 0.5,
            matched_via="orcid_search",
            status=status,
        )

    def _build_match_from_ror(
        self,
        org: dict[str, Any],
        matched_via: str,
        confidence: float = 1.0,
        status: str = "auto",
    ) -> IdentifierMatch:
        isni = extract_isni(org)
        parent_ror, parent_name = extract_parent(org)
        return IdentifierMatch(
            ror_id=org.get("id"),
            isni_id=isni,
            org_name=get_display_name(org),
            confidence=confidence,
            matched_via=matched_via,
            parent_ror_id=parent_ror,
            parent_name=parent_name,
            status=status,
        )
