.PHONY: install install-visor install-service service test test-service test-visor test-visor-live test-regression lint typecheck run build-visor clean record-golden live-eval validate-gt visor live-identifier-check ab-eval

install:
	uv sync --extra dev

install-service:
	uv sync --extra dev --extra service

service:
	uv run --extra service python -m service

test-service:
	uv run --extra dev --extra service pytest service/tests -m "not live" -v

install-visor:
	uv sync --extra dev --extra visor --group visor-build

test:
	uv run pytest -m "not live" --cov=metadata_enricher --cov-report=term-missing

test-visor:
	uv run pytest visor/tests -p nicegui.testing.user_plugin -o asyncio_mode=auto -m "not live" -v

# Real LLM call, real wall-clock time (a full 5-agent pipeline run) — never
# run automatically, only via this explicit target. See
# visor/tests/test_app_e2e.py's docstring for why this is a hard -m split,
# not just a skip-if-no-key check.
test-visor-live:
	uv run pytest visor/tests -p nicegui.testing.user_plugin -o asyncio_mode=auto -m "live" -v

test-regression:
	uv run pytest tests/test_regression.py -m regression -v

lint:
	uv run ruff check src/ tests/ scripts/ service/

typecheck:
	uv run --extra dev --extra service --extra infra mypy src/ scripts/ service/

run:
	uv run gema

build-visor:
	uv run pyinstaller visor/visor.spec --noconfirm

visor:
	uv run python -m visor.app

record-golden:
	uv run python scripts/record_golden.py

live-eval:
	uv run python scripts/run_live_eval.py

validate-gt:
	uv run python scripts/validate_ground_truth.py tests/fixtures/do_catalog/ground_truth

# Real ROR/ISNI/ORCID network calls (ORCID part needs free
# ORCID_CLIENT_ID/SECRET in .env, else those tests skip). Manual-only, same
# rationale as live-eval — see CLAUDE.md's live-test rule. Run periodically
# and before a dev->main PR touching identifier resolution.
live-identifier-check:
	uv run pytest tests/test_identifier_resolver_live.py -m live -v

# A/B diagnostic (spec §9, manual, not CI-gating): CDIF-generated-then-
# DataCite-exported vs. the frozen pre-pivot DataCite-direct-generation
# baseline. Cache-replay only, no API key needed. See the script's own
# docstring for what it does and does not re-run.
ab-eval:
	uv run python scripts/ab_eval_cdif_vs_datacite.py

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache dist build *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} +
