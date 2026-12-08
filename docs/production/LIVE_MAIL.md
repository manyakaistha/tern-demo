# Live mail verification (one command; one or two real mailboxes)

## 0. Single mailbox: one Gmail account with an app password (start here)

```
uv run --all-packages python scripts/verify_live_mail.py \
    --single-account-file /secure/me.acct \
    --out-dir /tmp/amber-live-mail-single-$(date +%s)
```

`me.acct` is the account file of section 2 (`imap_host=imap.gmail.com`, `smtp_host=smtp.gmail.com`, `user=`, `password=` =
the 16-character app password, `chmod 600`). Exit code 0 only if all 15 checks pass; the report is
`live_mail_report.{json,md}` in `--out-dir`.

What single mode does:

* Amber's agent mailbox **is** the account. The "vendor" is its plus-address `user+vendor-<runid>@gmail.com`. Gmail delivers
  that to the same INBOX, and the vendor side logs in with the same file. `<runid>` is new every run.
* Before the server first polls, the script records the INBOX's current top UID (UIDNEXT-1) as Amber's high-water mark
  (`ids.inbox_hwm_seed` in the report). Amber therefore never downloads or lists your existing mail. It only reads
  messages that arrive during the run (`BODY.PEEK[]`, nothing is marked read).
* Any unrelated mail that arrives in the INBOX **during** the run is fetched like any inbound mail. It is stored under
  `<out-dir>/state/blobs` and in `state/mail.live.db`, so treat the out-dir as private and delete it when done.
* C13 compares the high-water mark across a restart about 1 s apart. An unrelated message arriving in exactly that
  window can make C13 fail spuriously; re-run if its detail shows the mark moved for a message that is not part of the run.
* The run leaves two synthetic messages in your mailbox: the RFQ (INBOX + Sent) and the vendor reply (INBOX + Sent).
  Delete them by hand afterwards if you like; the script deletes nothing.
* The plus-address is the vendor's registered `rfq_email` in the run's own seeded ERP copy (`state/erp.db`), so the
  recipient guard is exercised for real (C04).

Dry-run of exactly this mode (no network): `uv run --all-packages python scripts/verify_live_mail.py --dry-run --single`.

This proves Amber's email server works against **real** mailboxes: send, crash, reconcile without resending, receive a reply
exactly once. The same flow runs offline against a local TLS SMTP/IMAP server with `--dry-run` (see "Dry run").

## Live result (2026-12-08, single-mailbox mode)

One live run of `scripts/verify_live_mail.py --single-account-file <one Gmail account with an app password>` against
real Gmail (imap.gmail.com:993 / smtp.gmail.com:465) at commit e5ace9d: **PASS 14/14** (C01-C13 and C15; C14 is the
dry-run send count and does not apply live). What it showed on real Gmail:

- The daemon was SIGKILLed after Gmail accepted the RFQ. On restart the journal said SUBMITTING, and reconciliation found
  the message in `[Gmail]/Sent Mail` by Message-ID and marked it SENT with no second send (C05-C07).
- Exactly one RFQ reached the vendor plus-address, with its Message-ID preserved (C08, C09).
- The vendor reply (with a PDF quote) was stored once across two polls and a restart, threaded to the RFQ by
  In-Reply-To; Amber's own RFQ copy in the shared inbox was skipped (C11-C13). The attachment matched byte for byte.
- Gmail rewrote the reply's From to the base address; matching by In-Reply-To still worked.
- The password appears in no log, journal or report (C15).

One run only. The two-mailbox mode has not been run live.

## Which mail path to use

| path | what it is | credential | used for the first live test? |
|---|---|---|---|
| `servers/mcp_email` with `--account-file` (`mcp_email.live`) | plain IMAP + SMTP over implicit TLS | **app password** | **yes** |
| `servers/mcp_gmail` | Google's remote Gmail MCP server (read ingestion; approved send through `sender.py`) | OAuth (user-delegated token) | no, needs an OAuth consent flow |
| `servers/mcp_outlook` | Microsoft 365 Mail MCP scaffold | OAuth / Entra | no |

