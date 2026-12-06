"""Initial + incremental (``history.list``) Gmail sync, message ingestion, buffering, quarantine and event dispatch.

Cursor safety (Feature 16):

* A message is ingested (raw blob + row + attachments + disposition) in ONE transaction, deduplicated by
  ``(mailbox_id, provider_message_id)``, and only then does ``store.advance_history`` move the cursor. The cursor never
  moves ahead of persisted data, and never moves backwards.
* Initial sync records ``profile.historyId`` as a baseline BEFORE listing, checkpoints the list ``pageToken`` after each
  persisted page (a restart resumes there), and sets ``history_id = baseline`` only when the listing is complete, so
  anything that arrived during the listing is replayed by the first incremental sync (idempotent).
* ``history.list`` answering 404 (cursor older than ~a week) triggers a BOUNDED resync: a ``q=after:`` listing from just
  before the newest ingested message, capped at ``resync_max_pages`` per call (checkpointed, resumable). Known ids are
  skipped without being re-fetched, so nothing is duplicated.
* A Pub/Sub push is only a wake-up (``handle_push`` sets ``wake_pending``); its ``historyId`` is never used as a cursor
  or as evidence.
"""
from __future__ import annotations

import base64
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from mcp_gmail.correlate import BUFFER, MATCH, Decision, Directory, Inbound, correlate
from mcp_gmail.mime_parser import PARSER_VERSION, ParsedMessage, parse_rfc822, sha256_hex
from mcp_gmail.oauth import GMAIL_API, AuthExpired, OAuthError, OAuthFlow, iso, utcnow
from mcp_gmail.store import GmailStore, StoreDirectory
from mcp_gmail.transport import HttpResponse, HttpTransport

MAX_PAGE = 100
ARTIFACT_KINDS = {"application/pdf": "SOURCE_PDF",
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "SOURCE_XLSX"}


class GmailHttpError(Exception):
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__(f"gmail answered {status}: {body.get('error', body)}")
        self.status, self.body = status, body


class HistoryExpired(Exception):
    """``history.list`` 404: the stored cursor is too old for Gmail to replay."""


class EventSink(Protocol):
    """Receives ``vendor_email`` events; mirrors ``Engine.submit_external_event`` (sync or async)."""

    def submit(self, *, job_id: str, event_kind: str, dedupe_key: str, payload: dict[str, Any],
               artifacts: list[dict[str, Any]], actor: str) -> Any: ...


@dataclass
class IngestConfig:
    correlation_secret: bytes | None = None
    require_auth: bool = True
    buffer_ttl: timedelta = timedelta(hours=72)
    resync_max_pages: int = 50
    page_size: int = MAX_PAGE
    resync_slack: timedelta = timedelta(days=1)


@dataclass
class SyncReport:
    mailbox_id: str
    mode: str = "NONE"             # NONE | INITIAL | INCREMENTAL | RESYNC
    skipped: str | None = None     # reason the mailbox was not synced
    fetched: int = 0
    ingested: int = 0
    duplicates: int = 0
    gone: int = 0
    correlated: int = 0
    quarantined: int = 0
    buffered: int = 0
    history_id: str | None = None
    cursor_expired: bool = False
    complete: bool = True
    error: str | None = None
    ids: list[str] = field(default_factory=list)


class MailSource(Protocol):
    """What the ingestor needs from a mailbox. Implemented by ``remote_client.RemoteGmailClient`` (official remote Gmail
    MCP server, the primary path) and by ``GmailClient`` (optional direct REST fallback).

    ``supports_history``: True when the source can replay changes from a stored cursor (``history``). False sources are
    polled: the cursor is the newest ingested ``internalDate`` (ms) and each pass lists ``after:`` that point."""

    supports_history: bool

    def baseline(self) -> str | None: ...
    def list_messages(self, *, page_token: str | None, q: str | None, max_results: int) -> dict[str, Any]: ...
    def get_raw(self, provider_id: str) -> dict[str, Any] | None: ...
    def history(self, *, start: str, page_token: str | None, max_results: int) -> dict[str, Any]: ...
    def close(self) -> None: ...


