# Starter Makefile. The lead owns and extends it in Wave 0.
# `make verify` is the quality gate the TaskCompleted hook runs.

PY_DIRS := engine backtest tests

.PHONY: verify lint typecheck test dash-check fmt demo-test

verify: lint typecheck test dash-check

lint:
	uv run ruff check $(PY_DIRS)
	uv run ruff format --check $(PY_DIRS)

typecheck:
	uv run mypy engine backtest

test:
	uv run pytest -q -m "not demo"

dash-check:
	@if [ -f dashboard/package.json ]; then \
		cd dashboard && npm run -s typecheck && npm test -s -- --run; \
	else echo "dash-check: no dashboard yet, skipping"; fi

fmt:
	uv run ruff format $(PY_DIRS)
	uv run ruff check --fix $(PY_DIRS)

# Hits the real cTrader DEMO API. Never part of `verify`.
demo-test:
	CTRADER_ENV=demo uv run pytest -q -m demo
