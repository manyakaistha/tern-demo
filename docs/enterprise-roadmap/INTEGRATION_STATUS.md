# Enterprise delivery status

The E0–E9 implementation branches and the roadmap are included in this delivery. This is a code integration milestone. It does not establish that all 68 product outcomes work through the public server, or that any external service has passed live acceptance.

Coordinator: [#32](https://github.com/manyakaistha/amber-computer/issues/32). Remaining server and UI integration: [#54](https://github.com/manyakaistha/amber-computer/issues/54).

The [production implementation record](../production/IMPLEMENTATION.md) adds deployment, runtime identity, credential lifecycle, operational probes, service recovery, job diagnostics, and connected reliability evidence. The [production roadmap](../production/ROADMAP.md) and [customer acceptance protocol](../production/ACCEPTANCE.md) define the next qualification boundary. Historical open items below remain open unless that record provides a concrete completion check.

## Delivered code and remaining integration

| Project | Delivered code | Remaining boundary |
|---|---|---|
| E0 | Proof ownership and logical-send fixes, trace bundles, cost reporting | Live economics remains inconclusive until the owner runs the prescribed checks. |
| E1 | Opt-in identity, project roles, mandates, credential vault, budget primitives, identity-provider support | Model-call budget enforcement and complete deployment qualification remain open. |
| E2 | Gmail adapter, durable ingestion, evidence, correlation, quarantine | CLI/server store wiring and real mailbox acceptance remain open. |
| E3 | Remote MCP transport, scoped service access, specialist registry, compatibility contracts | Complete registry/server lifecycle wiring and an actual Kaya connection remain open. |
| E4 | Backup, restore, retention, migration and rollback tooling | Backups are signed, not encrypted. Review deployment and customer retention requirements before production use. |
| E5 | Approved outbound, ambiguous-write reconciliation, notification and Outlook scaffolds | Real provider tool names, response shapes, permissions, and recovery behavior remain unverified. |
| E6 | Quote evidence, commercial gates, PO lifecycle operations and completion reporting | Email quote-to-leveler wiring, a harness amendment stage, and live business-system acceptance remain open. |
| E7 | Capability catalog, adaptive planning, waits, plan revision and authority checks | Planner/revision entry points are not fully connected to amberd. Live held-out evaluation remains open. |
| E8 | Expanded Mission Control and workspace routes | Unknown-outcome display, project filtering, composer uploads, owner/notification state and business-outcome counts need integration. Some existing views explicitly show stubs. |
| E9 | Tracker, construction-system and portal adapter scaffolds | Customer endpoints and provider-specific contracts must be confirmed. Configurable defaults are not evidence of a working production integration. |

## Qualification rules

- [x] Keep the frozen blueprint document and verifier unchanged.
- [x] Preserve the base tool contract. The packaged enterprise contract adds the declared Gmail and PO lifecycle tools under a compatibility test.
- [x] Keep the uncompleted server/UI paths visible in issue #54.
- [ ] Establish live Gmail, Slack, Teams, Microsoft 365, tracker, customer ERP, and Kaya acceptance.
- [ ] Prove unfamiliar jobs with the live held-out protocol.
- [ ] Complete the 68-feature checklist with evidence for each actual product outcome.

The merge record on #32 and the integration pull request hold the exact candidate SHA, release-gate command, observed results, and connected-demo evidence. The release gate is `scripts/verify.sh`, including all blueprint checks, fresh workspace installation, code generation, invariant lint, and the non-live suite. A pytest-only result does not replace that gate.

Provider verification remains owner-gated. Automated verification must not send real vendor mail, issue real purchase orders, write production records, or invoke live model/CLI providers.
