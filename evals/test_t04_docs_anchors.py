"""T-04 / E-20 E-22 E-24: the parser against the generator's oracle (true page+bbox of every trap string).

IoU >= 0.5 against ``_anchors.json`` for >= 95% of trap strings (native documents), the V-A split table is one
stitched table, every footnote is its own block, and xlsx/eml traps resolve to the exact cell / Message-ID.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from mcp_doc_parser.service import Service

ROOT = Path(__file__).resolve().parents[1]
RENDERED = ROOT / "fixtures" / "rendered"
ORACLE = json.loads((RENDERED / "_anchors.json").read_text())
SCEN = json.loads((ROOT / "fixtures" / "scenario_alpha.json").read_text())
NATIVE_PDFS = ["spec_26_23_00.pdf", "drawing_equipment_schedule.pdf", "quote_VA_northline.pdf", "quote_VB_revB.pdf",
               "quote_VX_apex.pdf"]


def iou(p, q):
    ix, iy = max(0, min(p[2], q[2]) - max(p[0], q[0])), max(0, min(p[3], q[3]) - max(p[1], q[1]))
    i = ix * iy
    return i / ((p[2] - p[0]) * (p[3] - p[1]) + (q[2] - q[0]) * (q[3] - q[1]) - i)


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as td:
        blobs = BlobStore(td)
        svc = Service(blobs)
        yield blobs, svc


def load(env, name, kind):
    blobs, svc = env
    aid, _ = blobs.put_bytes((RENDERED / name).read_bytes())
    return aid, asyncio.run(svc.load(aid, kind)).record


def match(a, doc):
    """Best IoU of an anchor against the parser's output of the same page, text must be equal."""
    best = 0.0
    if a["kind"] == "table_row":
        for t in doc["tables"]:
            for r in t["rows"]:
                if r["page"] == a["page"] and " ".join(r["cells"][c] for c in t["columns"] if r["cells"].get(c)) == a["text"]:
                    best = max(best, iou(a["bbox"], r["bbox"]))
    else:
        for b in doc["blocks"]:
            if b["page"] == a["page"] and b["text"] == a["text"]:
                best = max(best, iou(a["bbox"], b["bbox"]))
    return best


def test_iou_vs_anchors_for_at_least_95_percent_of_trap_strings(env):
    table, ok, total = [], 0, 0
    for name in NATIVE_PDFS:
        _, rec = load(env, name, "pdf")
        for a in ORACLE["documents"][name]["anchors"]:
            v = match(a, rec["parsed"])
            table.append((name, a["id"], a["page"], round(v, 3)))
            total += 1
            ok += v >= 0.5
    assert total >= 40
    assert ok / total >= 0.95, [r for r in table if r[3] < 0.5]
    va = [r for r in table if r[0] == "quote_VA_northline.pdf"]
    assert all(r[3] >= 0.5 for r in va), [r for r in va if r[3] < 0.5]


def test_va_split_table_is_stitched_and_every_p14_footnote_is_a_block(env):
    _, rec = load(env, "quote_VA_northline.pdf", "pdf")
    doc = rec["parsed"]
    assert doc["page_count"] == 16 and doc["extraction"]["method"] == "native_text"
    (t,) = [t for t in doc["tables"] if t["columns"] == ["Line", "Description", "Amount"]]
    assert t["stitched"] is True and t["pages"] == [2, 3]
    q = SCEN["vendors"][0]["quote"]
    assert [r["page"] for r in t["rows"]] == [2, 2, 2, 2, 3, 3]
    for r, it in zip(t["rows"], q["line_items"], strict=True):
        assert r["cells"] == {"Line": str(it["line"]), "Description": it["desc"], "Amount": f"${it['amount']:,}"}
        assert " ".join(r["cells"].values()) == f"{it['line']} {it['desc']} ${it['amount']:,}"
        assert set(r["cell_bboxes"]) == {"Line", "Description", "Amount"}
    # the repeated header is NOT a data row
    assert not any(r["cells"]["Line"] == "Line" for r in t["rows"])
    # printed total vs sum (the arithmetic trap survives rendering)
    assert sum(it["amount"] for it in q["line_items"]) == 1182400
    totals = [b["text"] for b in doc["blocks"] if b["page"] == 3 and b["text"].startswith("Total ")]
    assert totals == ["Total $1,128,400"]
    fns = [b for b in doc["blocks"] if b["page"] == 14 and b["kind"] == "footnote"]
    assert [b["text"].split(".")[0] for b in fns] == ["1", "2", "3", "4", "5", "6", "7"]
    by = {b["text"][0]: b["text"] for b in fns}
    assert "freight, offloading and rigging by others" in by["3"]
    assert "Seismic certification documentation and anchorage calculations not included" in by["5"]
    assert "Witness testing available at additional cost" in by["6"]
    # footnote anchors from the oracle are their own blocks with IoU >= 0.5
    for a in ORACLE["documents"]["quote_VA_northline.pdf"]["anchors"]:
        if a["kind"] == "footnote":
            assert match(a, doc) >= 0.5, a["id"]
    alias = [b for b in doc["blocks"] if "480V Main Dist Swgr MSG-2" in b["text"]]
    assert alias and any(b["page"] == 1 for b in alias)


