# E8: Operator Workspace — Mission Control enterprise UX

Wave: **C (UI components can start in parallel against typed API contracts; wire live endpoints as E1/E2/E5 land)**
Dependencies: **E1** (auth/projects), **E2** (connection health & quarantine), **E5** (reconciliation & notifications)
Features covered: **1, 2, 3, 4, 5, 47, 48, 49, 50, 51, 52, 53, 54, 55**

## Owned files

- `apps/mission_control/` (React 19 + TypeScript + Vite)
- `apps/amberd/src/amberd/rest.py` (enterprise workspace REST/SSE endpoints)
- `evals/test_e8_workspace_api.py` (new)

## Problem statement

Current Mission Control primarily supervises pre-seeded jobs. Enterprise operators need guided onboarding, plain-language job creation, plan review before execution, exception-first supervision, connection health and quarantine/reconciliation inboxes, searchable cited evidence, escalation ownership, exportable audit reports, and clear loading/empty/error/offline/recovery states.

## Implementation plan

1. **Guided onboarding & MCP tool connection setup (Features 1, 47):**
   - Add an onboarding flow to select/create a project, connect official Remote MCP servers (Gmail MCP `https://gmailmcp.googleapis.com/mcp/v1`, Slack MCP, Atlassian Jira MCP `https://mcp.atlassian.com/v2/mcp`, Linear MCP, M365 MCP, or custom enterprise MCP URLs) by selecting a preset or pasting the endpoint + credentials, inspect discovered toolsets/scopes and connection health, or launch a one-click working sample project.
2. **Plain-language job creation & plan review (Features 2, 3, 48):**
   - Build a job composer accepting plain-language goal, attached context files, deadlines, budgets, and designated approver.
   - Add a Plan Review screen showing proposed steps, missing information, and approval gates before execution starts, plus a Project Overview with a prioritized Next-Action queue.
3. **Exception supervision & exact-effect approval inbox (Features 4, 49, 53):**
   - Upgrade the HITL inbox to show exact rendered outbound packets (recipients, subject, body, attachments, PO amounts/terms) alongside linked source evidence.
   - Add assignment, escalation ownership, and notification badges for decisions, missing info, conflicting evidence, and failed integrations.
4. **Connection health, reconciliation, and quarantine inboxes (Feature 51):**
   - Dedicated operational views for: (a) mailbox/adapter health & token status, (b) `UNKNOWN_OUTCOME` send reconciliation with provider evidence, and (c) quarantined/failed inbound messages with manual assign-to-job or dismiss controls.
5. **Readable timeline, searchable evidence, and completion/audit reports (Features 5, 50, 52, 54):**
   - Human-readable job timeline explaining actions, revisions, delays, and decisions.
   - Searchable evidence drawer linking directly to original emails (`EMAIL_SPAN`) and PDF/XLSX bounding boxes.
   - Completion summary distinguishing `drafted`, `issued`, `accepted`, `delivered`, and `handed_off` with one-click JSON/Markdown audit export.
6. **Resilient UI states (Feature 55):**
   - Explicit loading skeletons, empty states, inline error banners, SSE disconnect/offline indicator, and automatic reconnect recovery across every panel.

## Acceptance criteria

- `npm run typecheck` and `npm run build` succeed cleanly in `apps/mission_control`.
- Local end-to-end check against a running `amberd` verifies onboarding, job creation, plan review, exact-effect approval, quarantine/reconciliation views, timeline, evidence search, audit export, and offline/recovery indicator.
- Existing Round 1 demo flow continues to render cleanly at 1440×900 and 960×720.

## Verification command

```bash
cd apps/mission_control && npm run typecheck && npm run build
uv run --all-packages python -m pytest evals/test_e8_workspace_api.py -m "not live" -p no:cacheprovider
uv run --all-packages python scripts/lint_invariants.py
```
