"""Regenerate the disruption quote emails with the synthetic Alpha renderer."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "fixtures"))
import generate_docs as f  # noqa: E402

HERE = Path(__file__).resolve().parent
VENDOR = f.VENDORS["V-B"]
SUBJECT = f"RE: RFQ {f.PROJ['package_id']} - 480V Main Switchgear"


def write_mail(name, body, *, day, attachments=()):
    data = f.eml(
        mid=f"<{name.lower()}@tarnhollow-power-systems.invalid>",
        frm=f.vaddr("V-B"), to=f.AMBER_ADDR, subject=SUBJECT, date=f.edate(day),
        in_reply_to=f.RFQ_MID["V-B"], boundary=f"==amber-disruptions-{name}==",
        body=body + f.SIG, attachments=list(attachments),
    )
    (HERE / f"{name}.eml").write_bytes(data.replace(b"\r\n", b"\n"))


def write_quote(name, rev, *, message, lead=None, missing_certificate=False):
    items, original = VENDOR["quote"]["line_items"], VENDOR["rev_b"]
    lead = lead or original["lead_time"]["raw"]
    bump = original["line_1_adder"]
    total = sum(i["amount"] for i in items) + bump
    day = 13 if rev == "B" else 15
    attachment = f'{name.removeprefix("email_")}.pdf'
    doc = f.Doc(attachment, total_pages=2, header=f"{VENDOR['name']} - Quotation Rev {rev}")
    doc.heading(VENDOR["name"], size=18, after=4)
    doc.para(f"QUOTATION REVISION {rev} | Date {day + 1} December 2026", size=11, font=f.BOLD, after=12)
    doc.para("Item #26-04: 100 kAIC frames per specification clause 2.2.B.", after=12)
    doc.para("PRICING", size=13, font=f.BOLD, after=8, kind="heading")
    doc.grid(f.QCOLS, doc.y, f.QHDR, f.quote_rows(items, bump={1: bump}), row_h=28)
    doc.gap(6)
    doc.para(f"Total {f.money(total)}", size=11, font=f.BOLD, after=12)
    doc.new_page()
    doc.heading("TERMS", size=13, after=9)
    doc.para(lead, size=11, font=f.BOLD, after=10)
    for line in (
        "Interrupting rating: 100kAIC @ 480V frames",
        "Main bus: 5000A copper",
        "Breakers: Drawout ANSI power circuit breaker, LSIG trip",
        "Arc-flash mitigation: Maintenance mode switch (ERMS)",
        "Finish: ANSI 61 light gray",
        "Warranty: 24 months",
        "Standard: UL 1558 / ANSI C37.20.1",
        "Factory witness test: owner witness test, 2 attendees",
    ):
        doc.para(line, after=6)
    if not missing_certificate:
        doc.para("Seismic: IBC certified, Sds=1.0", after=6)
    doc.para("Rigging and setting by electrical contractor. Validity: 60 days.", after=8)
    write_mail(name, f"{message}\nTotal {f.money(total)}. {lead}. Quote valid 60 days.",
               day=day, attachments=[(attachment, doc.finish(), "application/pdf")])


if __name__ == "__main__":
    write_mail("email_VB_ambiguous", "Total price USD 1,241,750.\nTotal price USD 1,294,350.\n"
               "Lead time: 30-34 weeks after approved submittals. Quote valid 60 days. No exclusions.", day=13)
    write_quote("email_VB_revB_standalone", "B",
                message="Attached is our complete Revision B quotation for package SWG-480V-DC02.")
    write_quote("email_VB_revB_no_certificate", "B", missing_certificate=True,
                message="Attached is our Revision B quote. We have not supplied the required seismic qualification certificate.")
    write_quote("email_VB_revC_delayed", "C", lead="Ship on 2028-01-15 if approved submittals received by 2027-03-01",
                message="Our production slot moved. The attached Revision C replaces the previous delivery schedule.")
