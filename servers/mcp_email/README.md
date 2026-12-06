# mcp-email

`send_email` / `lookup_send` / `list_inbound` over the **unchanged** `SandboxMail` (`mail.db`), plus recipient validation.

```
python -m mcp_email serve --db var/mail.db --erp-db var/erp.db --blob-dir var/blobs --chaos-file var/chaos.json --port 8721
env fallbacks: AMBER_MAIL_DB, AMBER_ERP_DB, AMBER_BLOB_DIR, AMBER_EMAIL_CHAOS_FILE
```

* **Never invent vendors:** with `--erp-db` set, every `to_addrs` entry must equal (case-insensitive) the `rfq_email` of an
  ACTIVE, prequalified ERP `vendors` row, else `INVALID_INPUT` ("RECIPIENT_NOT_AN_ERP_VENDOR ...") and **no row is written**.
  Without `--erp-db` the policy is open (warning logged). In-process: `GuardedMail(SandboxMail(path), RecipientPolicy(erp_db))`.
* Idempotent on `idempotency_key` (64 hex): replay returns the same `message_id` with `status=ALREADY_SENT`.
* In-thread mail needs `thread_id` (the RFQ's `message_id`) AND `in_reply_to`; SandboxMail starts a new thread otherwise.
* `list_inbound`: `next_cursor` follows DELIVERY order (`mail_inbound.seq`), pass it as `since_cursor`.
* 503 chaos: write `{"fail_next": n}` to the chaos file (`sim/chaos.py`); each send consumes one and answers
  `UPSTREAM_ERROR` with `retryable=true`, no row written.

## Engine adapter (`LedgeredConnector` over HTTP)

| ledger call | MCP tool | mapping |
|---|---|---|
| `act("send_rfq"/"reminder"/"clarify"/"notify"/"send_email", args, key, mode)` | `send_email` | `{idempotency_key: key, mode, to_addrs, subject, body_text, thread_id?, in_reply_to?, attachment_artifact_ids?}`; `external_ref = result.message_id` |
| `lookup(action, key)` | `lookup_send` `{idempotency_key: key}` | `found=false` -> `None`; else `{message_id, status, external_ref: message_id}` |
| tool error `UPSTREAM_ERROR` with `retryable=true` | | raise `ConnectorUnavailable` (ledger retries with the SAME key) |
