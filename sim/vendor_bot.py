"""Scripted vendor replies on a SIM CLOCK (blueprint 5.3: ``sim/vendor_bot.py``).

The script is derived from ``fixtures/scenario_alpha.json -> events`` (``VENDOR_EMAIL`` / ``VENDOR_EMAIL_DUPLICATE``):
one reply per event, from the vendor's own address, on the event's sim day. Replies are threaded onto the real outbound
RFQ (``In-Reply-To`` = the Message-ID the mail system recorded for that vendor), and a ``VENDOR_EMAIL_DUPLICATE`` event
re-delivers the SAME Message-ID (webhook retry; the mail system must dedupe it). Reply text only restates fixture facts.

    bot = VendorBot(scenario, mail_db, blob_dir=...)
    bot.advance_to(5)        # delivers every scripted reply due by sim day 5 (and any duplicate re-deliveries)
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_email import inbound

AMBER_ADDR = "procurement@amber.local"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"\(.*?\)", "", name).strip().lower()).strip("-")


@dataclass
class Scripted:
    sim_day: float
    vendor_id: str
    note: str
    duplicate: bool
    message_id: str
    from_addr: str
    subject: str
    body: str
    attachments: list[dict[str, Any]]
    scheduled: bool = False


@dataclass
class SimClock:
    day: float = 0.0

    def advance_to(self, day: float) -> float:
        if day < self.day:
            raise ValueError(f"sim clock cannot go backwards ({self.day} -> {day})")
        self.day = float(day)
        return self.day


@dataclass
class VendorBot:
    scenario: dict[str, Any]
    mail_db: str | Path
    blob_dir: str | Path | None = None
    clock: SimClock = field(default_factory=SimClock)
    delivered: list[str] = field(default_factory=list)
    duplicates_sent: int = 0
    script: list[Scripted] = field(init=False)

    def __post_init__(self) -> None:
        self.script = self._build_script()

    # ------------------------------------------------------------------ script
    def _build_script(self) -> list[Scripted]:
        vendors = {v["vendor_id"]: v for v in self.scenario["vendors"]}
        out: list[Scripted] = []
        ids: dict[tuple[str, float], str] = {}
        for ev in self.scenario["events"]:
            if ev["type"] not in ("VENDOR_EMAIL", "VENDOR_EMAIL_DUPLICATE"):
                continue
            v = vendors[ev["vendor_id"]]
            slug = _slug(v["name"])
            day = float(ev["sim_day"])
            dup = ev["type"] == "VENDOR_EMAIL_DUPLICATE"
            if dup:
                mid = ids.get((v["vendor_id"], day)) or next(x.message_id for x in reversed(out) if x.vendor_id == v["vendor_id"])
            else:
                n = 1 + sum(1 for x in out if x.vendor_id == v["vendor_id"] and not x.duplicate)
                mid = f"<{v['vendor_id'].lower()}-d{int(day):02d}-{n}@{slug}.sandbox.invalid>"
            ids[(v["vendor_id"], day)] = mid
            q = v.get("quote", {})
            lead = (q.get("lead_time") or {}).get("raw")
            note = ev["note"].lower()
            atts = []
            if not dup and any(w in note for w in ("quote", "data sheet", "attachment")):
                atts.append({"filename": f"{v['vendor_id']}_day{int(day):02d}.txt", "mime": "text/plain",
                             "data": f"SYNTHETIC document from {v['name']} (sim day {int(day)}): {ev['note']}".encode()})
            body = f"SYNTHETIC reply from {v['name']} on sim day {int(day)}: {ev['note']}."
            if lead:
                body += f" Lead time as quoted: {lead}."
            out.append(Scripted(day, v["vendor_id"], ev["note"], dup, mid, f"rfq@{slug}.sandbox.invalid",
                                f"RE: RFQ {self.scenario['project']['package_id']} ({v['vendor_id']})", body, atts))
        out.sort(key=lambda s: s.sim_day)
        return out

    # ------------------------------------------------------------------ threading onto the real outbound RFQ
    def _outbound_message_id(self, vendor_addr: str) -> str | None:
        c = sqlite3.connect(self.mail_db, timeout=10)
        try:
            for mid, to in c.execute("SELECT message_id, to_addrs FROM mail_messages WHERE direction='OUTBOUND'"
                                     " AND delivered=1 ORDER BY rowid"):
                if vendor_addr.lower() in [a.lower() for a in json.loads(to)]:
                    return mid
            return None
        finally:
            c.close()

    # ------------------------------------------------------------------ clock
    def advance_to(self, day: float) -> list[str]:
        """Move the sim clock and deliver everything due. Returns Message-IDs newly made visible (no duplicates)."""
        self.clock.advance_to(day)
        newly: list[str] = []
        for s in self.script:
            if s.sim_day > day or s.scheduled:
                continue
            s.scheduled = True
            if s.duplicate:
                self.redeliver(s.message_id, s.from_addr)
                continue
            inbound.schedule_inbound(
                self.mail_db, message_id=s.message_id, from_addr=s.from_addr, to_addr=AMBER_ADDR, subject=s.subject,
                body_text=s.body, in_reply_to=self._outbound_message_id(s.from_addr), deliver_at_sim_day=s.sim_day,
                attachments=s.attachments, blob_dir=self.blob_dir)
        newly = inbound.release_due(self.mail_db, day, blob_dir=self.blob_dir)
        self.delivered += newly
        return newly

    def redeliver(self, message_id: str, from_addr: str | None = None) -> dict[str, Any]:
        """Webhook retry: the SAME Message-ID arrives again. The mail system must keep exactly one copy."""
        s = next(x for x in self.script if x.message_id == message_id)
        self.duplicates_sent += 1
        return inbound.schedule_inbound(
            self.mail_db, message_id=message_id, from_addr=from_addr or s.from_addr, to_addr=AMBER_ADDR,
            subject=s.subject, body_text=s.body, deliver_at_sim_day=s.sim_day, blob_dir=self.blob_dir)
