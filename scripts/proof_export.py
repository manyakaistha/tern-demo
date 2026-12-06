#!/usr/bin/env python
"""Write the judge-readable proof (JSON + markdown) for one job, from the sqlite files only (works on a dead amberd).

    uv run --all-packages python scripts/proof_export.py --db var/demo/harness.db --job job_XXXX [--out var/proof]
        [--mail-db var/demo/mail.db] [--erp-db var/demo/erp.db]
"""
# lint: allow-print
from __future__ import annotations

import argparse
import sys

from amber_harness.proof_export import build_proof, write_proof


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--mail-db")
    ap.add_argument("--erp-db")
    ap.add_argument("--out", default="var/proof")
    a = ap.parse_args()
    proof = build_proof(a.db, a.job, mail_db=a.mail_db, erp_db=a.erp_db)
    j, m = write_proof(proof, a.out)
    print(f"{j}\n{m}\nchecks: {proof['checks']}\nownership: {proof['ownership']['counts']}\ncost: {proof['cost']['total']['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