class GmailClient:
    """OPTIONAL direct REST fallback source (Gmail REST + the OAuth flow in ``oauth.py``)."""

    supports_history = True

    def baseline(self) -> str | None:
        return str(self.profile()["historyId"])

    def close(self) -> None:
        return None

    def __init__(self, transport: HttpTransport, oauth: OAuthFlow, mailbox_id: str) -> None:
        self.http, self.oauth, self.mailbox_id = transport, oauth, mailbox_id

    def _get(self, path: str, params: dict[str, Any] | None = None) -> HttpResponse:
        for attempt in (0, 1):
            tok = self.oauth.access_token(self.mailbox_id, force_refresh=bool(attempt))
            r = self.http.request("GET", f"{GMAIL_API}{path}", headers={"Authorization": f"Bearer {tok}"}, params=params)
            if r.status != 401:
                return r
        return r

    def profile(self) -> dict[str, Any]:
        r = self._get("/users/me/profile")
        if r.status != 200:
            raise GmailHttpError(r.status, r.body)
        return r.body

    def list_messages(self, *, page_token: str | None, q: str | None, max_results: int) -> dict[str, Any]:
        params: dict[str, Any] = {"maxResults": max_results}
        if page_token:
            params["pageToken"] = page_token
        if q:
            params["q"] = q
        r = self._get("/users/me/messages", params)
        if r.status != 200:
            raise GmailHttpError(r.status, r.body)
        return r.body

    def get_raw(self, provider_id: str) -> dict[str, Any] | None:
        r = self._get(f"/users/me/messages/{provider_id}", {"format": "raw"})
        if r.status == 404:
            return None  # deleted between listing and fetch
        if r.status != 200:
            raise GmailHttpError(r.status, r.body)
        return r.body

    def history(self, *, start: str, page_token: str | None, max_results: int) -> dict[str, Any]:
        params: dict[str, Any] = {"startHistoryId": start, "historyTypes": "messageAdded", "maxResults": max_results}
        if page_token:
            params["pageToken"] = page_token
        r = self._get("/users/me/history", params)
        if r.status == 404:
            raise HistoryExpired(start)
        if r.status != 200:
            raise GmailHttpError(r.status, r.body)
        return r.body


