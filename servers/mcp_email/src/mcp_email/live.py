"""Live IMAP/SMTP backend for ``mcp-email`` (a real mailbox reached with an app password; TLS only).

``python -m mcp_email serve --account-file <file>`` swaps the sandbox ``mail.db`` provider for this module. The three MCP
tools keep their frozen contract; what changes is what stands behind them:

* ``send_email``: SMTP over implicit TLS (port 465 style; no plaintext, no STARTTLS downgrade). The RFC 5322 Message-ID is
  derived from the idempotency key (``<amber-<key[:32]>@<from-domain>>``) and the key is also written to an
  ``X-Amber-Key`` header. A local write-ahead journal (``<db>.live.db``) records ``PREPARED`` (message built, nothing on
  the wire), ``SUBMITTING`` (written immediately BEFORE the SMTP ``DATA`` command) and ``SENT`` (after the 250 answer).
  A row that never reached ``SUBMITTING`` is provably unsent and safe to send; a ``SUBMITTING`` row is NEVER resent: it is
  resolved only by positive evidence in the Sent folder (see ``probe_sent``).
* ``lookup_send`` / the reconcile probe: IMAP ``UID SEARCH HEADER Message-ID`` and ``HEADER X-Amber-Key`` in the Sent
  folder (found through the ``\\Sent`` special-use flag, not a hard-coded localized name); every hit is verified by
  fetching the real headers. A miss or any probe error is "no proof", never "not sent".
* ``list_inbound``: polls INBOX by UID. ``(folder, UIDVALIDITY, last_uid)`` is persisted in the journal; only
  ``uid > last_uid`` is fetched (``BODY.PEEK[]``, so the read flag is untouched); the message, its blob and the new
  high-water mark commit in one SQLite transaction; a Message-ID already stored is never stored again. If UIDVALIDITY
  changes the folder is rescanned from UID 1 and Message-ID dedupe keeps the result exactly-once.

Assumptions NOT established offline (verify at the live gate): the provider keeps a client-supplied Message-ID, and it files
SMTP submissions into the Sent folder by itself (true for Gmail; a generic server that does not cannot be reconciled).
Credentials are read from the account file only, never logged, never put in an exception message.
"""
from __future__ import annotations

import asyncio
import email
import email.policy
import email.utils
import imaplib
import json
import logging
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import stat
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.proc import hard_kill
from amber_connectors_sdk.tools import ToolFailure

log = logging.getLogger("amber.email.live")
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
_KNOWN_KEYS = {"host", "imap_host", "smtp_host", "imap_port", "smtp_port", "user", "password", "from_addr", "ca_file",
               "sent_folder", "inbox_folder", "timeout"}
