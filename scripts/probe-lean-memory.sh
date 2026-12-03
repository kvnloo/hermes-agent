#!/usr/bin/env bash
set -euo pipefail
: "${HERMES_PYTHON:?Set HERMES_PYTHON to the interpreter from pm.build_env --group dev --group test}"
repo=$(git rev-parse --show-toplevel)
cd "$repo"
export HERMES_HOME=$(mktemp -d)
unset PYTHONPATH VIRTUAL_ENV
export PYTHONDONTWRITEBYTECODE=1
exec bash scripts/run_tests.sh tests/tools/test_lean_memory_substrate.py "$@"
