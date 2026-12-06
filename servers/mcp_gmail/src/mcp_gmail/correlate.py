"""Deterministic reply correlation. Never guesses: anything not provably one job goes to quarantine (or the early buffer).

Mirrors the reply-routing semantics of ``amber_harness.submittal_replies.correlate`` / ``core.submit_external_event``:
a reply is tied to a message WE sent through ``In-Reply-To``, the whole ``References`` chain, and the Gmail ``threadId``;
and (as in ``submittal_replies``) the sender must be one of that outbound message's recipients. On top of that:

* the ``From`` header alone is never trusted: the receiving server's ``Authentication-Results`` must show an aligned
  ``dkim=pass`` or ``spf=pass``, otherwise ``SPOOFED_SENDER``;
* the sender must be in the authorized vendor directory of the job's project;
* an optional ``X-Amber-Correlation`` header is an HMAC-signed job token; a forged one is rejected, a valid one that
  disagrees with the reference chain is ``AMBIGUOUS_JOB``;
* one candidate job in a different project than the mailbox is ``CROSS_PROJECT_MISMATCH``; several candidates are
  ``AMBIGUOUS_JOB``;
* a reply to something we do not (yet) know, from an authorized vendor, is an EARLY reply: buffered durably (``BUFFER``)
  and re-correlated when the outbound record appears, else quarantined when the buffer expires.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

MATCH, BUFFER, QUARANTINE = "MATCH", "BUFFER", "QUARANTINE"
# priority order: the first reason present is the primary one
REASONS = ("SPOOFED_SENDER", "FORGED_CORRELATION_HEADER", "CROSS_PROJECT_MISMATCH", "AMBIGUOUS_JOB",
           "UNKNOWN_SENDER", "UNRELATED_THREAD", "EARLY_REPLY_EXPIRED")


@dataclass(frozen=True)
class OutboundRecord:
    message_id: str          # RFC 5322 Message-ID of a message we sent
    job_id: str
    project_id: str
    to_addrs: tuple[str, ...]
    thread_id: str | None = None   # Gmail threadId of the sent copy


class Directory(Protocol):
    def outbound_by_message_id(self, message_id: str) -> OutboundRecord | None: ...
    def outbound_by_thread(self, thread_id: str) -> list[OutboundRecord]: ...
    def job_project(self, job_id: str) -> str | None: ...
    def job_recipients(self, job_id: str) -> set[str]: ...
    def is_authorized_vendor(self, project_id: str, address: str) -> bool: ...


@dataclass
class Inbound:
    mailbox_address: str
    mailbox_project_id: str
    from_addr: str
    message_id: str | None
    in_reply_to: str | None
    references: list[str]
    thread_id: str | None
    auth_results: list[str]
    correlation_header: str | None = None


@dataclass
class Decision:
    kind: str                      # MATCH | BUFFER | QUARANTINE
    reason: str                    # "OK" for MATCH
    job_id: str | None = None
    project_id: str | None = None
    reasons: list[str] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)


def sign_correlation(secret: bytes, job_id: str) -> str:
    """``X-Amber-Correlation`` value for an outbound message: ``<job_id>.<hmac16>``."""
    return f"{job_id}.{hmac.new(secret, job_id.encode(), hashlib.sha256).hexdigest()[:16]}"


def verify_correlation(secret: bytes, value: str | None) -> str | None:
    """The job id if ``value`` carries a valid signature, else None."""
    if not value or "." not in value:
        return None
    job_id, _, sig = value.strip().rpartition(".")
    good = hmac.new(secret, job_id.encode(), hashlib.sha256).hexdigest()[:16]
    return job_id if job_id and hmac.compare_digest(sig, good) else None


_AUTHSERV = "mx.google.com"


def sender_authenticated(from_addr: str, auth_results: list[str], *, trusted_authserv: str = _AUTHSERV) -> bool:
    """True iff Gmail's own ``Authentication-Results`` (authserv-id ``mx.google.com``; the topmost such header, which
    Gmail prepends, so a sender-forged copy lower in the header block cannot win) shows an ALIGNED ``dkim=pass`` or
    ``spf=pass`` for the From domain (organizational-domain suffix match)."""
    if "@" not in from_addr:
        return False
    domain = from_addr.rsplit("@", 1)[1].lower()
    mine = [h for h in auth_results if h.split(";", 1)[0].strip().lower() == trusted_authserv]
    if not mine:
        return False
    h = mine[0].lower()

    def aligned(d: str) -> bool:
        d = d.strip().strip(";").lower()
        return d == domain or d.endswith("." + domain) or domain.endswith("." + d)
    for m in re.finditer(r"dkim=pass\b[^;]*?header\.(?:d|i)=@?([^\s;]+)", h):
        if aligned(m.group(1).split("@")[-1]):
            return True
    for m in re.finditer(r"spf=pass\b[^;]*?smtp\.mailfrom=([^\s;]+)", h):
        if aligned(m.group(1).split("@")[-1]):
            return True
    return False


def correlate(msg: Inbound, directory: Directory, *, secret: bytes | None = None, require_auth: bool = True) -> Decision:
    sender = msg.from_addr.strip().lower()
    reasons: list[str] = []
    ev: dict[str, Any] = {"from_addr": sender}

    if require_auth and not sender_authenticated(sender, msg.auth_results):
        reasons.append("SPOOFED_SENDER")
        ev["auth"] = "NOT_AUTHENTICATED"

    # candidate jobs from the reference chain + threadId (same ordering as core.submit_external_event)
    chain = [x for x in [msg.in_reply_to, *msg.references] if x]
    recs: list[OutboundRecord] = []
    for ref in chain:
        r = directory.outbound_by_message_id(ref)
        if r is not None:
            recs.append(r)
    if msg.thread_id:
        recs.extend(directory.outbound_by_thread(msg.thread_id))
    jobs: dict[str, str] = {r.job_id: r.project_id for r in recs}
    ev["matched_refs"] = sorted({r.message_id for r in recs})

    if msg.correlation_header:
        hdr_job = verify_correlation(secret, msg.correlation_header) if secret else None
        if hdr_job is None:
            reasons.append("FORGED_CORRELATION_HEADER")
        else:
            proj = directory.job_project(hdr_job)
            if proj is None:
                reasons.append("FORGED_CORRELATION_HEADER")  # validly signed but unknown job: not ours to route
            else:
                jobs.setdefault(hdr_job, proj)
                ev["correlation_header_job"] = hdr_job

    candidates = sorted(jobs)
    if len(candidates) > 1:
        reasons.append("AMBIGUOUS_JOB")
    if any(p != msg.mailbox_project_id for p in jobs.values()):
        reasons.append("CROSS_PROJECT_MISMATCH")

    if len(candidates) == 1:
        job, proj = candidates[0], jobs[candidates[0]]
        if not directory.is_authorized_vendor(proj, sender):
            reasons.append("UNKNOWN_SENDER")
        elif sender not in directory.job_recipients(job):
            reasons.append("UNKNOWN_SENDER")
            ev["detail"] = "SENDER_NOT_A_RECIPIENT_OF_THE_JOB"
    elif not candidates:
        if not directory.is_authorized_vendor(msg.mailbox_project_id, sender):
            reasons.append("UNKNOWN_SENDER")
        elif not reasons:
            if chain:  # a reply to something we cannot see yet: hold it, never guess
                return Decision(BUFFER, "EARLY_REPLY", reasons=["EARLY_REPLY"], evidence=ev)
            reasons.append("UNRELATED_THREAD")

    if not reasons:
        return Decision(MATCH, "OK", job_id=candidates[0], project_id=jobs[candidates[0]], candidates=candidates, evidence=ev)
    ordered = [r for r in REASONS if r in reasons]
    return Decision(QUARANTINE, ordered[0], reasons=ordered, candidates=candidates, evidence=ev)
