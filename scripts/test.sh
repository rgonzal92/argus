#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export ARGUS_REQUIRE_BROWSER=1
uv run --no-build pytest -q
uv run --no-build pytest -q -n0 tests/test_latency_budgets.py