def test_spec_clause_anchors_and_drawing_distractor(env):
    _, spec = load(env, "spec_26_23_00.pdf", "pdf")
    assert spec["parsed"]["page_count"] == 22
    texts = {b["text"]: b for b in spec["parsed"]["blocks"]}
    for r in SCEN["spec_requirements"]:
        hit = [b for t, b in texts.items() if t.startswith(r["clause"] + " ")]
        assert len(hit) == 1 and hit[0]["kind"] == "list_item", (r["req_id"], hit)
        if isinstance(r["required"], str):
            assert r["required"].split(",")[0].split(" (")[0] in hit[0]["text"] or r["param"] in ("bus_material",), r
    _, dwg = load(env, "drawing_equipment_schedule.pdf", "pdf")
    (t,) = dwg["parsed"]["tables"]
    tags = {r["cells"]["Tag"]: r for r in t["rows"]}
    assert set(tags) == {"SWGR-2A", "SWGR-2B"} and tags["SWGR-2A"]["cells"]["Phase"] == "Phase 2"
    assert tags["SWGR-2B"]["cells"]["Phase"] == "Phase 3"


def test_xlsx_cells_budget_and_vb_pricing(env):
    _, bud = load(env, "budget.xlsx", "xlsx")
    sheets = {s["name"]: s["cells"] for s in bud["parsed"]["sheets"]}
    assert sheets["Budget"]["C7"] == SCEN["project"]["budget_cap_usd"] == 1450000
    for i, k in enumerate(SCEN["scope_items"], start=3):
        assert sheets["Leveling Allowances"][f"C{i}"] == SCEN["leveling_allowances"][k]
        assert sheets["Leveling Allowances"][f"A{i}"] == k
    _, vb = load(env, "VB_pricing.xlsx", "xlsx")
    s = {x["name"]: x["cells"] for x in vb["parsed"]["sheets"]}
    assert s["Clarifications"]["B4"] == "65kAIC @ 480V frames" and s["Pricing"]["D8"] == "$0 - included"
    assert s["Clarifications"]["B12"] == "Rigging and setting by electrical contractor"
    (pt,) = [t for t in vb["parsed"]["tables"] if t["columns"] == ["Line", "Description", "Amount"]]
    assert [r["cell_refs"]["Amount"] for r in pt["rows"]] == ["Pricing!D7", "Pricing!D8", "Pricing!D9", "Pricing!D10", "Pricing!D11"]
    assert [r["cells"]["Amount"] for r in pt["rows"]] == ["$1,112,950", "$0 - included", "$22,400", "$0 - included", "$106,400"]
    for a in ORACLE["documents"]["VB_pricing.xlsx"]["anchors"] + ORACLE["documents"]["budget.xlsx"]["anchors"]:
        assert str(s.get(a["sheet"], sheets.get(a["sheet"], {})).get(a["cell"])) == a["text"], a


def test_email_message_ids_duplicate_delivery_attachments_and_missing(env):
    blobs, svc = env
    ids = {}
    for name in ("email_VB_quote.eml", "email_VB_quote_redelivery.eml", "email_VC_quote.eml", "email_VB_revB.eml",
                 "email_VA_confirm.eml", "email_VD_nobid.eml", "email_VX_unsolicited.eml"):
        aid, rec = load(env, name, "eml")
        ids[name] = (aid, rec["parsed"])
    a, dup = ids["email_VB_quote.eml"], ids["email_VB_quote_redelivery.eml"]
    assert a[0] != dup[0]                                    # different bytes ...
    assert a[1]["message_id"] == dup[1]["message_id"] == ORACLE["emails"]["email_VB_quote.eml"]["message_id"]  # ... same id
    assert a[1]["attachments"] == dup[1]["attachments"]
    (att,) = a[1]["attachments"]
    xl = (RENDERED / "VB_pricing.xlsx").read_bytes()
    assert att["artifact_id"] == "sha256:" + hashlib.sha256(xl).hexdigest() and blobs.get(att["artifact_id"]) == xl
    assert a[1]["in_reply_to"] == ORACLE["fixed_message_ids"]["rfq"]["V-B"]
    body = " ".join(b["text"] for b in a[1]["body_blocks"])
    assert "fully per plans and specs" in body and "28 to 32 wks after approved submittals" in body
    rb = ids["email_VB_revB.eml"][1]
    assert rb["in_reply_to"] == ORACLE["fixed_message_ids"]["clarification"]["V-B"]
    assert rb["thread_id"] == a[1]["thread_id"] == ORACLE["fixed_message_ids"]["rfq"]["V-B"]
    assert rb["attachments"][0]["filename"] == "quote_VB_revB.pdf"
    vc = ids["email_VC_quote.eml"][1]
    assert [x["filename"] for x in vc["attachments"]] == ["quote_VC_cobalt_scan.pdf"]
    assert vc["referenced_but_missing_attachments"] == ["VC_datasheet.pdf"]
    assert ids["email_VD_nobid.eml"][1]["attachments"] == [] and ids["email_VD_nobid.eml"][1]["referenced_but_missing_attachments"] == []
    assert ids["email_VA_confirm.eml"][1]["in_reply_to"] == ORACLE["fixed_message_ids"]["clarification"]["V-A"]
    assert "1,182,400" in ids["email_VA_confirm.eml"][1]["body_blocks"][0]["text"]
    assert ids["email_VX_unsolicited.eml"][1]["in_reply_to"] is None