def _b64url(s: str) -> bytes:
    s = s.replace("+", "-").replace("/", "_")  # tolerate standard base64
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class MailboxIngestor:
    def __init__(self, store: GmailStore, oauth: OAuthFlow, transport: HttpTransport, *, config: IngestConfig | None = None,
                 clock: Callable[[], datetime] = utcnow, source_factory: Callable[[Any], MailSource] | None = None) -> None:
        self.store, self.oauth, self.http = store, oauth, transport
        self._source_factory = source_factory
        self.cfg, self.clock = config or IngestConfig(), clock
        self.directory: Directory = StoreDirectory(store)

    def _now(self) -> str:
        return iso(self.clock())

    # ---- public entry points ----------------------------------------------------------------------------------
    def sync_mailbox(self, mailbox_id: str) -> SyncReport:
        rep = SyncReport(mailbox_id)
        conn = self.store.connection(mailbox_id)
        if conn is None:
            rep.skipped = "UNKNOWN_MAILBOX"
            return rep
        if conn["status"] in ("AUTH_EXPIRED", "PAUSED"):
            rep.skipped = conn["status"]  # no network, no cursor movement; other mailboxes are unaffected
            rep.history_id = conn["history_id"]
            return rep
        if self._source_factory is not None:
            client = self._source_factory(conn)
        elif conn["source"] == "REST" and self.oauth is not None:
            client = GmailClient(self.http, self.oauth, mailbox_id)
        else:
            raise RuntimeError(f"mailbox {mailbox_id} uses source {conn['source']} but no source_factory was configured")
        try:
            if conn["sync_phase"] in ("INITIAL", "RESYNC", "POLL"):
                self._listing(client, mailbox_id, rep, conn["sync_phase"])
            elif conn["history_id"] is None:
                self._begin_listing(client, mailbox_id, "INITIAL", None)
                self._listing(client, mailbox_id, rep, "INITIAL")
            elif not client.supports_history:  # poll from the newest-ingested watermark (dedupe makes the overlap harmless)
                slack = int(self.cfg.resync_slack.total_seconds())
                self._begin_listing(client, mailbox_id, "POLL", f"after:{max(0, int(conn['history_id']) // 1000 - slack)}")
                self._listing(client, mailbox_id, rep, "POLL")
            else:
                self._incremental(client, mailbox_id, rep)
            if rep.complete:
                self.store.update_sync_state(mailbox_id, last_sync_at=self._now(), last_error=None)
                if self.store.connection(mailbox_id)["status"] == "SYNC_ERROR":
                    self.store.set_status(mailbox_id, "CONNECTED", now=self._now())
        except AuthExpired as e:
            rep.skipped, rep.error, rep.complete = "AUTH_EXPIRED", str(e), False
            if self.store.connection(mailbox_id)["status"] != "AUTH_EXPIRED":  # sources that do not own the store (MCP)
                self.store.set_status(mailbox_id, "AUTH_EXPIRED", now=self._now(), error=str(e)[:300],
                                      alert=("AUTH_EXPIRED", str(e)[:300]))
        except (GmailHttpError, OAuthError) as e:
            rep.error, rep.complete = str(e), False
            self.store.set_status(mailbox_id, "SYNC_ERROR", now=self._now(), error=str(e)[:300],
                                  alert=("SYNC_ERROR", str(e)[:300]))
        finally:
            client.close()
        self.release_buffer(mailbox_id)
        rep.history_id = self.store.connection(mailbox_id)["history_id"]
        return rep

    def sync_all(self) -> list[SyncReport]:
        return [self.sync_mailbox(c["mailbox_id"]) for c in self.store.connections()]

    def handle_push(self, envelope: dict[str, Any]) -> list[str]:
        """Pub/Sub push body -> wake-ups. The payload is NOT evidence: only the mailbox address is read, and only to
        mark it for a real sync; ``historyId`` in the payload is ignored."""
        try:
            data = json.loads(_b64url(str(envelope["message"]["data"])))
            addr = str(data["emailAddress"]).lower()
        except (KeyError, TypeError, ValueError):
            return []
        ids = []
        for c in self.store.connections_by_address(addr):
            self.store.update_sync_state(c["mailbox_id"], wake_pending=1)
            ids.append(c["mailbox_id"])
        return ids

    def sync_wakeups(self) -> list[SyncReport]:
        out = []
        for c in self.store.c.execute("SELECT mailbox_id FROM connections WHERE wake_pending=1 ORDER BY mailbox_id").fetchall():
            out.append(self.sync_mailbox(c[0]))
            self.store.update_sync_state(c[0], wake_pending=0)
        return out

    # ---- listing phases (INITIAL / RESYNC) ----------------------------------------------------------------------
    def _begin_listing(self, client: MailSource, mailbox_id: str, phase: str, q: str | None) -> None:
        baseline = client.baseline()  # taken BEFORE listing (None for poll-only sources); newer changes are replayed afterwards
        self.store.update_sync_state(mailbox_id, sync_phase=phase, baseline_history_id=baseline, page_token=None, list_query=q)

    def _listing(self, client: MailSource, mailbox_id: str, rep: SyncReport, phase: str) -> None:
        rep.mode = phase
        conn = self.store.connection(mailbox_id)
        pages = 0
        while True:
            conn = self.store.connection(mailbox_id)
            if phase == "RESYNC" and pages >= self.cfg.resync_max_pages:
                rep.complete = False
                self.store.set_status(mailbox_id, "SYNC_ERROR", now=self._now(), error="resync bound reached; resumable",
                                      alert=("RESYNC_INCOMPLETE", f"stopped after {pages} pages; page_token checkpointed"))
                return
            resp = client.list_messages(page_token=conn["page_token"], q=conn["list_query"], max_results=self.cfg.page_size)
            for m in resp.get("messages", []):
                rep.fetched += 1
                self._ingest_one(client, mailbox_id, str(m["id"]), rep)
            pages += 1
            nxt = resp.get("nextPageToken")
            if nxt:
                self.store.update_sync_state(mailbox_id, page_token=nxt)  # checkpoint AFTER the page is persisted
                continue
            if client.supports_history:
                final = conn["baseline_history_id"]
            else:  # watermark = newest ingested internalDate (ms); "0" for an empty mailbox
                final = str(self.store.c.execute("SELECT COALESCE(MAX(internal_ts), 0) FROM messages WHERE mailbox_id=?",
                                                 (mailbox_id,)).fetchone()[0])
            self.store.advance_history(mailbox_id, final)
            self.store.update_sync_state(mailbox_id, sync_phase="INCREMENTAL", baseline_history_id=None, page_token=None, list_query=None)
            if phase == "RESYNC":
                self.store.add_alert(mailbox_id, "HISTORY_EXPIRED_RESYNCED", f"resynced {rep.fetched} listed ids", self._now())
            return

    # ---- incremental ---------------------------------------------------------------------------------------------
    def _incremental(self, client: MailSource, mailbox_id: str, rep: SyncReport) -> None:
        rep.mode = "INCREMENTAL"
        token: str | None = None
        while True:
            cur = self.store.connection(mailbox_id)["history_id"]
            try:
                resp = client.history(start=cur, page_token=token, max_results=self.cfg.page_size)
            except HistoryExpired:
                rep.cursor_expired = True
                newest = self.store.c.execute("SELECT MAX(internal_ts) FROM messages WHERE mailbox_id=?", (mailbox_id,)).fetchone()[0]
                q = None
                if newest is not None:
                    q = f"after:{max(0, int(newest // 1000 - self.cfg.resync_slack.total_seconds()))}"
                self._begin_listing(client, mailbox_id, "RESYNC", q)
                self._listing(client, mailbox_id, rep, "RESYNC")
                rep.mode = "RESYNC"
                return
            seen: list[str] = []
            top = -1
            for rec in resp.get("history", []):
                top = max(top, int(rec["id"]))
                for added in rec.get("messagesAdded", []):
                    pid = str(added["message"]["id"])
                    if pid not in seen:
                        seen.append(pid)
            for pid in seen:
                rep.fetched += 1
                self._ingest_one(client, mailbox_id, pid, rep)
            nxt = resp.get("nextPageToken")
            if nxt:
                if top >= 0:
                    self.store.advance_history(mailbox_id, str(top))  # everything up to `top` is persisted
                token = nxt
                continue
            self.store.advance_history(mailbox_id, str(resp.get("historyId", top)))
            return

    # ---- one message -----------------------------------------------------------------------------------------------
    def _ingest_one(self, client: MailSource, mailbox_id: str, pid: str, rep: SyncReport) -> None:
        if self.store.has_message(mailbox_id, pid):
            rep.duplicates += 1
            return
        got = client.get_raw(pid)
        if got is None:
            rep.gone += 1
            return
        raw = _b64url(str(got["raw"]))
        disp = self._persist(mailbox_id, pid, got, raw)
        if disp == "DUPLICATE":
            rep.duplicates += 1
            return
        rep.ingested += 1
        rep.ids.append(pid)
        if disp == "CORRELATED":
            rep.correlated += 1
        elif disp == "QUARANTINED":
            rep.quarantined += 1
        elif disp == "BUFFERED":
            rep.buffered += 1

    def _inbound(self, conn: Any, parsed: ParsedMessage, thread_id: str | None) -> Inbound:
        return Inbound(mailbox_address=conn["mailbox_address"], mailbox_project_id=conn["project_id"], from_addr=parsed.from_addr,
                       message_id=parsed.message_id, in_reply_to=parsed.in_reply_to, references=parsed.references,
                       thread_id=thread_id, auth_results=parsed.auth_results, correlation_header=parsed.correlation_header)

    def _persist(self, mailbox_id: str, pid: str, got: dict[str, Any], raw: bytes) -> str:
        conn = self.store.connection(mailbox_id)
        parsed = parse_rfc822(raw)
        thread_id = got.get("threadId")
        internal_ms = int(got.get("internalDate", 0))
        received = iso(datetime.fromtimestamp(internal_ms / 1000, UTC))
        outbound = "SENT" in (got.get("labelIds") or []) or parsed.from_addr == conn["mailbox_address"]
        decision: Decision | None = None
        if not outbound:
            decision = correlate(self._inbound(conn, parsed, thread_id), self.directory, secret=self.cfg.correlation_secret,
                                 require_auth=self.cfg.require_auth)
        disposition = "OUTBOUND" if outbound else {MATCH: "CORRELATED", BUFFER: "BUFFERED"}.get(decision.kind, "QUARANTINED")  # type: ignore[union-attr]
        now = self._now()
        with self.store.tx() as c:
            if self.store.has_message(mailbox_id, pid):  # a concurrent worker won the race: exactly one row
                return "DUPLICATE"
            sha = self.store.put_blob(raw)
            seq = self.store.next_seq("messages")
            c.execute("INSERT INTO messages(mailbox_id, provider_message_id, project_id, thread_id, direction, message_id, in_reply_to,"
                      " references_json, from_addr, to_json, subject, received_at, internal_ts, raw_sha256, raw_size, body_sha256,"
                      " body_source, parser_version, disposition, job_id, reason, ingested_seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (mailbox_id, pid, conn["project_id"], thread_id, "OUTBOUND" if outbound else "INBOUND", parsed.message_id,
                       parsed.in_reply_to, json.dumps(parsed.references), parsed.from_addr, json.dumps(parsed.to_addrs),
                       parsed.subject, received, internal_ms, sha, len(raw), sha256_hex(parsed.body_text.encode()), parsed.body_source,
                       PARSER_VERSION, disposition, decision.job_id if decision and decision.kind == MATCH else None,
                       decision.reason if decision and decision.kind != MATCH else None, seq))
            for a in parsed.attachments:
                c.execute("INSERT INTO attachments(mailbox_id, provider_message_id, part_id, filename, declared_mime, sniffed_mime,"
                          " sha256, size, extract_status, extracted_text, extract_error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (mailbox_id, pid, a.part_id, a.filename, a.declared_mime, a.sniffed_mime, self.store.put_blob(a.data),
                           a.size, a.extract_status, a.extracted_text, a.extract_error))
            if decision is not None:
                self._apply(c, mailbox_id, pid, conn["project_id"], decision, parsed, now)
        return disposition

    def _apply(self, c: Any, mailbox_id: str, pid: str, project_id: str, d: Decision, parsed: ParsedMessage, now: str) -> None:
        if d.kind == MATCH:
            key = f"email:{parsed.message_id}" if parsed.message_id else f"gmail:{mailbox_id}:{pid}"
            c.execute("INSERT OR IGNORE INTO event_outbox(mailbox_id, provider_message_id, job_id, dedupe_key, routing_json, created_at, seq)"
                      " VALUES (?,?,?,?,?,?,?)", (mailbox_id, pid, d.job_id, key, json.dumps({"method": "AUTO", "evidence": d.evidence}, sort_keys=True),
                                                  now, self.store.next_seq("outbox")))
        elif d.kind == BUFFER:
            c.execute("INSERT OR IGNORE INTO early_buffer(mailbox_id, provider_message_id, buffered_at, expires_at) VALUES (?,?,?,?)",
                      (mailbox_id, pid, now, iso(self.clock() + self.cfg.buffer_ttl)))
        else:
            c.execute("INSERT OR IGNORE INTO quarantine(mailbox_id, provider_message_id, project_id, reason, reasons_json, candidates_json,"
                      " evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (mailbox_id, pid, project_id, d.reason, json.dumps(d.reasons), json.dumps(d.candidates),
                       json.dumps(d.evidence, sort_keys=True), now))

    # ---- early-reply buffer ---------------------------------------------------------------------------------------
    def release_buffer(self, mailbox_id: str | None = None) -> dict[str, int]:
        """Re-correlate buffered early replies (call after new outbound records appear and after each sync)."""
        out = {"matched": 0, "quarantined": 0, "still_buffered": 0}
        sql = "SELECT * FROM early_buffer" + (" WHERE mailbox_id=?" if mailbox_id else "") + " ORDER BY buffered_at, provider_message_id"
        for b in self.store.c.execute(sql, (mailbox_id,) if mailbox_id else ()).fetchall():
            mid, pid = b["mailbox_id"], b["provider_message_id"]
            conn, msg = self.store.connection(mid), self.store.message(mid, pid)
            parsed = parse_rfc822(self.store.get_blob(msg["raw_sha256"]))
            d = correlate(self._inbound(conn, parsed, msg["thread_id"]), self.directory, secret=self.cfg.correlation_secret,
                          require_auth=self.cfg.require_auth)
            now = self._now()
            if d.kind == BUFFER and b["expires_at"] <= now:
                d = Decision("QUARANTINE", "EARLY_REPLY_EXPIRED", reasons=["EARLY_REPLY_EXPIRED"], evidence={"buffered_at": b["buffered_at"]})
            if d.kind == BUFFER:
                out["still_buffered"] += 1
                continue
            with self.store.tx() as c:
                c.execute("DELETE FROM early_buffer WHERE mailbox_id=? AND provider_message_id=?", (mid, pid))
                if d.kind == MATCH:
                    c.execute("UPDATE messages SET disposition='CORRELATED', job_id=?, reason=NULL WHERE mailbox_id=? AND provider_message_id=?",
                              (d.job_id, mid, pid))
                    out["matched"] += 1
                else:
                    c.execute("UPDATE messages SET disposition='QUARANTINED', reason=? WHERE mailbox_id=? AND provider_message_id=?",
                              (d.reason, mid, pid))
                    out["quarantined"] += 1
                self._apply(c, mid, pid, conn["project_id"], d, parsed, now)
        return out

    # ---- quarantine resolution (the only write the MCP surface performs) --------------------------------------------
    def assign_quarantine(self, quarantine_id: int, *, job_id: str, reviewer: str) -> dict[str, Any]:
        q = self.store.c.execute("SELECT * FROM quarantine WHERE quarantine_id=?", (quarantine_id,)).fetchone()
        if q is None:
            raise LookupError(f"quarantine item {quarantine_id} not found")
        if q["status"] != "OPEN":
            raise PermissionError(f"quarantine item {quarantine_id} is already {q['status']}")
        proj = self.directory.job_project(job_id)
        if proj is None:
            raise ValueError(f"job {job_id} has no outbound record; refusing to route to an unknown job")
        if proj != q["project_id"]:
            raise PermissionError(f"job {job_id} belongs to project {proj}, not {q['project_id']}: cross-project assignment refused")
        now = self._now()
        msg = self.store.message(q["mailbox_id"], q["provider_message_id"])
        key = f"email:{msg['message_id']}" if msg["message_id"] else f"gmail:{q['mailbox_id']}:{q['provider_message_id']}"
        with self.store.tx() as c:
            c.execute("UPDATE quarantine SET status='ASSIGNED', assigned_job_id=?, resolved_by=?, resolved_at=? WHERE quarantine_id=?",
                      (job_id, reviewer, now, quarantine_id))
            c.execute("UPDATE messages SET disposition='ASSIGNED', job_id=? WHERE mailbox_id=? AND provider_message_id=?",
                      (job_id, q["mailbox_id"], q["provider_message_id"]))
            c.execute("INSERT OR IGNORE INTO event_outbox(mailbox_id, provider_message_id, job_id, dedupe_key, routing_json, created_at, seq)"
                      " VALUES (?,?,?,?,?,?,?)",
                      (q["mailbox_id"], q["provider_message_id"], job_id, key,
                       json.dumps({"method": "QUARANTINE_ASSIGNED", "reviewer": reviewer, "quarantine_id": quarantine_id,
                                   "original_reason": q["reason"]}, sort_keys=True), now, self.store.next_seq("outbox")))
        return {"quarantine_id": quarantine_id, "status": "ASSIGNED", "job_id": job_id}

    def dismiss_quarantine(self, quarantine_id: int, *, reviewer: str) -> dict[str, Any]:
        with self.store.tx() as c:
            r = c.execute("UPDATE quarantine SET status='DISMISSED', resolved_by=?, resolved_at=? WHERE quarantine_id=? AND status='OPEN'",
                          (reviewer, self._now(), quarantine_id))
            if r.rowcount != 1:
                raise PermissionError(f"quarantine item {quarantine_id} is not OPEN")
        return {"quarantine_id": quarantine_id, "status": "DISMISSED", "job_id": None}

    # ---- event delivery ---------------------------------------------------------------------------------------------
    def build_event(self, mailbox_id: str, pid: str) -> dict[str, Any]:
        msg = self.store.message(mailbox_id, pid)
        raw = self.store.get_blob(msg["raw_sha256"])
        parsed = parse_rfc822(raw)
        ob = self.store.c.execute("SELECT * FROM event_outbox WHERE mailbox_id=? AND provider_message_id=?", (mailbox_id, pid)).fetchone()
        atts = self.store.attachments(mailbox_id, pid)
        name = msg["message_id"] or pid
        artifacts = [{"logical_name": f"email:{name}", "kind": "SOURCE_EMAIL", "mime_type": "message/rfc822", "revision": "A",
                      "content_b64": base64.b64encode(raw).decode(), "source_ref": f"gmail:{mailbox_id}:{pid}"}]
        att_meta = []
        for a in atts:
            mime = a["sniffed_mime"] or a["declared_mime"]
            att_meta.append({"filename": a["filename"], "artifact_id": "sha256:" + a["sha256"], "mime_type": mime, "size": a["size"]})
            if mime in ARTIFACT_KINDS:
                artifacts.append({"logical_name": f"attachment:{name}:{a['filename']}", "kind": ARTIFACT_KINDS[mime], "mime_type": mime,
                                  "revision": "A", "content_b64": base64.b64encode(self.store.get_blob(a["sha256"])).decode(),
                                  "source_ref": f"gmail:{mailbox_id}:{pid}"})
        payload = {"source": "gmail", "trust": parsed.trust, "message_id": msg["message_id"], "provider_message_id": pid,
                   "mailbox_id": mailbox_id, "thread_id": msg["thread_id"], "in_reply_to": msg["in_reply_to"],
                   "references": json.loads(msg["references_json"]), "from_addr": msg["from_addr"], "to_addrs": json.loads(msg["to_json"]),
                   "subject": msg["subject"], "received_at": msg["received_at"], "raw_artifact_id": "sha256:" + msg["raw_sha256"],
                   "body_text": parsed.body_text, "attachments": att_meta, "routing": json.loads(ob["routing_json"]),
                   "vendor_id": self.store.vendor_id(msg["project_id"], msg["from_addr"])}
        return {"job_id": ob["job_id"], "event_kind": "vendor_email", "dedupe_key": ob["dedupe_key"],
                "payload": {k: v for k, v in payload.items() if v is not None}, "artifacts": artifacts,
                "actor": f"gmail:{mailbox_id}"}

    async def dispatch_pending(self, sink: EventSink, *, limit: int = 100) -> dict[str, Any]:
        """Deliver PENDING outbox rows in order. Safe to repeat: the sink dedupes on ``dedupe_key`` and a row is marked
        DELIVERED only after the sink returned."""
        delivered, failed = 0, []
        rows = self.store.c.execute("SELECT mailbox_id, provider_message_id FROM event_outbox WHERE status='PENDING' ORDER BY seq LIMIT ?",
                                    (limit,)).fetchall()
        for mid, pid in rows:
            ev = self.build_event(mid, pid)
            try:
                res = sink.submit(**ev)
                if inspect.isawaitable(res):
                    res = await res
            except Exception as e:  # noqa: BLE001 - a rejected event stays PENDING for an operator; later rows still go
                self.store.c.execute("UPDATE event_outbox SET attempts=attempts+1 WHERE mailbox_id=? AND provider_message_id=?", (mid, pid))
                failed.append({"provider_message_id": pid, "error": f"{type(e).__name__}: {e}"})
                continue
            self.store.c.execute("UPDATE event_outbox SET status='DELIVERED', attempts=attempts+1, delivered_at=? "
                                 "WHERE mailbox_id=? AND provider_message_id=?", (self._now(), mid, pid))
            delivered += 1
        return {"delivered": delivered, "failed": failed}
