"""Exercise the actual connected demo and its persisted proof, in a fresh output directory."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path


def test_reliability_demo_end_to_end(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "run"
    proc = subprocess.run([sys.executable, str(root / "scripts/reliability_demo.py"), "--dir", str(output)],
                          cwd=root, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    scenario = json.loads((output / "scenario.json").read_text())
    proof = json.loads((output / "proof" / f"proof_{scenario['job_id']}.json").read_text())
    assert scenario["status"] == "PASSED" and len(scenario["steps"]) == 14
    assert proof["job_id"] == scenario["job_id"]
    assert proof["outcome"] == "COMPLETED_WITH_HANDOFF"
    assert proof["checks"]["repeated_logical_sends"] == 0
    assert (output / "proof" / f"proof_{scenario['job_id']}.md").exists()
    # Absent approver and post-approval price change, re-read from the persisted rows (not from step titles).
    award = rows(output / "harness.db", "SELECT hitl_id, status, resolved_by, resolution, proposed_diff FROM hitl_requests"
                                        " WHERE job_id=? AND node_id='hitl_award' AND title LIKE 'Approve V-B%' ORDER BY created_at",
                 scenario["job_id"])
    assert [(r[1], r[2]) for r in award] == [("EXPIRED", "system:approval-delegation"),
                                            ("APPROVED", "script:backup-approver"), ("APPROVED", "script:primary-approver")]
    (expired, delegated, fresh) = award
    assert json.loads(expired[3])["delegated_ticket"] == delegated[0]
    assert json.loads(fresh[4])["changes_since_approval"]["vendor_price_usd"] == {
        "approved": 1294350, "proposed": 1300850, "delta": 6500}
    receipts = dict(rows(output / "harness.db", "SELECT hitl_id, status FROM dispatch_receipts WHERE effect_node_id='po_draft'"))
    assert receipts == {delegated[0]: "ACTIVE", fresh[0]: "CONSUMED"}  # the stale approval never released anything
    assert rows(output / "harness.db", "SELECT status FROM idempotency_ledger WHERE action='create_po_draft'") == [("COMMITTED",)]
    assert rows(output / "erp.db", "SELECT vendor_id, amount_usd, status FROM purchase_orders") == [("V-B", 1300850, "DRAFT")]
    assert rows(output / "mail.db", "SELECT count(*) FROM mail_messages WHERE direction='OUTBOUND'") == [(5,)]


def rows(db, sql, *args):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, args).fetchall()