Before this change `mcp_email` only had the sandbox `mail.db` provider. `--account-file` swaps in the live backend; the three MCP
tools (`send_email`, `lookup_send`, `list_inbound`) and their frozen contract are unchanged, and the ERP recipient guard
(`RecipientPolicy`) still runs first, so a live mailbox can only ever be written to ACTIVE, prequalified ERP vendors.

## 1. Create the Gmail account(s) and app passwords

Single mode (section 0) needs one account; the two-mailbox mode needs two: **A** (Amber's agent mailbox) and **B** (the "vendor"). Use throwaway accounts, never a real inbox.

1. Create two new Google accounts.
2. For each: Google Account -> Security -> turn on **2-Step Verification** (app passwords do not exist without it).
3. For each: Google Account -> Security -> **App passwords** (https://myaccount.google.com/apppasswords) -> create one named
   `amber-live-mail`. Google shows a 16-character password once; remove the spaces when you paste it.
4. For each: Gmail -> Settings (gear) -> See all settings -> **Forwarding and POP/IMAP** -> **Enable IMAP**. (Recent Gmail
   versions may no longer show this switch because IMAP is always on; if you do not see it, nothing is needed.)
5. Workspace (company) accounts often have app passwords disabled by an admin; use ordinary `@gmail.com` accounts.

## 2. Account file format

One file per mailbox, `chmod 600`, kept outside the repository. Plain `key=value`, `#` starts a comment.

```
# agent.acct  (mailbox A)
imap_host=imap.gmail.com
smtp_host=smtp.gmail.com
imap_port=993
smtp_port=465
user=amber.agent.throwaway@gmail.com
password=abcdefghijklmnop
```

| key | required | default | meaning |
|---|---|---|---|
| `user`, `password` | yes | | login; `user` is also the From address unless `from_addr` is set |
| `host` | one of | | one host for both IMAP and SMTP |
| `port` | **rejected** | | ambiguous (IMAP and SMTP differ); the loader tells you to use `imap_port` / `smtp_port` |
| `imap_host`, `smtp_host` | one of | `host` | separate hosts (Gmail needs these) |
| `imap_port`, `smtp_port` | no | 993, 465 | implicit-TLS ports. There is no plaintext or STARTTLS mode |
| `from_addr` | no | `user` | envelope/header sender |
| `ca_file` | no | system CAs | extra CA bundle (used by `--dry-run`; leave unset for Gmail) |
| `sent_folder` | no | auto | override only if there is no `\Sent` special-use folder |
| `inbox_folder` | no | `INBOX` | |
| `timeout` | no | 30 | seconds per network operation |

Credentials are read **only** from these files named on the command line. They are never accepted as argument values or from
the environment, never logged, and never put in an error message. The run ends by scanning its own logs, journal and
reports for both passwords (check C15).

## 3. The command

```
uv run --all-packages python scripts/verify_live_mail.py \
    --agent-account-file /secure/agent.acct \
    --vendor-account-file /secure/vendor.acct \
    --out-dir /tmp/amber-live-mail-$(date +%s)
```

(`--account-file A --account-file B`, agent first, is accepted as an alternative spelling.) Use a fresh `--out-dir`. Exit code 0
only if every check passes. It writes `live_mail_report.json` and `live_mail_report.md` there, plus the server logs and journal
under `state/`. Real delivery is awaited for up to `--timeout` seconds (default 120). The only port the script opens is the
`mcp_email` server on `127.0.0.1:199xx` (19900-19999).

The script launches `python -m mcp_email serve --account-file A ... --allow-chaos-with-live` as a real subprocess, arms the
chaos file (`{"kill_after_smtp_accept": 1}`), and drives it over MCP/HTTP. The server refuses `--chaos-file` together with
`--account-file` unless `--allow-chaos-with-live` is given, so a production start cannot be armed by accident.

## 4. What each check proves

| id | check | what it proves |
|---|---|---|
| C01 | accounts_loaded | the file(s) parse; implicit-TLS ports. Two-mailbox: the mailboxes differ. Single: `mode=single` is recorded (`data.mode`, `ids.mailbox_mode`), A and B are the same login, and the vendor is a run-unique plus-address of A on A's domain |
| C02 | tls_login_and_sent_folder_discovery | certificates verify, the app passwords work for IMAP and SMTP, the Sent folder is found by the `\Sent` flag |
| C03 | clean_baseline | this run's unique key is in neither mailbox yet (vendor side: INBOX messages with the key **and** `To:` = the vendor address). Single: also seeds the INBOX high-water mark |
| C04 | recipient_guard_blocks_non_vendor | a non-ERP recipient is refused (`INVALID_INPUT`) and nothing reaches SMTP. Single: the account's own base address and a different plus-tag of the same mailbox are refused too, so the guard is the exact registered plus-address, not "same mailbox" |
| C05 | server_killed_after_smtp_accept | the server SIGKILLed itself after SMTP answered 250 and before the journal recorded it (returncode -9) |
| C06 | journal_not_sent_at_restart | the crash window is real: the journal says `SUBMITTING`, not `SENT` |
| C07 | reconcile_finds_sent_message_without_resend | after restart the script replays the SAME key first; Amber must answer `ALREADY_SENT` (polling up to `--timeout` while the provider's Sent folder catches up; attempts and ms-to-evidence are in the report), `lookup_send` then agrees, and the journal records `SENT` with evidence `imap_sent_search` (IMAP search by Message-ID, else `X-Amber-Key`). A resend would answer `SENT` and fail C07/C08 |
| C08 | vendor_inbox_has_exactly_one_rfq | the vendor's real INBOX holds **exactly 1** copy of the RFQ (selected by the run's key **and** an exact `To:` match on the vendor address; in single mode that is the shared INBOX) and A's Sent holds exactly 1 |
| C09 | message_id_preserved_by_provider | (same key + `To:` selection) the provider kept Amber's client-supplied Message-ID (this is what makes it a usable idempotency key; not known for Gmail until the first live run) |
| C10 | vendor_reply_sent | the vendor replies with `quote_VB_revB.pdf` attached, `In-Reply-To`/`References` = the Message-ID it actually received (as read in C09). Single: sent with the same login, `From:` and `Reply-To:` = the plus-address (Gmail may rewrite `From:` to the base address; C11 does not depend on it) |
| C11 | inbound_exactly_once_when_polled_twice | (paging through all of A's inbox) the reply is stored once; a second poll and a poll from the returned cursor add nothing; thread and `In-Reply-To` correlate to the RFQ; `list_inbound(thread_id=<RFQ thread>)` returns **only** the reply; the journal has **0** inbound rows for Amber's own RFQ. Single: Amber's RFQ copy in the shared INBOX was passed over (high-water mark >= its UID), no row has a UID at or below the seeded high-water mark (no pre-existing mail ingested), unrelated mail that arrives during the run is reported (`counts.unrelated_arrivals_during_run`) but does not fail the check, and the `From:` the reply arrived with is recorded (`counts.reply_from_as_received`) |
| C12 | quote_attachment_roundtrip | the stored `.eml` carries the PDF byte for byte (sha256 equal) |
| C13 | restart_keeps_high_water_mark | after another restart the reply is still stored once and the UID high-water mark is unchanged |
| C14 | server_side_witness | **dry-run only**: the SMTP server counted exactly 2 DATA transactions and nothing was marked `\Seen` |
| C15 | no_credentials_in_artifacts | neither password is in any log, journal or report |

In a live run there is no server-side DATA counter, so "sent exactly once" rests on C08 (counted in B's real INBOX and A's real
Sent) and C06/C07 (the journal state machine); C14 is skipped.

## How the guarantees are implemented (`servers/mcp_email/src/mcp_email/live.py`)

* **Idempotent send**: Message-ID `<amber-<key[:32]>@<from-domain>>` plus an `X-Amber-Key` header. Journal states:
  `PREPARED` (built, nothing on the wire) -> `SUBMITTING` (written immediately before the SMTP `DATA` command) -> `SENT`
  (after the 250). Only a row that never reached `SUBMITTING` may be sent. A `SUBMITTING` row is **never resent**: it is
  resolved only by positive evidence in the Sent folder; an empty search or a failed probe leaves it unknown and answers
  `UPSTREAM_ERROR` (retryable, `SEND_OUTCOME_UNKNOWN`) so the engine retries the probe, not the send.
* **Reconcile probe**: IMAP `UID SEARCH HEADER Message-ID` and `HEADER X-Amber-Key` in the Sent folder, each hit verified by
  fetching the real headers.
* **Own outbound copies are not inbound**: a message in INBOX whose Message-ID (or `X-Amber-Key`) is in Amber's own `sends`
  journal is Amber's outbound mail delivered back to its own mailbox (a plus-address of the agent account). It is skipped
  (counted as `own_outbound`), never stored or put on the RFQ thread; the high-water mark still advances past it. The test
  uses the journal, not `From:`, because a genuine reply may arrive From the agent's own address.
* **Inbound**: `UID SEARCH UID <hwm+1>:*`, filtered to `uid > hwm` client-side (the server answers the last message even when
  nothing is new), `BODY.PEEK[]` (does not mark mail read), message + blob + new high-water mark in one SQLite transaction,
  dedupe on Message-ID. A UIDVALIDITY change rescans from UID 1; dedupe keeps it exactly-once.
* **TLS**: `SMTP_SSL` / `IMAP4_SSL` with certificate and hostname verification, TLS >= 1.2. There is no plaintext path.

## Dry run (no network, no credentials)

```
uv run --all-packages python scripts/verify_live_mail.py --dry-run
uv run --all-packages python scripts/verify_live_mail.py --dry-run --single
uv run --all-packages python -m pytest evals/test_live_mail_dryrun.py -p no:cacheprovider
```

`scripts/live_mail_sim.py` is a real asyncio TLS SMTP/IMAP server on loopback ports 19900-19999 with a throwaway self-signed CA.
It files each submission into the sender's Sent folder like Gmail does, counts SMTP DATA transactions, reproduces the
`UID n:*` quirk, and supports UIDVALIDITY changes. Like Gmail, it delivers `user+tag@domain` to `user@domain`'s INBOX.
`--single` runs one account with 3 pre-existing INBOX messages, and has the sim rewrite a non-login `From:` to the login.
That is the harder case for C11: the vendor reply arrives From the base address.

## Not established offline (check the first live report)

Single mode specifically:

* That Gmail delivers a message an account sends to its own plus-address into INBOX as well as Sent. If it only files it
  in Sent, C08/C09 fail with "vendor inbox copies=0" and that is the answer.
* Whether Gmail keeps `From: user+vendor-...@gmail.com` on the reply or rewrites it to the base address. Either passes; the
  report records which (`counts.reply_from_as_received`).
* That Gmail keeps both client Message-IDs (the RFQ's and the reply's) when sender and recipient are the same account.

* That Gmail preserves a client-supplied `Message-ID` and the custom `X-Amber-Key` header (C09, C07).
* That Gmail files SMTP submissions into `[Gmail]/Sent Mail` itself and how soon it becomes searchable. A server that does
  not file Sent copies cannot be reconciled by this design; an eventual-consistency lag leaves the send *unknown* (safe, not
  resent), and the probe is retried.
* How fast Gmail delivers A -> B and B -> A (the script waits up to `--timeout`).
* Gmail's header search is substring-based; the code re-checks the fetched headers for an exact match.
* STARTTLS on port 587 is not supported by design (implicit TLS only).

* A send stuck `SUBMITTING` on a provider that never files Sent copies is retried (probe only, never resent) indefinitely; there is
  no operator-release tool for the live journal yet.
* Windows: the hard-kill return code is taken from `amber_connectors_sdk.proc`; not run on Windows.
