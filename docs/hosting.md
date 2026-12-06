# Hosting the demo for others (free)

The hosted demo is one Docker container with one public port. `scripts/demo.py --public` starts the 9 MCP servers,
amberd and the demo-control service on `127.0.0.1`, builds Mission Control with this boot's bearer token and serves it
with `vite preview` on `0.0.0.0:$PORT`. Vite proxies `/api` and `/demo`, so only the UI port is exposed.

`--public` turns on:

- **The Amber script (Demo mode).** Nothing is seeded at boot. The visitor plays Amber and sends Amber's predecided
  inputs (`AMBER_SCRIPT` in `scripts/demo.py`) to Tern one at a time. Each one is a real inbound MCP call
  (`create_procurement_job`, `submit_external_event`, `get_job_state`). Approvals stay with the visitor, except that
  step 2 approves the RFQs if the visitor hasn't, and specialist escalations are acknowledged as `script:alpha-reviewer`.
- **The scripted chat provider** (`AMBER_ASSISTANT_PROVIDER=demo`, `apps/amberd/src/amberd/assistant_demo.py`). It
  builds deterministic replies from the same scoped snapshot an LLM would get. No key, 0 paid calls. Replies still pass
  the schema check, the action allow-list and the receipt-backed claim guard.
- **Self-healing.** amberd restarts 45 s after a **Simulate crash** (`--auto-resume`). **Reset demo** (`POST /demo/reset`)
  tears down every server and boots an empty world on the same ports and token.

## Where to host it

Measured on this image: about 1.0 GiB RSS idle, 1.27 GiB peak during a full run (`docker stats` after
`scripts/smoke_hosted_demo.py`, linux/amd64 under emulation on an M-series Mac, 1 sample each). Cold start to ready
takes about 20 to 26 s.

| Host | Free tier | Fits? |
|---|---|---|
| **GitHub Codespaces** (`.devcontainer/`) | Pro: 180 core-hours/month (90 h on a 2-core machine), free: 120 | **Yes. Free route.** Runs only while the codespace is running; it stops after the idle timeout (max 4 h) |
| Hugging Face Spaces (Docker) | 16 GB RAM, but Docker Spaces need HF PRO ($9/month) | Yes, if you pay. The `/api/repos/create` call returned `402 Payment Required` on 2026-12-06 |
| Render (free web service) | 512 MB RAM, sleeps after 15 min | No: about 1 GiB needed |
| Koyeb (free) | 512 MB RAM | No |
| Google Cloud Run | 2 GiB instance fits, free request quota | Works, but needs a billing account. `--max-instances 1 --min-instances 0`; state is lost when it scales to zero, so every cold start is a fresh demo |
| Fly.io / Railway | trial credit only | Not free |
| Vercel / Netlify / GitHub Pages | static only | No: the backend is Python processes |

## GitHub Codespaces (free)

```bash
gh auth refresh -h github.com -s codespace                     # once
gh codespace create -R <owner>/<repo> -b main -m basicLinux32gb --idle-timeout 240m
gh codespace ports visibility 7860:public -c <codespace-name>  # after the demo is up (~3-5 min first build)
```

The demo starts by itself (`.devcontainer/devcontainer.json`, `postStartCommand`). Share
`https://<codespace-name>-7860.app.github.dev`. When the codespace stops, start it again from github.com/codespaces;
the demo restarts fresh and the port must be made public again.

## Hugging Face Spaces (needs HF PRO)

```bash
hf auth login                                                  # once, with a write token
scripts/publish_hf_space.sh <hf-user>/tern-demo                # stage and inspect, uploads nothing
scripts/publish_hf_space.sh <hf-user>/tern-demo --publish      # create the Space (public) and upload
```

The script uploads the committed `HEAD` only, without `docs/deck`, `docs/design` and `video` (HF rejects files over 10 MB without
LFS), and swaps in `deploy/huggingface/README.md`. That file's front matter (`sdk: docker`, `app_port: 7860`) tells HF
to build the `Dockerfile`. The first build takes a few minutes. The app is then at
`https://<hf-user>-tern-demo.hf.space`.

**A public Space shows its files to anyone.** The GitHub repo is private, so publishing a public Space publishes the
source. `--private` keeps the Space private, but then only you and invited members can open it.

## Any other Docker host

```bash
docker build -t tern-demo .
docker run --rm -p 7860:7860 tern-demo               # http://localhost:7860; the host's $PORT wins if it sets one
```

Optional env: `AMBER_TOKEN` (fixed bearer token; default is random per boot), `PORT`,
`MC_ALLOWED_HOSTS` (default `all`; or comma-separated host names).

## Verify a deployment

```bash
# full visitor path over the public URL: Amber steps, chat, typed confirm -> 1 DRAFT PO, crash + auto-resume, reset
uv run --all-packages python scripts/smoke_hosted_demo.py --base https://<host> --token <AMBER_TOKEN> --reset
# the Demo-mode panel in a real browser (desktop + 390px phone), screenshots in var/demo-mode
uv run --with playwright python scripts/capture_demo_mode.py --base https://<host>
```

Both need a fresh world (after boot or Reset demo). The smoke check needs the token, so set `AMBER_TOKEN` as a Space
secret if you want to run it against the Space.

## Known limits

- One shared sandbox. Visitors see each other's steps and anyone can reset it.
- The bearer token is compiled into the public JS bundle, so it isn't a secret on a hosted demo. It only guards
  synthetic data, and amberd still binds to `127.0.0.1`.
- Voice input is off (no transcription key). Spoken replies fall back to the browser's speech synthesis.
- The chat answers a fixed set of intents (brief, decisions, why this supplier, flags, what Tern did, what changed,
  stage the award). Anything else gets the brief.
