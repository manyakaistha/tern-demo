# Hosting the demo

The hosted demo is one Docker container with one public port. `scripts/demo.py --public` serves the Mission Control
bundle (built once by the Dockerfile, no Node at runtime) on `0.0.0.0:$PORT` (default 7860) and proxies `/api` and
`/demo` to amberd and the demo-control service on `127.0.0.1`. Three processes run: `demo.py`, amberd (its own process
so **Simulate crash** can `kill -9` it), and `scripts/mcp_host.py`, which runs the 9 MCP servers as threads of one
interpreter.

`--public` turns on:

- **The Amber script (Demo mode).** Nothing is seeded at boot. The visitor plays Amber and sends Amber's predecided
  inputs (`AMBER_SCRIPT` in `scripts/demo.py`) one at a time. Each is a real inbound MCP call on amberd. Approvals stay
  with the visitor, except that step 2 approves the RFQs if the visitor hasn't, and specialist escalations are
  acknowledged as `script:alpha-reviewer`.
- **The scripted chat provider** (`AMBER_ASSISTANT_PROVIDER=demo`): deterministic replies from the live job state. No
  key, 0 paid calls.
- **Self-healing.** amberd restarts 45 s after a crash. **Reset demo** boots an empty world on the same ports and token.

## Memory and CPU (measured)

What keeps it small: one interpreter for the 9 MCP servers, no Node process, production dependencies only
(`uv sync --no-dev`), `MALLOC_ARENA_MAX=2`, one call at a time per MCP server (`config/servers.yaml`), and
`fixtures/parse_cache`, mcp-doc-parser's own content-addressed parse cache captured from one real run and copied into
every fresh world, so the scanned quote is not OCR'd on every boot. A changed fixture or parser version misses the
cache and parses for real. Refresh it with `scripts/capture_parse_cache.py`.

Measured 2026-12-08 on Docker Desktop (Apple silicon, **linux/arm64** image), one run each, with `measure.sh` (not in the
repo): `docker run`, poll an authenticated `/api/jobs` through the UI port until it answers (cold start), then
`python scripts/smoke_hosted_demo.py --base http://127.0.0.1:17862 --token <T> --reset [--timeout 900]`, while
sampling `docker stats --no-stream` back to back and reading `/sys/fs/cgroup/memory.peak` and `memory.events`.

| | Before (Node + 9 interpreters) | After, no limits | After, `--memory=500m --memory-swap=500m --cpus=0.1` |
|---|---|---|---|
| Smoke (`smoke_hosted_demo.py --reset`) | 35 PASS / 0 FAIL | 35 PASS / 0 FAIL | **35 PASS / 0 FAIL** (`--timeout 900`), `oom_kill 0` |
| Idle RSS, sum of `ps -eo rss` | ~1,134 MiB (12 processes) | ~365 MiB (3 processes) | |
| Peak `docker stats` | 1,217.5 MiB (53 samples) | 406.9 MiB (43 samples) | 419.5 MiB (254 samples) |
| cgroup `memory.peak` (includes page cache) | | 475 MiB | 466 MiB (488,927,232 B) of the 500 MiB limit |
| Cold start to ready | 15 s | 4 s | 142 s |
| Image size (`docker image inspect .Size`) | 1.87 GB | 1.22 GB | |

At 0.1 CPU the Amber steps are slow but finish: goal ~12 s, supplier replies ~98 s, Rev B ~19 s, chase ~8 s. The UI
binds the public port first, so the page loads while the world is still booting.

**Margin:** at 0.1 CPU the peak is about 34 MiB under the 500 MiB cap. That is enough for the scripted path, but it is
not a large margin. The largest single process at peak is amberd (~245 MiB RSS while it levels the five quotes).

**Not measured:** linux/amd64 (Render runs amd64; these numbers are arm64) and Render itself.

## Where to host it

| Host | Free tier | Fits? |
|---|---|---|
| **GitHub Codespaces** (`.devcontainer/`) | Pro: 180 core-hours/month, free: 120 | Yes. Runs only while the codespace runs (idle timeout max 4 h) |
| **Render** (free web service, `render.yaml`) | 512 MB RAM, 0.1 CPU, sleeps after 15 min | Fits in memory (see above). Slow: ~2.5 min cold start after a sleep, ~1.5 min for the supplier-replies step |
| Google Cloud Run | free request quota, needs billing | Works. Every scale-to-zero cold start is a fresh demo |
| Vercel / Netlify / GitHub Pages | static only | No: the backend is Python processes |

## GitHub Codespaces

Click the badge in the README, or:

```bash
gh codespace create -R manyakaistha/tern-demo -b main -m basicLinux32gb --idle-timeout 240m
gh codespace ports visibility 7860:public -c <codespace-name>   # after the demo is up (first build a few minutes)
```

The demo starts by itself (`postStartCommand`, detached with `setsid -f`); logs in `/tmp/tern-demo.log`. Share
`https://<codespace-name>-7860.app.github.dev`.

## Render

Click *Deploy to Render* in the README (Blueprint `render.yaml`: Docker runtime, free plan, health check `/`). The
service sleeps after 15 minutes idle and boots a fresh world on the next visit.

## Any other Docker host

```bash
docker build -t tern-demo .
docker run --rm -p 7860:7860 tern-demo             # http://localhost:7860; the host's $PORT wins if it sets one
```

Optional env: `AMBER_TOKEN` (fixed bearer token; default random per boot), `PORT`, `MC_ALLOWED_HOSTS` (default `all`),
`TERN_PARSE_CACHE=0` (parse everything for real).

## Verify a deployment

```bash
python scripts/smoke_hosted_demo.py --base https://<host> --token <AMBER_TOKEN> --reset --timeout 900
```

It needs a fresh world (after boot or Reset demo) and the token, so set `AMBER_TOKEN` on the host to run it remotely.

## Known limits

- One shared sandbox. Visitors see each other's steps and anyone can reset it.
- The bearer token is compiled into the public JS bundle, so it isn't a secret here. It only guards fictional data,
  and amberd binds to `127.0.0.1`.
- Voice input is off. The chat answers a fixed set of intents; anything else gets the brief.
