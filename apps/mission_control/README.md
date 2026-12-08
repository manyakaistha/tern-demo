# Tern (web app)

Tern is the web app for amberd (Vite + React + TypeScript, `@xyflow/react`, `pdfjs-dist`, Recharts). It was called
Mission Control; the folder is still `apps/mission_control` and the package name is still `amber-mission-control`.
The product name lives in one place, `src/brand.ts`.

Pages (top navigation):

| Page | What it does |
|---|---|
| Ask Tern | Chat and voice. Ask for a brief or about a job, stage and run actions, and approve or reject. Voice input is transcribed on the server. Replies can be spoken (talkback). Escape or typing cuts speech at once. |
| Inbox | Decisions waiting for a person, with the exact packet to approve. |
| Jobs | All jobs, filtered by All, Needs attention, Completed. A job opens on Overview, Workflow (the DAG), Evidence (citation viewer and verified reports) and Decisions (approval tickets). A `···` menu adds Execution plan, Activity timeline, Action history (the side-effect ledger), Costs & usage (economics), Search evidence and Completion & export. |
| Activity | What the agent is doing now and everything it has done. Each live job has a Stop button. |
| Settings | Connections, Voice (talkback engine and mute) and Workspace setup. |

The citation viewer opens the cited PDF page with the bbox highlighted. When a demo-control service is up, a Demo
controls panel appears.

## Run it locally

```bash
# 1. a live amberd with real data (Job #1 procurement + Job #2 chase late submittals); prints its URL
uv run --all-packages python scripts/seed_alpha.py --dir var/mission_control_seed
#    ... prints VITE_AMBERD_URL=http://127.0.0.1:<port>

# 2. the UI (second terminal)
cd apps/mission_control
cp .env.example .env.local          # set VITE_AMBERD_URL to the printed URL (Windows: copy)
npm ci
npm run dev                         # http://localhost:5173
```

To run a bare amberd instead of the seed script: `uv run --all-packages amberd serve --db var/harness.db --config config --port 8700`.

## Configuration (Vite env, put in `.env.local`, never commit it)

| Variable | Default | Meaning |
|---|---|---|
| `VITE_AMBERD_URL` | `http://127.0.0.1:8700` | amberd base URL; the dev/preview server proxies `/api` here |
| `VITE_AMBER_TOKEN` | empty | bearer token the app sends on every request; must equal amberd's `AMBER_TOKEN` when that is set |
| `VITE_DEMO_URL` | `http://127.0.0.1:8710` | demo-control service; `/demo/*` is proxied here |

The browser only ever calls same-origin `/api/...` and `/demo/...`, so there is no CORS surface. Note that
`VITE_AMBER_TOKEN` is compiled into the bundle: use it only for a local/operator build.

## Authentication and SSE

amberd serves `/api` from the same uvicorn app as the Streamable HTTP MCP endpoint, behind the same `BearerAuth`
when `AMBER_TOKEN` is set. `EventSource` cannot send headers, so the UI reads the SSE stream with `fetch` and
`Authorization: Bearer ...` (see `openStream` in `src/api.ts`); a `?token=` query parameter is deliberately **not**
supported, so tokens never end up in URLs or access logs.

## amberd API (all under `/api`, JSON)

| Route | Notes |
|---|---|
| `GET /health` | liveness |
| `GET /jobs`, `GET /jobs/{id}` | job rows, node counts, open HITL count; detail adds `get_job_state` |
| `GET /jobs/{id}/dag` | nodes (status, params, output_ref) + edges + open waits |
| `GET /jobs/{id}/nodes/{node}` | node envelope (blob, hash-verified), spans, reads, events, citations |
| `GET /jobs/{id}/events?after_seq=&limit=` | event log, paged by `seq` (`next_seq`) |
| `GET /jobs/{id}/stream` | SSE: `hello`, `event_log` (id = seq), `node_status`, `job`; resume with `Last-Event-ID` or `?after_seq=` |
| `GET /jobs/{id}/hitl` | open + resolved tickets incl. `SUPERSEDED`, `decision_nonce` |
| `GET /jobs/{id}/ledger` | `idempotency_ledger` rows |
| `GET /jobs/{id}/artifacts`, `GET /jobs/{id}/citations` | citations carry `artifact_id`, `page`, `bbox`, `coordinate_space` |
| `GET /jobs/{id}/reports/{bid_tab\|compliance_matrix\|risk_register\|award_packet}` | `get_verified_report` envelope |
| `GET /jobs/{id}/telemetry`, `GET /economics[?job_id=]` | spans + economics (p50/p95 by node type, tokens by model, $/run), computed in Python |
| `GET /economics/report` | latest `var/economics/*/report.json` or `{"present": false}` |
| `GET /artifacts/{sha256:...}/blob` | the stored blob, re-hashed on read (500 on mismatch) |
| `POST /hitl/{id}/resolve`, `POST /jobs/{id}/steer`, `POST /jobs/{id}/external-events` | call the registered MCP tools `resolve_hitl_approval`, `steer_job`, `submit_external_event`; the body is the unchanged `AmberEnvelope` (HTTP 409 for `STALE_NONCE`) |

