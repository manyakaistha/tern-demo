"""Live-mail path against a REAL local TLS SMTP/IMAP server (``scripts/live_mail_sim.py``; loopback ports 19900-19999).

Nothing here contacts a real mail server. The sim is not a mock of Amber's code: ``mcp_email.live`` talks to it with stdlib
``smtplib``/``imaplib`` over real sockets with certificate verification ON, and the server independently counts SMTP DATA
transactions, which is the witness for "nothing was sent twice".

* ``test_cli_dry_run_end_to_end`` runs the shipped command (``scripts/verify_live_mail.py --dry-run``): a real ``mcp_email``
  subprocess, a real SIGKILL after the SMTP accept, restart, Sent-folder reconcile, vendor reply, exactly-once inbound.
* the other tests attack the individual guarantees (crash window, definite-failure resend, TLS, auth, UID high-water mark,
  UIDVALIDITY change, PEEK, recipient guard) so a regression cannot hide behind the happy path.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import smtplib
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from amber_connectors_sdk.blobs import BlobStore  # noqa: E402
from amber_connectors_sdk.proc import HARD_KILL_RETURNCODE  # noqa: E402
from amber_connectors_sdk.tools import ToolFailure  # noqa: E402
from live_mail_sim import INBOX, SENT, SimMailServer, raw_message  # noqa: E402
from mcp_email.live import AccountFileError, LiveAccount, LiveMailbox, MailAuthError, message_id_for  # noqa: E402
from mcp_email.store import EmailStore  # noqa: E402
from mcp_erp.seed import seed_database  # noqa: E402

KEY = "ab" * 32
A_USER, B_USER = "agent@amber-agent.invalid", "quotes@meridian-vendor.invalid"
A_PW, B_PW = "pw-agent-unit-test-secret", "pw-vendor-unit-test-secret"


@pytest.fixture
def sim():
    with SimMailServer({A_USER: A_PW, B_USER: B_PW}) as s:
        yield s


def account(sim: SimMailServer, user: str, tmp: Path) -> LiveAccount:
    return LiveAccount.from_file(sim.write_account_file(user, tmp / f"{user.split('@')[0]}.acct"))


def mailbox(sim: SimMailServer, tmp: Path, user: str = A_USER, **chaos) -> LiveMailbox:
    cf = None
    if chaos:
        cf = tmp / "chaos.json"
        cf.write_text(json.dumps(chaos))
    return LiveMailbox(account(sim, user, tmp), tmp / "j.live.db", blobs=BlobStore(tmp / "blobs"), chaos_file=cf)


def args(key: str = KEY, to: str = B_USER, mode: str = "COMMIT") -> dict:
    return {"idempotency_key": key, "to_addrs": [to], "subject": "RFQ", "body_text": "SYNTHETIC RFQ", "mode": mode}


def run(coro):
    return asyncio.run(coro)


def state(tmp: Path, key: str = KEY) -> tuple[str, str | None]:
    with closing(sqlite3.connect(tmp / "j.live.db")) as c:
        return c.execute("SELECT state, evidence FROM sends WHERE idem_key=?", (key,)).fetchone()


# ======================================================================================= the shipped command, end to end
def test_cli_dry_run_end_to_end(tmp_path: Path):
    out = tmp_path / "out"
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_live_mail.py"), "--dry-run", "--out-dir", str(out)],
                       capture_output=True, text=True, timeout=240, cwd=ROOT)
    assert p.returncode == 0, p.stdout + p.stderr
    rep = json.loads((out / "live_mail_report.json").read_text())
    assert rep["verdict"] == "PASS"
    by = {c["id"]: c for c in rep["checks"]}
    assert len(by) == 15 and all(c["ok"] for c in by.values()), {k: v["detail"] for k, v in by.items() if not v["ok"]}
    # the numbers the task cares about
    assert rep["counts"]["b_inbox_copies"] == 1 and rep["counts"]["a_sent_copies"] == 1
    assert rep["counts"]["inbound_reply_poll1"] == 1 and rep["counts"]["inbound_reply_poll2"] == 1
    assert rep["counts"]["inbound_reply_after_restart"] == 1
    # non-vacuous crash: the server really died by SIGKILL and the journal really did not say SENT when it restarted
    assert by["C05"]["data"]["returncode"] == HARD_KILL_RETURNCODE and "SUBMITTING" in by["C06"]["detail"]
    assert by["C07"]["data"]["evidence"].startswith("imap_sent_search:") and by["C07"]["data"]["replay_status"] == "ALREADY_SENT"
    md = (out / "live_mail_report.md").read_text()
    assert "PASS" in md and "| C07 |" in md
    # the generated dry-run account files hold the passwords; none of them may appear in any output of the run
    pws = [ln.split("=", 1)[1] for f in out.glob("account_*.dryrun") for ln in f.read_text().splitlines() if ln.startswith("password=")]
    assert len(pws) == 2
    for blob in (p.stdout, p.stderr, md, json.dumps(rep), *(f.read_text(errors="replace") for f in (out / "state").glob("*.log"))):
        assert not any(pw in blob for pw in pws)


# ======================================================================================= crash window
def test_submitting_row_is_never_resent_without_sent_folder_evidence(sim: SimMailServer, tmp_path: Path):
    sim.auto_file_sent = False  # the provider does NOT file a Sent copy: no evidence can exist
    mb = mailbox(sim, tmp_path)
    r = run(mb.send_email(args()))
    assert r["status"] == "SENT" and len(sim.data_transactions) == 1
    mid = r["message_id"]
    assert mid == message_id_for(KEY, "amber-agent.invalid")
    # mimic the crash window: accepted by the provider, journal never advanced past SUBMITTING
    with closing(sqlite3.connect(tmp_path / "j.live.db")) as c:
        c.execute("UPDATE sends SET state='SUBMITTING', accepted_at=NULL, evidence=NULL WHERE idem_key=?", (KEY,))
        c.commit()
    with pytest.raises(ToolFailure) as e:
        run(mb.send_email(args()))
    assert "SEND_OUTCOME_UNKNOWN" in e.value.message and e.value.retryable
    assert run(mb.lookup_send(KEY)) == {"found": False}
    assert len(sim.data_transactions) == 1, "an empty Sent search must never trigger a resend"
    assert state(tmp_path) == ("SUBMITTING", None)
    # positive evidence appears (a Sent copy carrying the Message-ID) -> recorded, still no resend
    sim.inject(A_USER, raw_message(frm=A_USER, to=B_USER, subject="RFQ", body="x", message_id=mid), SENT)
    assert run(mb.lookup_send(KEY)) == {"found": True, "message_id": mid, "status": "SENT"}
    st, ev = state(tmp_path)
    assert st == "SENT" and ev.startswith("imap_sent_search:") and '"via": "message-id"' in ev
    assert run(mb.send_email(args()))["status"] == "ALREADY_SENT"
    assert len(sim.data_transactions) == 1


def test_sent_probe_also_matches_x_amber_key_when_provider_rewrote_message_id(sim: SimMailServer, tmp_path: Path):
    sim.auto_file_sent = False
    mb = mailbox(sim, tmp_path)
    run(mb.send_email(args()))
    with closing(sqlite3.connect(tmp_path / "j.live.db")) as c:
        c.execute("UPDATE sends SET state='SUBMITTING', evidence=NULL WHERE idem_key=?", (KEY,))
        c.commit()
    rewritten = raw_message(frm=A_USER, to=B_USER, subject="RFQ", body="x", message_id="<rewritten-by-provider@mail.example>")
    sim.inject(A_USER, b"X-Amber-Key: " + KEY.encode() + b"\r\n" + rewritten, SENT)
    assert run(mb.lookup_send(KEY))["found"] is True
    assert '"via": "x-amber-key"' in state(tmp_path)[1]


def test_probe_that_cannot_run_is_inconclusive_not_negative(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    run(mb.send_email(args()))
    with closing(sqlite3.connect(tmp_path / "j.live.db")) as c:
        c.execute("UPDATE sends SET state='SUBMITTING', evidence=NULL WHERE idem_key=?", (KEY,))
        c.commit()
    mb.acct = dataclasses.replace(mb.acct, imap_port=1)  # nothing listens: the probe itself fails
    with pytest.raises(ToolFailure) as e:
        run(mb.lookup_send(KEY))
    assert e.value.retryable and "inconclusive" in e.value.message
    with pytest.raises(ToolFailure):
        run(mb.send_email(args()))
    assert len(sim.data_transactions) == 1


# ======================================================================================= definite failures are safe to retry
def test_connect_failure_leaves_prepared_and_a_retry_sends_exactly_once(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    good = mb.acct
    mb.acct = dataclasses.replace(good, smtp_port=1)
    with pytest.raises(ToolFailure) as e:
        run(mb.send_email(args()))
    assert e.value.retryable and "nothing was sent" in e.value.message
    assert state(tmp_path) == ("PREPARED", None) and len(sim.data_transactions) == 0
    mb.acct = good
    assert run(mb.send_email(args()))["status"] == "SENT"
    assert len(sim.data_transactions) == 1 and state(tmp_path)[0] == "SENT"


def test_wrong_password_is_refused_and_never_echoed(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    mb.acct = dataclasses.replace(mb.acct, password="definitely-not-" + A_PW)
    with pytest.raises(ToolFailure) as e:
        run(mb.send_email(args()))
    assert "refused" in e.value.message and mb.acct.password not in e.value.message and A_PW not in e.value.message
    assert len(sim.data_transactions) == 0 and state(tmp_path)[0] == "PREPARED"
    with pytest.raises(MailAuthError) as ie:
        mb._imap()
    assert mb.acct.password not in str(ie.value)


def test_tls_certificate_is_verified_no_plaintext_fallback(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    mb.acct = dataclasses.replace(mb.acct, ca_file=None)  # the self-signed sim CA is no longer trusted
    with pytest.raises(ToolFailure) as e:
        run(mb.send_email(args()))
    assert "TLS" in e.value.message and len(sim.data_transactions) == 0
    with pytest.raises(ConnectionError):
        mb._imap()
    assert sim.auth_failures == 0  # the handshake failed before any credentials were sent


# ======================================================================================= inbound
def test_uid_high_water_mark_dedupe_peek_and_uidvalidity_change(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    for i in range(1, 4):
        sim.inject(A_USER, raw_message(frm=B_USER, to=A_USER, subject=f"s{i}", body="b", message_id=f"<m{i}@v.invalid>"))
    s1 = mb.poll_inbound()
    assert (s1["fetched"], s1["stored"], s1["duplicates"], s1["hwm"]) == (3, 3, 0, 3)
    # the server's RFC 3501 quirk: "UID 4:*" on a 3-message box still answers the last message
    assert sim._search(sim.boxes[A_USER][INBOX], ["UID", "4:*"]) == [3]
    s2 = mb.poll_inbound()
    assert (s2["fetched"], s2["stored"]) == (0, 0), "client must filter uid > high-water mark itself"
    # same Message-ID delivered again under a NEW uid (provider redelivery): fetched but stored once
    sim.inject(A_USER, raw_message(frm=B_USER, to=A_USER, subject="s2", body="b", message_id="<m2@v.invalid>"))
    s3 = mb.poll_inbound()
    assert (s3["fetched"], s3["stored"], s3["duplicates"], s3["hwm"]) == (1, 0, 1, 4)
    # UIDVALIDITY change: every UID renumbered, folder rescanned from 1, still exactly-once by Message-ID
    sim.bump_uidvalidity(A_USER)
    s4 = mb.poll_inbound()
    assert s4["rescanned"] == 1 and s4["fetched"] == 4 and s4["stored"] == 0 and s4["duplicates"] == 4
    with closing(sqlite3.connect(tmp_path / "j.live.db")) as c:
        assert c.execute("SELECT count(*) FROM inbound").fetchone()[0] == 3
        assert c.execute("SELECT uidvalidity, last_uid FROM hwm").fetchone() == (2, 1003)
    assert all("\\Seen" not in m.flags for m in sim.boxes[A_USER][INBOX].msgs), "BODY.PEEK must not mark mail read"
    # a fresh process over the same journal does not re-ingest
    mb2 = LiveMailbox(mb.acct, tmp_path / "j.live.db", blobs=BlobStore(tmp_path / "blobs"))
    assert mb2.poll_inbound()["fetched"] == 0


def test_list_inbound_cursor_thread_correlation_and_bad_cursor(sim: SimMailServer, tmp_path: Path):
    mb = mailbox(sim, tmp_path)
    run(mb.send_email(args()))
    rfq = message_id_for(KEY, "amber-agent.invalid")
    sim.inject(A_USER, raw_message(frm=B_USER, to=A_USER, subject="RE", body="q", message_id="<r1@v.invalid>", in_reply_to=rfq))
    sim.inject(A_USER, raw_message(frm=B_USER, to=A_USER, subject="other", body="q", message_id="<r2@v.invalid>"))
    first = run(mb.list_inbound(None, None, None))
    assert [m["message_id"] for m in first["messages"]] == ["<r1@v.invalid>", "<r2@v.invalid>"]
    assert first["messages"][0]["thread_id"] == rfq and first["messages"][0]["in_reply_to"] == rfq
    assert first["messages"][1]["thread_id"] == "<r2@v.invalid>"
    assert run(mb.list_inbound(first["next_cursor"], None, None))["messages"] == []
    assert [m["message_id"] for m in run(mb.list_inbound(None, rfq, None))["messages"]] == ["<r1@v.invalid>"]
    with pytest.raises(ToolFailure) as e:
        run(mb.list_inbound("nope", None, None))
    assert e.value.code == "INVALID_INPUT"


# ======================================================================================= guard, drafts, account file
def test_store_keeps_recipient_guard_and_draft_does_not_touch_smtp(sim: SimMailServer, tmp_path: Path):
    erp = tmp_path / "erp.db"
    seed_database(erp)
    with closing(sqlite3.connect(erp)) as c:
        c.execute("UPDATE vendors SET rfq_email=? WHERE vendor_id='V-B'", (B_USER,))
        c.commit()
    store = EmailStore(tmp_path / "mail.db", blob_dir=tmp_path / "blobs", erp_db=erp, account=account(sim, A_USER, tmp_path))
    try:
        with pytest.raises(ToolFailure) as e:
            run(store.send_email(args(to="stranger@nowhere.invalid")))
        assert e.value.code == "INVALID_INPUT" and len(sim.data_transactions) == 0
        assert run(store.send_email(args(key="cd" * 32, mode="DRAFT")))["status"] == "DRAFTED"
        assert len(sim.data_transactions) == 0
        assert run(store.lookup_send("cd" * 32))["status"] == "DRAFTED"
        assert run(store.send_email(args(key="cd" * 32)))["status"] == "SENT"  # DRAFT -> COMMIT with the same key
        assert run(store.send_email(args(key="cd" * 32)))["status"] == "ALREADY_SENT"
        assert len(sim.data_transactions) == 1 and sim.data_transactions[0]["rcpts"] == [B_USER]
    finally:
        store.close()


def test_account_file_errors_never_contain_values(tmp_path: Path):
    f = tmp_path / "bad.acct"
    f.write_text("host=h\nuser=u\npassword=SuperSecretValue\nsurprise=SuperSecretValue\n")
    with pytest.raises(AccountFileError) as e:
        LiveAccount.from_file(f)
    assert "SuperSecretValue" not in str(e.value) and "surprise" in str(e.value)
    f.write_text("host=h\nuser=u\npassword=SuperSecretValue\n")
    acct = LiveAccount.from_file(f)
    assert "SuperSecretValue" not in repr(acct) and (acct.imap_port, acct.smtp_port) == (993, 465)
    f.write_text("host=h\nport=993\nuser=u\npassword=SuperSecretValue\n")
    with pytest.raises(AccountFileError) as e3:
        LiveAccount.from_file(f)
    assert "imap_port" in str(e3.value) and "SuperSecretValue" not in str(e3.value)
    f.write_text("user=u\npassword=SuperSecretValue\n")
    with pytest.raises(AccountFileError) as e2:
        LiveAccount.from_file(f)
    assert "SuperSecretValue" not in str(e2.value)


def test_cli_refuses_chaos_file_with_account_file_unless_explicitly_allowed(tmp_path: Path):
    acct = tmp_path / "a.acct"
    acct.write_text("host=127.0.0.1\nuser=u@x.invalid\npassword=never-used-pw\n")
    base = [sys.executable, "-m", "mcp_email", "serve", "--db", str(tmp_path / "m.db"), "--account-file", str(acct),
            "--chaos-file", str(tmp_path / "c.json"), "--port", "19999"]
    p = subprocess.run(base, capture_output=True, text=True, timeout=60)
    assert p.returncode != 0 and "refusing --chaos-file" in p.stderr and "never-used-pw" not in p.stderr + p.stdout


# ======================================================================================= single mailbox (one account)
def test_cli_dry_run_single_mailbox_end_to_end(tmp_path: Path):
    """``--dry-run --single``: ONE account plays Amber and the vendor (plus-address). The sim rewrites the vendor reply's
    From to the base address (the harder case), the INBOX already holds 3 unrelated messages, and Amber's own RFQ copy
    lands in the same INBOX. Every check must still pass on its own evidence."""
    out = tmp_path / "out"
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_live_mail.py"), "--dry-run", "--single",
                        "--out-dir", str(out)], capture_output=True, text=True, timeout=240, cwd=ROOT)
    assert p.returncode == 0, p.stdout + p.stderr
    rep = json.loads((out / "live_mail_report.json").read_text())
    by = {c["id"]: c for c in rep["checks"]}
    assert rep["verdict"] == "PASS" and len(by) == 15 and all(c["ok"] for c in by.values())
    assert by["C01"]["data"]["mode"] == "single" and rep["ids"]["mailbox_mode"] == "single"
    vendor = rep["ids"]["vendor_address"]
    assert vendor.startswith("agent+vendor-" + rep["ids"]["run_id"] + "@")
    # guard: the exact registered plus-address only; base address and another tag of the same mailbox are refused
    assert set(by["C04"]["data"]["refused"].values()) == {"INVALID_INPUT"} and len(by["C04"]["data"]["refused"]) == 3
    assert rep["counts"]["b_inbox_copies"] == 1 and rep["counts"]["a_sent_copies"] == 1
    # the reply arrived From the base address (rewritten) and was still recognised via In-Reply-To
    assert rep["counts"]["reply_from_as_received"] == "agent@amber-agent.invalid"
    assert rep["counts"]["inbound_reply_poll1"] == 1 and rep["counts"]["inbound_total_messages_in_A"] == 1
    assert rep["counts"]["inbound_on_rfq_thread"] == 1 and rep["counts"]["inbound_rows_for_own_rfq"] == 0
    assert rep["counts"]["inbound_rows_from_before_run"] == 0 and rep["counts"]["unrelated_arrivals_during_run"] == 0
    # non-vacuous: the poll really passed over Amber's own RFQ copy (hwm beyond its UID), and pre-existing mail was skipped
    assert rep["ids"]["inbox_hwm_seed"]["last_uid"] == 3 and by["C08"]["data"]["rfq_inbox_uid"] == 4
    assert by["C05"]["data"]["returncode"] == HARD_KILL_RETURNCODE
    pws = [ln.split("=", 1)[1] for ln in (out / "account_single.dryrun").read_text().splitlines() if ln.startswith("password=")]
    assert len(pws) == 1
    for blob in (p.stdout, p.stderr, json.dumps(rep), *(f.read_text(errors="replace") for f in (out / "state").glob("*.log"))):
        assert pws[0] not in blob


@pytest.mark.parametrize("rewrite_from", [False, True])
def test_own_outbound_copy_in_inbox_is_never_listed_as_inbound(tmp_path: Path, rewrite_from: bool):
    """Product guarantee (mcp_email.live): when Amber mails an address that lands in its own INBOX (a plus-address of the
    same account), that copy is Amber's outbound mail, not a vendor message. It must not be stored or put on the RFQ
    thread, while the vendor reply (From the plus-address, or rewritten to the base address) is."""
    vendor = "agent+vendor-x@amber-agent.invalid"
    with SimMailServer({A_USER: A_PW}, rewrite_from=rewrite_from) as s:
        mb = mailbox(s, tmp_path)
        r = run(mb.send_email(args(to=vendor)))
        assert r["status"] == "SENT" and s.count(A_USER, INBOX, key=KEY) == 1  # the copy really is in the shared INBOX
        reply = raw_message(frm=vendor, to=A_USER, subject="RE: RFQ", body="quote", message_id="<reply-x@vendor>",
                            in_reply_to=r["message_id"])
        acct = mb.acct  # the vendor side logs in with the SAME account and submits over real SMTP (through the From rewrite)
        with smtplib.SMTP_SSL(acct.smtp_host, acct.smtp_port, context=acct.tls_context(), timeout=15) as smtp:
            smtp.login(acct.user, acct.password)
            smtp.sendmail(acct.user, [A_USER], reply)
        stats = mb.poll_inbound()
        assert stats["fetched"] == 2 and stats["stored"] == 1 and stats["own_outbound"] == 1
        listed = run(mb.list_inbound(None, None, None))["messages"]
        assert [m["message_id"] for m in listed] == ["<reply-x@vendor>"]
        assert listed[0]["from_addr"] == (A_USER if rewrite_from else vendor)  # recognised either way, by In-Reply-To
        assert run(mb.list_inbound(None, r["thread_id"], None))["messages"][0]["in_reply_to"] == r["message_id"]
        assert mb.poll_inbound()["fetched"] == 0  # the high-water mark moved past the own copy too
