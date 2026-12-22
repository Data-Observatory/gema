"""Orchestrator for wave-based parallel agent execution with topological sorting."""

from __future__ import annotations

import contextvars
import functools
import logging
import queue
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Literal

from metadata_enricher.agents.registry import AgentRegistry
from metadata_enricher.llm.budget import RunBudget, current_budget
from metadata_enricher.redaction import Safe, error_text
from metadata_enricher.types import AgentResult, ResourceDescription, TokenUsage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProgressEvent:
    """One step of a run, passed to the progress callback on the calling thread."""

    kind: Literal["wave_started", "agent_finished", "wave_finished"]
    wave: int  # 1-based
    total_waves: int
    agents: tuple[str, ...] = ()  # wave events
    agent_id: str | None = None  # agent_finished
    ok: bool = True  # agent_finished: False if any of its fields errored


ProgressCallback = Callable[[ProgressEvent], None]


class Orchestrator:
    """Executes agents in topologically sorted parallel waves.

    Uses Kahn's algorithm to compute execution waves from agent dependencies.
    Agents within the same wave run concurrently via ThreadPoolExecutor.
    Each wave completes before the next begins.
    """

    def __init__(
        self,
        registry: AgentRegistry,
        max_workers: int = 4,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self._registry = registry
        self._max_workers = max_workers
        self._on_progress = on_progress

    def _compute_waves(self) -> list[list[str]]:
        """Compute execution waves using Kahn's topological sort.

        Returns a list of waves, where each wave is a list of agent IDs
        that can run in parallel (no inter-dependencies within a wave).
        """
        graph = self._registry.get_dependency_graph()  # {agent_id: [dep_ids]}
        all_agents = [ac.id for ac in self._registry.get_agent_configs()]

        # Build reverse dependency map and in-degree count
        in_degree: dict[str, int] = {aid: 0 for aid in all_agents}
        dependents: dict[str, list[str]] = {aid: [] for aid in all_agents}

        for agent_id, deps in graph.items():
            in_degree[agent_id] = len(deps)
            for dep in deps:
                if dep in dependents:
                    dependents[dep].append(agent_id)

        # Kahn's algorithm — wave by wave
        waves: list[list[str]] = []
        remaining = set(all_agents)

        while remaining:
            # Find all nodes with in_degree 0 (no unmet dependencies)
            current_wave = [aid for aid in all_agents if aid in remaining and in_degree[aid] == 0]
            if not current_wave:
                # Cycle detected
                raise ValueError(f"Dependency cycle detected among agents: {sorted(remaining)}")
            waves.append(current_wave)
            for aid in current_wave:
                remaining.discard(aid)
                for dependent in dependents.get(aid, []):
                    in_degree[dependent] -= 1

        return waves

    def run(self, resource: ResourceDescription) -> list[AgentResult]:
        """Run all agents in topologically sorted parallel waves.

        Returns all AgentResults collected from every agent. Under a run deadline
        (``llm.budget``) it returns when the deadline passes, recording an error for
        each unfinished agent; their threads are reported by
        ``RunBudget.alive_workers()``.
        """
        waves = self._compute_waves()
        all_results: list[AgentResult] = []
        budget = current_budget()
        # Accumulated across every completed wave (not just the immediately
        # prior one) -- an agent can depend on agents spread across more
        # than one earlier wave. Only successful (non-error) fields ever
        # land here; see BaseAgent.run()'s upstream_fields docstring for why
        # an errored upstream field is omitted rather than passed as None.
        upstream_fields: dict[str, Any] = {}

        for wave_idx, wave in enumerate(waves):
            number, total = wave_idx + 1, len(waves)
            logger.info(
                "Executing wave %d/%d: %s", number, total, Safe(", ".join(wave))
            )
            self._emit(ProgressEvent("wave_started", number, total, agents=tuple(wave)))
            wave_results: list[AgentResult] = []

            def finished(
                aid: str,
                results: list[AgentResult],
                number: int = number,
                total: int = total,
                wave_results: list[AgentResult] = wave_results,
            ) -> None:
                wave_results.extend(results)
                ok = all(r.error is None for r in results)
                self._emit(ProgressEvent("agent_finished", number, total, agent_id=aid, ok=ok))

            if budget is not None and budget.deadline is not None:
                self._run_wave_with_deadline(wave, resource, upstream_fields, budget, finished)
            elif len(wave) == 1:
                # Single agent — no need for thread pool
                agent = self._registry.get_agent(wave[0])
                finished(wave[0], agent.run(resource, upstream_fields=upstream_fields))
            else:
                # Multiple agents — run in parallel
                with ThreadPoolExecutor(max_workers=min(self._max_workers, len(wave))) as executor:
                    future_to_agent = {
                        # contextvars.copy_context() (a fresh one per
                        # submission -- the same Context object can't be
                        # entered concurrently on more than one thread)
                        # carries caller-set context, such as visor's
                        # per-run log-capture id (see
                        # visor/log_stream.py's activate_run), into this
                        # agent's own worker thread. Plain thread-locals
                        # don't cross thread boundaries on their own.
                        executor.submit(
                            contextvars.copy_context().run,
                            self._registry.get_agent(aid).run,
                            resource,
                            upstream_fields=upstream_fields,
                        ): aid
                        for aid in wave
                    }
                    for future in as_completed(future_to_agent):
                        aid = future_to_agent[future]
                        try:
                            finished(aid, future.result())
                        except Exception as e:
                            logger.error("Agent '%s' failed: %s", Safe(aid), e)
                            finished(aid, self._failed_results(aid, error_text(e)))

            all_results.extend(wave_results)
            self._emit(ProgressEvent("wave_finished", number, total, agents=tuple(wave)))
            for result in wave_results:
                if result.error is None:
                    upstream_fields[result.field_name] = result.value

        return all_results

    def _run_wave_with_deadline(
        self,
        wave: list[str],
        resource: ResourceDescription,
        upstream_fields: dict[str, Any],
        budget: RunBudget,
        finished: Callable[[str, list[AgentResult]], None],
    ) -> None:
        """Run a wave on daemon threads, abandoning whatever outlives the deadline
        (a ThreadPoolExecutor would block until every call returned)."""
        done: queue.Queue[tuple[str, list[AgentResult]]] = queue.Queue()
        slots = threading.Semaphore(self._max_workers)
        pending = list(wave)

        def work(aid: str) -> None:
            with slots:
                if budget.expired:
                    return
                try:
                    agent = self._registry.get_agent(aid)
                    done.put((aid, agent.run(resource, upstream_fields=upstream_fields)))
                except Exception as e:
                    logger.error("Agent '%s' failed: %s", Safe(aid), e)
                    done.put((aid, self._failed_results(aid, error_text(e))))

        if not budget.expired:
            for aid in wave:
                budget.spawn(functools.partial(work, aid), f"gema-agent-{aid}")
        while pending:
            try:
                aid, results = done.get(timeout=budget.remaining())
            except queue.Empty:
                break
            pending.remove(aid)
            finished(aid, results)
        for aid in pending:
            logger.error("Agent '%s' did not finish before the run deadline", Safe(aid))
            finished(aid, self._failed_results(aid, "run deadline exceeded", prefix=""))

    def _failed_results(
        self, aid: str, error: str, prefix: str = "Agent execution failed: "
    ) -> list[AgentResult]:
        """One error AgentResult per field of a failed agent."""
        return [
            AgentResult(
                field_name=field, value=None, error=prefix + error, token_usage=TokenUsage()
            )
            for field in self._registry.get_agent(aid).fields
        ]

    def _emit(self, event: ProgressEvent) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress(event)
        except Exception as exc:  # a broken listener must not fail the run
            logger.warning("Progress callback failed: %s", exc)

    @property
    def registry(self) -> AgentRegistry:
        return self._registry
