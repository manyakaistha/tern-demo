.PHONY: verify sync codegen test lint chaos serve demo

# One-command demo: servers + amberd + Mission Control + scripted Alpha run (flags via ARGS, e.g. ARGS="--fresh --manual-rev-b").
demo:
	uv run --all-packages python scripts/demo.py $(ARGS)

# Full gate: fresh venvs, blueprint verifier, codegen drift, lint, all non-live tests.
verify:
	./scripts/verify.sh

sync:
	uv sync --all-packages

codegen:
	uv run --all-packages python scripts/codegen.py

lint:
	uv run --all-packages python scripts/lint_invariants.py

test:
	uv run --all-packages python -m pytest -m "not live"

chaos:
	uv run --all-packages python -m pytest -m chaos -v

serve:
	uv run --all-packages amberd serve --db var/harness.db --port 8700
