# Launch

A verifier gets a usable workspace and, when a recipe needs one, a private amberd instance.

## Sub-features

- `launch-sync` builds the local venv with every workspace member.
- `launch-amberd` starts an isolated inbound MCP server.
- `launch-ready` confirms the server answers.

## How to get to it (user POV)

- `uv sync --all-packages` (POSIX also `make sync`).
- `uv run --all-packages amberd serve --db <scratch>/harness.db --mail-db <scratch>/mail.db --port <free port>`.
- `make serve` exists but uses shared `var/harness.db` and port 8700; avoid it for proofs.

## Driving it with uv and pytest

Preconditions: Tesseract on PATH; scratch dir `var/verify-<RUN>/` exists.

- **Sync.** Run `uv sync --all-packages`. Exit 0; `uv run --all-packages amberd --help` lists `serve`.
- **Serve.** Start amberd with `Start-Process` and record the PID. It binds `127.0.0.1:<port>`.
- **Ready.** Call `list_capabilities` on `http://127.0.0.1:<port>/mcp` with an MCP client; a response means usable.

## Gotchas

- Evals do not need a running amberd; they start their own on ephemeral ports. Do not leave a hand-started one running next to a gate.
- `uv.lock` drift: `--frozen` fails if the lock is stale; fix the lock, do not drop the flag.
- The Windows venv `python.exe` is a launcher; the real server is its child (see Cleanup).