_SENT_FALLBACKS = ("[Gmail]/Sent Mail", "Sent", "Sent Items", "Sent Messages", "INBOX.Sent")
JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS sends (
  idem_key     TEXT PRIMARY KEY,
  message_id   TEXT NOT NULL UNIQUE,
  thread_id    TEXT NOT NULL,
  state        TEXT NOT NULL CHECK (state IN ('PREPARED','SUBMITTING','SENT','DRAFTED')),
  to_addrs     TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  submitted_at TEXT,
  accepted_at  TEXT,
  evidence     TEXT
);
CREATE TABLE IF NOT EXISTS inbound (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id      TEXT NOT NULL UNIQUE,
  folder          TEXT NOT NULL,
  uidvalidity     INTEGER NOT NULL,
  uid             INTEGER NOT NULL,
  thread_id       TEXT NOT NULL,
  in_reply_to     TEXT,
  from_addr       TEXT NOT NULL,
  subject         TEXT NOT NULL,
  received_at     TEXT NOT NULL,
  eml_artifact_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hwm (
  folder      TEXT PRIMARY KEY,
  uidvalidity INTEGER NOT NULL,
  last_uid    INTEGER NOT NULL
);
"""


class AccountFileError(ValueError):
    """The account file is unusable. The message names a line number or key, never a value."""


class MailAuthError(Exception):
    """Login was refused. Deliberately carries no server text (a server may echo what it was sent)."""


@dataclass(frozen=True)
class LiveAccount:
    user: str
    password: str = field(repr=False)
    imap_host: str
    smtp_host: str
    imap_port: int = 993
    smtp_port: int = 465
    from_addr: str = ""
    ca_file: str | None = None
    sent_folder: str | None = None
    inbox_folder: str = "INBOX"
    timeout: float = 30.0

    @classmethod
    def from_file(cls, path: str | Path) -> LiveAccount:
        p = Path(path)
        try:
            text = p.read_text()
        except OSError as e:
            raise AccountFileError(f"cannot read account file {p.name}: {type(e).__name__}") from None
        if p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            log.warning("account file %s is readable by group/other; chmod 600 it", p.name)
        kv: dict[str, str] = {}
        for n, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise AccountFileError(f"{p.name}:{n}: expected key=value")
            k, _, v = line.partition("=")
            k = k.strip().lower()
            if k == "port":
                raise AccountFileError(f"{p.name}:{n}: 'port' is ambiguous (IMAP and SMTP use different ports); use "
                                       "imap_port= (default 993) and smtp_port= (default 465)")
            if k not in _KNOWN_KEYS:
                raise AccountFileError(f"{p.name}:{n}: unknown key {k!r} (allowed: {sorted(_KNOWN_KEYS)})")
            kv[k] = v.strip()
        for req in ("user", "password"):
            if not kv.get(req):
                raise AccountFileError(f"{p.name}: missing required key {req!r}")
        ih, sh = kv.get("imap_host") or kv.get("host"), kv.get("smtp_host") or kv.get("host")
        if not ih or not sh:
            raise AccountFileError(f"{p.name}: set host=, or both imap_host= and smtp_host=")
        try:
            return cls(user=kv["user"], password=kv["password"], imap_host=ih, smtp_host=sh,
                       imap_port=int(kv.get("imap_port", 993)), smtp_port=int(kv.get("smtp_port", 465)),
                       from_addr=kv.get("from_addr") or kv["user"], ca_file=kv.get("ca_file") or None,
                       sent_folder=kv.get("sent_folder") or None, inbox_folder=kv.get("inbox_folder", "INBOX"),
                       timeout=float(kv.get("timeout", 30)))
        except ValueError:
            raise AccountFileError(f"{p.name}: imap_port/smtp_port/timeout must be numbers") from None

    def tls_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.ca_file)  # verification + hostname check stay ON
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def domain(self) -> str:
        return self.from_addr.rpartition("@")[2] or "amber.invalid"


def message_id_for(key: str, domain: str) -> str:
    return f"<amber-{key[:32]}@{domain}>"


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> str:
    return _iso(datetime.now(UTC))


class _Smtp(smtplib.SMTP_SSL):
    """Calls ``before_data`` immediately before the DATA command leaves (the write-ahead point)."""

    before_data: Callable[[], None] | None = None

    def data(self, msg: Any) -> tuple[int, bytes]:
        if self.before_data:
            self.before_data()
        return super().data(msg)


class LiveMailbox:
    def __init__(self, account: LiveAccount, journal_path: str | Path, *, blobs: BlobStore,
                 chaos_file: str | Path | None = None) -> None:
        self.acct, self.blobs = account, blobs
        self.journal_path = Path(journal_path)
        self.chaos_file = Path(chaos_file) if chaos_file else None
        self._lock = threading.Lock()
        self._send_lock = asyncio.Lock()
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._db()) as c:
            c.executescript(JOURNAL_DDL)

    def close(self) -> None:
        return None

    # ------------------------------------------------------------------------------------------------ plumbing
    def _db(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.journal_path, isolation_level=None, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA busy_timeout=10000")
        return c

    def _chaos_take(self, name: str) -> bool:
        """Consume one unit of ``name`` from the chaos file BEFORE acting on it, so a restart does not repeat it."""
        if self.chaos_file is None or not self.chaos_file.is_file():
            return False
        try:
            plan = json.loads(self.chaos_file.read_text())
        except ValueError:
            return False
        n = int(plan.get(name, 0))
        if n <= 0:
            return False
        self.chaos_file.write_text(json.dumps({**plan, name: n - 1}))
        return True

    def _imap(self) -> imaplib.IMAP4_SSL:
        a = self.acct
        try:
            im = imaplib.IMAP4_SSL(a.imap_host, a.imap_port, ssl_context=a.tls_context(), timeout=a.timeout)
        except (OSError, ssl.SSLError, imaplib.IMAP4.error) as e:
            raise ConnectionError(f"IMAP connect/TLS failed ({type(e).__name__})") from None
        try:
            im.login(a.user, a.password)
        except imaplib.IMAP4.error:
            try:
                im.shutdown()
            except Exception:  # noqa: BLE001
                pass
            raise MailAuthError("IMAP login refused") from None
        return im

    def _sent_folder(self, im: imaplib.IMAP4_SSL) -> str:
        if self.acct.sent_folder:
            return self.acct.sent_folder
        typ, data = im.list()
        names: list[tuple[str, str]] = []
        for raw in data if typ == "OK" else []:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            m = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', line)
            if not m:
                continue
            name = m["name"].strip()
            if name.startswith('"') and name.endswith('"'):
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            names.append((m["flags"], name))
        for flags, name in names:
            if r"\sent" in flags.lower():
                return name
        have = {n for _, n in names}
        for cand in _SENT_FALLBACKS:
            if cand in have:
                return cand
        raise LookupError("no Sent folder found (no \\Sent special-use flag); set sent_folder= in the account file")

    # ------------------------------------------------------------------------------------------------ reconcile probe
    def probe_sent(self, key: str, message_id: str) -> dict[str, Any] | None:
        """Positive evidence the message is in the Sent folder, else ``None`` (= no proof either way). Errors raise."""
        im = self._imap()
        try:
            folder = self._sent_folder(im)
            typ, _ = im.select(_q(folder), readonly=True)
            if typ != "OK":
                raise ConnectionError("cannot open the Sent folder")
            for via, field_, value in (("message-id", "Message-ID", message_id), ("x-amber-key", "X-Amber-Key", key)):
                typ, data = im.uid("SEARCH", "HEADER", field_, _q(value))
                if typ != "OK":
                    raise ConnectionError(f"Sent search ({via}) failed")
                for uid in (data[0] or b"").split():
                    typ, parts = im.uid("FETCH", uid.decode(), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID X-AMBER-KEY)])")
                    if typ != "OK":
                        raise ConnectionError("Sent header fetch failed")
                    raw = b"".join(p[1] for p in parts if isinstance(p, tuple))
                    hdr = email.message_from_bytes(raw)
                    if (hdr.get("Message-ID", "").strip() == message_id) or (hdr.get("X-Amber-Key", "").strip() == key):
                        return {"folder": folder, "uid": int(uid), "via": via}
            return None
        finally:
            try:
                im.logout()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------------------------------------ send
    def _build(self, a: dict[str, Any], mid: str) -> EmailMessage:
        m = EmailMessage(policy=email.policy.SMTP)
        m["From"], m["To"], m["Subject"] = self.acct.from_addr, ", ".join(a["to_addrs"]), a["subject"]
        m["Message-ID"] = mid
        m["Date"] = email.utils.format_datetime(datetime.now(UTC))
        m["X-Amber-Key"] = a["idempotency_key"]
        if a.get("in_reply_to"):
            m["In-Reply-To"] = a["in_reply_to"]
            m["References"] = a["in_reply_to"]
        m.set_content(a["body_text"])
        for i, aid in enumerate(a.get("attachment_artifact_ids") or [], 1):
            data = self.blobs.get(aid)
            pdf = data[:5] == b"%PDF-"
            m.add_attachment(data, maintype="application", subtype="pdf" if pdf else "octet-stream",
                             filename=f"attachment-{i}-{aid[7:15]}.{'pdf' if pdf else 'bin'}")
        return m

    def _set(self, key: str, state: str, **cols: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in ("state", *cols))
        with closing(self._db()) as c:
            c.execute(f"UPDATE sends SET {sets} WHERE idem_key=?", (state, *cols.values(), key))

    def _row(self, key: str) -> sqlite3.Row | None:
        with closing(self._db()) as c:
            return c.execute("SELECT * FROM sends WHERE idem_key=?", (key,)).fetchone()

    def _smtp_send(self, key: str, msg: EmailMessage) -> None:
        """Blocking. Raises a classified ToolFailure; returns only after the server answered 250 to DATA."""
        a = self.acct
        try:
            s = _Smtp(a.smtp_host, a.smtp_port, timeout=a.timeout, context=a.tls_context())
        except (OSError, ssl.SSLError, smtplib.SMTPException) as e:
            raise ToolFailure("UPSTREAM_ERROR", f"SMTP connect/TLS failed ({type(e).__name__}); nothing was sent",
                              retryable=True) from None

        def mark_submitting() -> None:
            self._set(key, "SUBMITTING", submitted_at=_now())
        s.before_data = mark_submitting
        accepted = False
        try:
            try:
                s.login(a.user, a.password)
                s.send_message(msg, from_addr=a.from_addr, to_addrs=[x.strip() for x in str(msg["To"]).split(",")])
                accepted = True
            except smtplib.SMTPAuthenticationError:
                raise ToolFailure("UPSTREAM_ERROR", "SMTP login refused; nothing was sent") from None
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPHeloError,
                    smtplib.SMTPNotSupportedError) as e:
                raise ToolFailure("UPSTREAM_ERROR", f"SMTP refused the envelope ({type(e).__name__}); nothing was sent") from None
            except smtplib.SMTPDataError as e:
                self._set(key, "PREPARED")  # the server answered DATA with a refusal: definitively not accepted
                raise ToolFailure("UPSTREAM_ERROR", f"SMTP refused the message body ({e.smtp_code}); nothing was sent",
                                  retryable=400 <= e.smtp_code < 500) from None
            except (OSError, smtplib.SMTPException) as e:
                row = self._row(key)
                if row is not None and row["state"] == "SUBMITTING":
                    raise ToolFailure("UPSTREAM_ERROR", f"SEND_OUTCOME_UNKNOWN: connection failed after DATA started "
                                                        f"({type(e).__name__}); not resent, reconcile via the Sent folder",
                                      retryable=True) from None
                raise ToolFailure("UPSTREAM_ERROR", f"SMTP failed before DATA ({type(e).__name__}); nothing was sent",
                                  retryable=True) from None
        finally:
            try:
                s.quit() if accepted else s.close()
            except (OSError, smtplib.SMTPException):
                pass  # a QUIT failure after the 250 changes nothing; the journal is the record

    async def send_email(self, a: dict[str, Any]) -> dict[str, Any]:
        key = a["idempotency_key"]
        mid = message_id_for(key, self.acct.domain())
        async with self._send_lock:
            if self._chaos_take("fail_next"):
                raise ToolFailure("UPSTREAM_ERROR", "mail provider unavailable (503, injected); retry with the same "
                                                    "idempotency_key", retryable=True)
            row = await asyncio.to_thread(self._row, key)
            if row is not None:
                st = row["state"]
                if st == "SENT":
                    return {"message_id": row["message_id"], "thread_id": row["thread_id"], "status": "ALREADY_SENT"}
                if st == "DRAFTED" and a["mode"] == "DRAFT":
                    return {"message_id": row["message_id"], "thread_id": row["thread_id"], "status": "DRAFTED"}
                if st == "SUBMITTING":
                    return await self._resolve_submitting(row)
                # PREPARED (never reached DATA) and DRAFTED+COMMIT are provably unsent: safe to send below.
            tid = a.get("thread_id") or (row["thread_id"] if row else mid)
            if row is None:
                def ins() -> None:
                    with closing(self._db()) as c:
                        c.execute("INSERT INTO sends(idem_key, message_id, thread_id, state, to_addrs, created_at)"
                                  " VALUES (?,?,?,?,?,?)", (key, mid, tid, "DRAFTED" if a["mode"] == "DRAFT" else "PREPARED",
                                                            json.dumps(a["to_addrs"]), _now()))
                await asyncio.to_thread(ins)
                if a["mode"] == "DRAFT":
                    return {"message_id": mid, "thread_id": tid, "status": "DRAFTED"}
            else:
                await asyncio.to_thread(self._set, key, "PREPARED")
            msg = await asyncio.to_thread(self._build, a, mid)
            await asyncio.to_thread(self._smtp_send, key, msg)
            if self._chaos_take("kill_after_smtp_accept"):
                hard_kill(os.getpid())  # the server said 250 and the journal still says SUBMITTING: the crash window
            await asyncio.to_thread(self._set, key, "SENT", accepted_at=_now(), evidence="smtp_accept")
            return {"message_id": mid, "thread_id": tid, "status": "SENT"}

    async def _resolve_submitting(self, row: sqlite3.Row) -> dict[str, Any]:
        """A previous attempt crossed the DATA line and never recorded the answer. Positive evidence or no resend."""
        key = row["idem_key"]
        try:
            hit = await asyncio.to_thread(self.probe_sent, key, row["message_id"])
        except (OSError, ConnectionError, MailAuthError, LookupError, imaplib.IMAP4.error, ssl.SSLError) as e:
            raise ToolFailure("UPSTREAM_ERROR", f"SEND_OUTCOME_UNKNOWN: Sent-folder probe failed ({type(e).__name__}); "
                                                "not resent", retryable=True) from None
        if hit is None:
            raise ToolFailure("UPSTREAM_ERROR", "SEND_OUTCOME_UNKNOWN: the earlier attempt reached SMTP DATA but the Sent "
                                                "folder shows no copy yet; NOT resent (an empty search is not proof of "
                                                "non-delivery)", retryable=True)
        await asyncio.to_thread(self._set, key, "SENT", accepted_at=_now(), evidence="imap_sent_search:" + json.dumps(hit))
        return {"message_id": row["message_id"], "thread_id": row["thread_id"], "status": "ALREADY_SENT"}

    async def lookup_send(self, key: str) -> dict[str, Any]:
        row = await asyncio.to_thread(self._row, key)
        if row is None or row["state"] == "PREPARED":
            return {"found": False}
        if row["state"] == "SENT":
            return {"found": True, "message_id": row["message_id"], "status": "SENT"}
        if row["state"] == "DRAFTED":
            return {"found": True, "message_id": row["message_id"], "status": "DRAFTED"}
        try:
            hit = await asyncio.to_thread(self.probe_sent, key, row["message_id"])
        except (OSError, ConnectionError, MailAuthError, LookupError, imaplib.IMAP4.error, ssl.SSLError) as e:
            raise ToolFailure("UPSTREAM_ERROR", f"reconcile probe inconclusive ({type(e).__name__}); the send stays "
                                                "unknown, not resent", retryable=True) from None
        if hit is None:
            return {"found": False}  # no proof; send_email still refuses to resend a SUBMITTING row
        await asyncio.to_thread(self._set, key, "SENT", accepted_at=_now(), evidence="imap_sent_search:" + json.dumps(hit))
        return {"found": True, "message_id": row["message_id"], "status": "SENT"}

    # ------------------------------------------------------------------------------------------------ inbound
    def poll_inbound(self) -> dict[str, int]:
        """One INBOX pass. Returns counters (fetched/stored/duplicates/hwm) for reports and tests."""
        with self._lock:
            a = self.acct
            im = self._imap()
            try:
                typ, _ = im.select(_q(a.inbox_folder), readonly=True)
                if typ != "OK":
                    raise ConnectionError("cannot open the inbox folder")
                uv = int(im.response("UIDVALIDITY")[1][0])
                with closing(self._db()) as c:
                    h = c.execute("SELECT uidvalidity, last_uid FROM hwm WHERE folder=?", (a.inbox_folder,)).fetchone()
                last = h["last_uid"] if h and h["uidvalidity"] == uv else 0
                rescanned = bool(h and h["uidvalidity"] != uv)
                typ, data = im.uid("SEARCH", "UID", f"{last + 1}:*")
                if typ != "OK":
                    raise ConnectionError("inbox UID search failed")
                uids = sorted(u for u in map(int, (data[0] or b"").split()) if u > last)  # n:* echoes the last msg
                stats = {"fetched": 0, "stored": 0, "duplicates": 0, "own_outbound": 0, "rescanned": int(rescanned),
                         "uidvalidity": uv}
                for uid in uids:
                    typ, parts = im.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[])")
                    if typ != "OK":
                        raise ConnectionError("inbox fetch failed")
                    tup = next(p for p in parts if isinstance(p, tuple))
                    raw = tup[1]
                    stats["fetched"] += 1
                    stats[self._store_inbound(a.inbox_folder, uv, uid, raw, tup[0])] += 1
                with closing(self._db()) as c:
                    row = c.execute("SELECT last_uid FROM hwm WHERE folder=?", (a.inbox_folder,)).fetchone()
                stats["hwm"] = row["last_uid"] if row else 0
                if not uids and (h is None or rescanned):
                    with closing(self._db()) as c:
                        c.execute("INSERT INTO hwm(folder, uidvalidity, last_uid) VALUES (?,?,0) ON CONFLICT(folder) DO UPDATE"
                                  " SET uidvalidity=excluded.uidvalidity, last_uid=0", (a.inbox_folder, uv))
                return stats
            finally:
                try:
                    im.logout()
                except Exception:  # noqa: BLE001
                    pass

    def _store_inbound(self, folder: str, uv: int, uid: int, raw: bytes, fetch_head: bytes) -> str:
        """Store one INBOX message; returns ``stored``, ``duplicates`` or ``own_outbound``.

        ``own_outbound``: the message is a copy of something Amber itself sent (its Message-ID, or its ``X-Amber-Key``, is
        in the ``sends`` journal). That happens whenever a recipient is the agent mailbox itself, e.g. a plus-address of
        the same account (``agent+vendor@...``): the provider delivers Amber's own RFQ back into this INBOX. Such a copy is
        not inbound mail and must never be listed (it would sit on the RFQ thread, since an RFQ's thread_id is its own
        Message-ID, and look like a vendor message). Keyed on Amber's journal, NOT on the From address: a genuine reply
        can legitimately arrive From the agent's own address (a single-account test, a forward, a shared mailbox).
        The UID high-water mark still advances past it."""
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        mid = (msg.get("Message-ID") or "").strip() or f"<imap-{uv}-{uid}@amber.local>"
        amber_key = (msg.get("X-Amber-Key") or "").strip()
        irt = (msg.get("In-Reply-To") or "").strip() or None
        subject = str(msg.get("Subject") or "")
        from_addr = str(msg.get("From") or "")
        t = imaplib.Internaldate2tuple(fetch_head)
        received = _iso(datetime.fromtimestamp(time.mktime(t), UTC)) if t else _now()
        with closing(self._db()) as c:
            own = (c.execute("SELECT 1 FROM sends WHERE message_id=?", (mid,)).fetchone()
                   or (amber_key and c.execute("SELECT 1 FROM sends WHERE idem_key=?", (amber_key,)).fetchone()))
        aid = None if own else self.blobs.put_bytes(raw)[0]
        with closing(self._db()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                dup = c.execute("SELECT 1 FROM inbound WHERE message_id=?", (mid,)).fetchone()
                if not dup and not own:
                    parent = None
                    if irt:
                        parent = (c.execute("SELECT thread_id FROM sends WHERE message_id=?", (irt,)).fetchone()
                                  or c.execute("SELECT thread_id FROM inbound WHERE message_id=?", (irt,)).fetchone())
                    tid = parent["thread_id"] if parent else (irt or mid)
                    c.execute("INSERT INTO inbound(message_id, folder, uidvalidity, uid, thread_id, in_reply_to, from_addr,"
                              " subject, received_at, eml_artifact_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (mid, folder, uv, uid, tid, irt, from_addr, subject, received, aid))
                c.execute("INSERT INTO hwm(folder, uidvalidity, last_uid) VALUES (?,?,?) ON CONFLICT(folder) DO UPDATE SET"
                          " uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid", (folder, uv, uid))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return "own_outbound" if own else ("duplicates" if dup else "stored")

    async def list_inbound(self, since_cursor: str | None, thread_id: str | None, limit: int | None) -> dict[str, Any]:
        after = 0
        if since_cursor is not None:
            if not since_cursor.isdigit():
                raise ToolFailure("INVALID_INPUT", f"since_cursor {since_cursor!r} is not a cursor from list_inbound")
            after = int(since_cursor)
        lim = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
        try:
            await asyncio.to_thread(self.poll_inbound)
        except (OSError, ConnectionError, MailAuthError, imaplib.IMAP4.error, ssl.SSLError, socket.timeout) as e:
            raise ToolFailure("UPSTREAM_ERROR", f"inbox poll failed ({type(e).__name__}); retry", retryable=True) from None

        def read() -> dict[str, Any]:
            sql, params = "SELECT * FROM inbound WHERE seq>?", [after]
            if thread_id:
                sql += " AND thread_id=?"
                params.append(thread_id)
            with closing(self._db()) as c:
                rows = c.execute(sql + " ORDER BY seq LIMIT ?", (*params, lim)).fetchall()
            msgs = [{"message_id": r["message_id"], "thread_id": r["thread_id"], "in_reply_to": r["in_reply_to"],
                     "from_addr": r["from_addr"], "subject": r["subject"], "received_at": r["received_at"],
                     "eml_artifact_id": r["eml_artifact_id"]} for r in rows]
            return {"messages": msgs, "next_cursor": str(rows[-1]["seq"]) if rows else since_cursor}
        return await asyncio.to_thread(read)
