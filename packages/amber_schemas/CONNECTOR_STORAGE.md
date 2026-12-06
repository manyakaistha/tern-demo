# Connector storage contracts

`connectors.sql` defines the shared sandbox tables. The following tables are owned and initialized by the connector that uses them. They are part of its persisted state and must survive a restart. The harness reads this state through MCP tools.

| Owner | Private tables | Purpose |
| --- | --- | --- |
| ERP | `erp_idempotency`, `po_approvals`, `po_voids`, `submittal_drafts`, `erp_meta` | Write reconciliation, approval and void history, draft patches, and seed metadata |
| Schedule | `sched_meta`, `package_tasks`, `schedule_proposals`, `proposal_keys` | Seed metadata, package-to-task mappings, and draft proposal reconciliation |
| Email | `mail_inbound` | Durable inbound delivery and cursor ordering |
| Vault | `artifacts`, `vault_meta` | Content metadata, revision history, and store metadata |
