# Global Agent Principles

1. **Prove it works.** Never report a task done without executing the real user path or artifact and observing the actual output. Unit tests passing or a subagent saying "done" is not proof.
2. **Separate before serializing shared state.** Parallel workers must write only to isolated worktrees or disjoint output paths. Never let concurrent workers edit shared progress files, checklists, or registries; let one serializer merge results at the end.
3. **Guard the context window.** Do not fork multi-thousand-item threads or paste massive registries into the main context. Keep raw logs and exploration inside subagents and carry forward a tight state capsule (`recall`) into fresh threads.
4. **Explain the number.** Never report a benchmark, speedup, latency, or ML metric (EER, F1, Dice, retrieval %) without naming the exact command/script, dataset, run count/range, and limiter. If you cannot verify that the work ran without errors, mark the result `INCONCLUSIVE`.
5. **Test behavior, not implementation.** Verify end-to-end behavior against real inputs and side effects. Do not rely on mock-heavy or narrow unit tests that stay green when the real pipeline breaks.
6. **Sequence verifiable units.** Verify each unit against a concrete predicate before launching the next phase. Do not fan out large batches on top of an unverified baseline.
7. **Encode lessons in structure.** When a mistake repeats or a helper script proves useful, graduate it out of scratch into a real tool, test, lint rule, or skill so future agents cannot repeat the failure.
8. **Attack the premise and build the lever.** Challenge weak baselines, ambiguous scopes, or flawed assumptions before burning long runs on them. Prefer building a reusable check or script over repeating manual work.

## Repo quick facts

- **Names.** Tern is the product: the durable MCP harness plus the web app in `apps/mission_control` (older docs call it Mission Control). Amber is Kaya's agent that calls Tern over MCP. Amber Computer is the repo name and the inbound MCP server name (`amber-computer`, served by `amberd` at `http://127.0.0.1:8700/mcp`). Independent implementation, not affiliated with Kaya. All data is synthetic.
- **Ports.** `amberd` 8700, demo control 8710, web app 5173, specialists 8711 to 8714, connectors 8721 to 8726.
- **Commands.** `uv sync --all-packages`, `make demo` (one-command demo; flags via `ARGS=`), `make verify` (full gate), `make test`, `make lint`, `make codegen`, `make chaos`, `make serve`. Run `uv run --all-packages python scripts/demo.py --help` for the demo flags.
- **Do not edit** `kaya-track01-blueprint/` (frozen reference). `PROGRESS.md` and `decisions.tsv` are historical logs. Details: `README.md`, `docs/architecture.md`, `servers/README.md`.
