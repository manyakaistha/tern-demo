#!/usr/bin/env bash
# Single root verification command (make verify). Every run builds FRESH venvs in a temp dir,
# so a green run proves the repo works from the lockfile alone, not from a warm local env.
#   1. blueprint verifier, untouched, in its own venv (requirements-verify.txt)
#   2. codegen drift (regenerate + diff)
#   3. static invariant lint (no oracle in runtime code, no stdout prints, no bare tool decorators)
#   4. pytest: contract tests, engine tests, chaos (real SIGKILL), e2e MCP over HTTP; never `live`
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/amber-verify.XXXXXX")"
cleanup() {
  # This exact directory was created by mktemp above. Keep cleanup narrow and non-forced.
  if [[ -d "$TMP" && "$TMP" == "${TMPDIR:-/tmp}/amber-verify."* ]]; then
    rm -r -- "$TMP"
  fi
}
trap cleanup EXIT
PY="${AMBER_PYTHON:-3.13}"

echo "== [1/4] blueprint verifier (fresh venv, kaya-track01-blueprint/ untouched)"
uv venv -q -p "$PY" "$TMP/bp-venv"
uv pip install -q -p "$TMP/bp-venv/bin/python" -r kaya-track01-blueprint/requirements-verify.txt
(cd kaya-track01-blueprint && "$TMP/bp-venv/bin/python" -I tools/verify_blueprint.py)

echo "== [2/4] fresh workspace venv from uv.lock"
UV_PROJECT_ENVIRONMENT="$TMP/venv" uv sync -q --all-packages --frozen -p "$PY"
VPY="$TMP/venv/bin/python"
"$VPY" scripts/codegen.py --check

echo "== [3/4] static invariant lint"
"$VPY" scripts/lint_invariants.py

echo "== [4/4] pytest (not live)"
"$VPY" -m pytest -m "not live" -p no:cacheprovider "$@"
echo "== verify: ALL GREEN ($REPO)"