## Citation coordinates

`bbox = [x0, y0, x1, y1]` in PDF points with a **top-left** origin (pdfplumber frame, `envelope.schema.json`). pdf.js
user space is bottom-left, so the viewer lifts the box into user space (`y' = cropBox.top - y`) and lets the pdf.js
viewport apply scale/rotation (`bboxToViewport` in `src/panels/Citations.tsx`). As a check, it reads the text layer
under the highlight and reports whether it matches the quoted text (scanned/OCR pages have no text layer).

## Demo controls

The panel appears only when `GET /demo/status` answers with JSON. Buttons call `POST /demo/inject-rev-b`,
`/demo/crash`, `/demo/resume` (served by the demo runner, issue #16).

## Economics honesty

Figures come from `telemetry_spans`. They carry an `ESTIMATE` badge unless the latest `report.json` verdict is
`MEASURED` (T-17 rules). Percentiles use linear interpolation between closest ranks and are computed server-side.

## Build

`npm ci && npm run build` (runs `tsc --noEmit` then `vite build`; output in `dist/`, git-ignored).

## Operator workspace (issue #42)

This work added the `Execution plan`, `Activity timeline`, `Search evidence` and `Completion & export` job views. Decisions shows the exact
rendered effect (recipients, subject, body, amounts, terms). The older Workspace switch was folded into the pages above: next actions
are in Inbox, onboarding and connections are in Settings (`?view=connections` and `?view=setup` still open those Settings sections), and
the job composer with plan review is the new-job view. The routes behind it: `GET /api/workspace/{sources,next-actions,projects,capabilities,connections/health,reconciliation,quarantine,mcp/presets,mcp/connections}`,
`POST /api/workspace/mcp/connections`, `POST /api/jobs`, and `GET /api/jobs/{id}/{plan-review,approval-packets,timeline,evidence/search,completion,audit-export}`.
Not live yet and labelled in the UI: remote MCP connections (stub until #37), quarantine (fixtures until #36), accepted/delivered counts and
provider evidence on reconciliation (#39), assignment/escalation ownership (no persistence), connection health (needs a wired specialist registry).

## Activity page (what the agent is doing, and everything it has done)

`Activity` in the primary nav (`?view=activity`). A "Right now" card per live job (current step, elapsed timer, Stop), a collapsible
step tree per job (steps, with their tool calls, outside actions and approvals nested underneath), a Timeline (swimlane) view of the
same steps, and finished/stopped jobs below, collapsed. Data: `GET /api/activity` and the SSE `GET /api/activity/stream`
(`apps/amberd/src/amberd/activity.py`); every row is derived from persisted events, spans, the DAG, HITL tickets and the effect
ledger, and a step shows "running" only while its start is recorded and its end is not. Stop calls `POST /api/jobs/{id}/kill`
(`{"reason": string|null}`) after a confirm step; if the server has no such route yet the dialog says so and nothing changes.

Verify against a running demo (captures the stills in `docs/deck/assets/screens/activity/`, exits non-zero on any failed check):

```
uv run --all-packages python scripts/demo.py --fresh --dir var/demo --token T --ui dev --manual-rev-b    # terminal 1
AMBER_TOKEN=T uv run --all-packages --with "playwright==1.57.0" python scripts/capture_activity_ui.py \
  --out docs/deck/assets/screens/activity                                                                  # terminal 2, once "amberd up" prints
```
(By default the script really stops the demo job last; add `--no-stop` to skip that, and run it without the flag only on a throwaway demo. Playwright 1.57 matches the cached Chromium 1200.)
