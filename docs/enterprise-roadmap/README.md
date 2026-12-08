# Amber Computer enterprise roadmap (68 features)

Base revision: `196d7218e8d25e7df70e9cbf6f4e337e56cbe2bd` (`origin/main`).
Coordinator issue: `#32`.

Read [the delivery and integration status](INTEGRATION_STATUS.md) before interpreting this checklist. Delivered modules, verified user paths, and live-provider acceptance are separate states. Remaining server and UI wiring is tracked in [#54](https://github.com/manyakaistha/amber-computer/issues/54).

This roadmap turns Amber Computer from a verified sandbox workflow engine into enterprise construction operations software that runs inside a company's existing tools (Gmail, Slack, ERP, Procore/ACC, P6, Jira/Linear) and integrates cleanly with Kaya's agent ecosystem.

## Verified foundations (already on `main`)

- [x] Durable event-sourced execution (`packages/amber_harness/src/amber_harness/engine.py`, `events.py`, `store.py`)
- [x] Approval-bound dispatch gate and consumed receipts (`ledger.py`, `receipts.py`)
- [x] Corrected draft PO pricing and terms on observed procurement path (`servers/mcp_erp/`, `evals/test_r1_dates_award.py`)
- [x] Optional submittal reply-to-ERP update loop on sandbox events (`submittal_replies.py`, `evals/test_r1_reply_loop.py`)
- [x] Bounded opt-in catalog planner (`planner/catalog_planner.py`, `planner/plan_validator.py`)
- [x] Simulated-days deadline, reminder, escalation, revision, outage, and `SIGKILL` recovery (`evals/test_r1_days_scenario.py`)
- [x] Static bearer auth, inbound MCP server, and the Tern supervision UI (`apps/amberd/`, `apps/mission_control/`; Tern was called Mission Control)

## Parallel delivery waves

Independent projects run in parallel using isolated git worktrees and disjoint file ownership lanes. Only the coordinator edits shared contract files (`packages/amber_schemas/`), `PROGRESS.md`, and `decisions.tsv`.

| Wave | Project | Scope | Features | Depends on |
|---|---|---|---|---|
| **Wave A (Start now)** | [E0](E0-proof-and-telemetry.md) | Proof-export ownership/duplicate fixes, trace correlation, honest cost reporting | 63, 66, 67 | None |
| **Wave A (Start now)** | [E1](E1-enterprise-identity-auth.md) | Tenants, projects, RBAC, OIDC/SAML, credential vault, mandates, server auth, budgets | 6, 7, 8, 9, 10, 11, 12, 14, 15 | None |
| **Wave A (Start now)** | [E2](E2-gmail-ingest-quarantine.md) | Official Gmail Remote MCP integration (`gmailmcp.googleapis.com`), durable inbox sync, MIME ingestion, correlation, quarantine, comms history | 16, 18, 19, 25 | None |
| **Wave A (Start now)** | [E3](E3-mcp-interop-kaya.md) | Versioned MCP interop, reusable Remote Streamable-HTTP MCP Client (auth + elicitation bridge), specialist registry/health, Kaya readiness pack | 56, 57, 58, 62 | None |
| **Wave A (Start now)** | [E4](E4-ops-backup-restore.md) | Backup/restore preserving pending effects, retention/deletion, migrations, rollback | 13, 65, 68 | None |
| **Wave B (After E1+E2+E3)** | [E5](E5-outbound-reconcile-notify.md) | Approved outbound via official Gmail MCP, uncertain-send reconciliation, multi-turn mail, official Slack MCP / Teams, official M365/Outlook MCP scaffold, fault suite | 17, 20, 21, 22, 23, 24, 64 | E1, E2, E3 |
| **Wave B (After E2+E5)** | [E6](E6-construction-workflows.md) | Submittal closure, RFQ, PDF/XLSX/email-text quotes, bid leveling, disagreements, budgets/dates, PO issue/ack/delivery, domain completion | 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36 | E2, E5 |
| **Wave B (After E1+E3)** | [E7](E7-adaptive-planning.md) | Capability catalog, unfamiliar-job planning, typed waits/loops, structural replanning, approval invalidation, safe cancel, context discovery, missing-info resume, capability-gap handoff, held-out eval harness | 37, 38, 39, 40, 41, 42, 43, 44, 45, 46 | E1, E3 |
| **Wave C (UI + Adapters)** | [E8](E8-mission-control-ux.md) | Enterprise Tern (formerly Mission Control) UX: onboarding, plain-language jobs, plan review, exception supervision, health/reconciliation/quarantine inboxes, timeline, searchable evidence, assignments, audit exports, resilient UI states | 1, 2, 3, 4, 5, 47, 48, 49, 50, 51, 52, 53, 54, 55 | E1, E2, E5 (UI components can start in parallel against typed API contracts) |
| **Wave C (After E1+E3)** | [E9](E9-enterprise-adapters.md) | Official Remote MCP integrations (Atlassian Jira MCP, Linear MCP, Procore/ACC/SAP/NetSuite/P6 MCP-first with API fallback), controlled approval-gated portal fallback | 59, 60, 61 | E1, E3 |

## Official Remote MCP-first integration policy

Prefer each vendor's official Remote MCP Server over Streamable HTTP instead of forcing custom per-app OAuth apps and hand-rolled REST clients:
- **Gmail:** Official Google Workspace Gmail MCP Server (`https://gmailmcp.googleapis.com/mcp/v1` and `/mcp/v1self`, per [Google's official guide](https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server)).
- **Slack:** Official Slack MCP Server (`https://api.slack.com/`).
- **Atlassian (Jira & Confluence):** Official Atlassian Rovo Remote MCP Server (`https://mcp.atlassian.com/v2/mcp`, per [Atlassian docs](https://support.atlassian.com/atlassian-ai-gateway/docs/get-started-with-the-atlassian-remote-mcp-server/)).
- **Linear:** Official Linear Remote MCP Server ([Linear MCP guide](https://linear.app/docs/mcp)).
- **Microsoft 365 / Outlook:** Official Microsoft 365 / Agent 365 MCP Servers ([Microsoft Learn MCP catalog](https://learn.microsoft.com/)).
- **Procore / ACC / SAP / NetSuite / P6:** Connect via official/enterprise remote MCP endpoint when available; use direct REST API adapter only as fallback where no official MCP server exists.

Amber's harness still enforces durable ingestion/deduplication, raw-source evidence preservation, correlation/quarantine, exact-packet approval receipts, `UNKNOWN_OUTCOME` send reconciliation, and tenant/mandate authorization on top of every remote MCP server.

## Shared rules and owner gates

1. **No live external calls during automated verification.** Run `uv run --all-packages python -m pytest -m "not live" -p no:cacheprovider` and `uv run --all-packages python scripts/lint_invariants.py`.
2. **Preserve the frozen blueprint.** Never edit `kaya-track01-blueprint/IMPLEMENTATION_BLUEPRINT.md`.
3. **Owner-gated items stay explicit.** Real Google OAuth consent, live Slack/Outlook/ERP/Jira credentials, live held-out LLM runs, live economics (#13), and Kaya production connection (#62) are verified by the owner after code and offline verification pass.
4. **One heavy suite at a time.** Workers run scoped tests for their own project; the coordinator runs the full non-live integration gate once per merged wave.

## Complete 68-feature checklist

### Everyday user experience (E8)
- [ ] 1. Connect company tools (mailbox, project selection, connection health, granted permissions) -> E8 / E2
- [ ] 2. Create jobs in plain language (outcome, context, deadlines, budgets, approver) -> E8
- [ ] 3. Review proposed plan (actions, missing info, approval gates) -> E8 / E7
- [ ] 4. Supervise by exception (decisions, missing info, conflicts, failed integrations) -> E8
- [ ] 5. Inspect completed work (actual outcomes, open commitments, source evidence, action history) -> E8

### Enterprise foundation (E1, E4)
- [ ] 6. Company, project, and user accounts with enforced data isolation -> E1
- [ ] 7. Roles for administrators, project managers, operators, approvers, and auditors -> E1
- [ ] 8. SSO through OIDC, followed by SAML and automated user provisioning -> E1
- [ ] 9. Separate permissions for reading, sending, updating records, issuing orders, administering connections -> E1
- [ ] 10. Encrypted credentials, token refresh, rotation, revocation, and connection ownership -> E1
- [ ] 11. Project-scoped action mandates (allowed recipients, actions, amounts, expiration) -> E1
- [ ] 12. Server-enforced authorization on every action, including generated or revised plans -> E1
- [ ] 13. Retention, deletion, export, backup, and tested restoration -> E4
- [ ] 14. Audit attribution derived from authenticated identities -> E1
- [ ] 15. Usage limits, model budgets, rate limits, and operational alerts -> E1

### Email and communication (E2, E5)
- [ ] 16. Gmail OAuth connection and durable inbox synchronization -> E2
- [ ] 17. Outlook/Microsoft 365 support after Gmail workflow is proven -> E5
- [ ] 18. Email-body and attachment ingestion with original-source preservation -> E2
- [ ] 19. Reliable reply correlation, duplicate handling, and quarantine for ambiguous messages -> E2
- [ ] 20. Exact recipient, subject, body, and attachment previews before approval -> E5
- [ ] 21. Approved sending with a durable outbound record -> E5
- [ ] 22. Explicit uncertain-send handling when provider acceptance cannot be established -> E5
- [ ] 23. Multi-turn clarification, quote revisions, reminders, and escalation -> E5
- [ ] 24. Slack notifications and approval links, followed by Teams -> E5
- [ ] 25. Communication history attached to each project and job -> E2

### Useful construction workflows (E6)
- [ ] 26. Submittal chasing through replies, approved log updates, schedule exposure, unresolved-item reporting -> E6
- [ ] 27. RFQ preparation and approved distribution -> E6
- [ ] 28. Quote extraction from representative PDFs, spreadsheets, and supported email text -> E6
- [ ] 29. Bid comparison covering scope, exclusions, commercial terms, validity, delivery commitments -> E6
- [ ] 30. Specialist disagreement handling with competing evidence and resolution path -> E6
- [ ] 31. Budget and deadline enforcement -> E6
- [ ] 32. PO drafting with correct amounts, terms, and versioned approval packets -> E6
- [ ] 33. Separately authorized PO issue through customer system of record -> E6
- [ ] 34. Supplier acknowledgment and discrepancy handling -> E6
- [ ] 35. Delivery tracking, partial deliveries, shortages, and exceptions -> E6
- [ ] 36. Evidence-based completion criteria (`drafted`, `issued`, `accepted`, `delivered`, `handed_off`) -> E6

### Planning and agent behavior (E7)
- [ ] 37. Capability catalog describing available tools, inputs, permissions, and limitations -> E7
- [ ] 38. Bounded planning for jobs outside existing templates -> E7
- [ ] 39. Durable waits, reminders, deadlines, and controlled loops -> E7
- [ ] 40. Structural replanning when evidence, dates, or instructions change -> E7
- [ ] 41. Approval invalidation when action content or supporting evidence changes -> E7
- [ ] 42. Safe cancellation and truthful compensation status -> E7
- [ ] 43. Context discovery across authorized documents, messages, and records -> E7
- [ ] 44. Missing-information requests that resume the original job -> E7
- [ ] 45. Explicit capability-gap handoffs when Amber cannot complete the task -> E7
- [ ] 46. Held-out evaluations proving unfamiliar-job handling without template edits -> E7

### Operator workspace (E8)
- [ ] 47. Guided onboarding with a working sample project -> E8
- [ ] 48. Job creation, project overview, and a clear next-action queue -> E8
- [ ] 49. Approval inbox showing exact effects and supporting evidence -> E8
- [ ] 50. Readable timeline explaining actions, changes, delays, and decisions -> E8
- [ ] 51. Connection health, reconciliation, and failed-event inboxes -> E8
- [ ] 52. Searchable evidence with links to original messages and documents -> E8
- [ ] 53. Notifications, assignments, and escalation ownership -> E8
- [ ] 54. Completion reports and exportable audit records -> E8
- [ ] 55. Clear loading, empty, error, offline, and recovery states -> E8

### Kaya and company-system interoperability (E3, E9)
- [ ] 56. Versioned MCP interface with capability discovery and documented contracts -> E3
- [ ] 57. Authenticated service access, scoped credentials, and compatibility tests -> E3
- [ ] 58. Specialist registration, schema validation, health checks, and trace propagation -> E3
- [ ] 59. Customer-selected adapters (Procore, Autodesk ACC, SAP, NetSuite, P6) -> E9
- [ ] 60. Jira and Linear integration when part of customer workflow -> E9
- [ ] 61. Controlled browser automation for required portals without suitable APIs -> E9
- [ ] 62. Actual Kaya connection once Kaya confirms interface and authorization requirements -> E3 (owner/Kaya gate)

### Reliability and release quality (E0, E4, E5)
- [ ] 63. Correct confirmed proof-export ownership and duplicate-counting defects (C-06, C-07) -> E0
- [ ] 64. Test real provider behavior around crashes, timeouts, duplicate events, and partial completion -> E5
- [ ] 65. Preserve unresolved external effects across restart and restore -> E4
- [ ] 66. Correlate jobs, specialist calls, approvals, and provider actions in operational traces -> E0
- [ ] 67. Report model usage and costs with explicit unavailable or inconclusive values -> E0
- [ ] 68. Reproducible setup, deployment, upgrades, migrations, and rollback procedures -> E4
