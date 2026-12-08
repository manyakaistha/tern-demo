#!/usr/bin/env python
"""Write a job's story as ONE self-contained HTML file (inline CSS, no network) for offline review.

Reads the state directory READ-ONLY: harness.db, plus story_journal.db, mail.db and erp.db when present.

    uv run --all-packages python scripts/export_story.py --job job_... --state <dir> --out story.html [--json story.json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from amber_harness.story import JOURNAL_NAME, build_story, render_html


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--job", help="job id (default: the only job in the state, else an error)")
    ap.add_argument("--state", required=True, help="state directory holding harness.db (e.g. a reliability_demo --dir)")
    ap.add_argument("--out", required=True, help="output .html path")
    ap.add_argument("--json", help="also write the story as JSON here")
    a = ap.parse_args()
    state = Path(a.state)
    harness = state / "harness.db"
    if not harness.exists():
        ap.error(f"no harness.db in {state}")
    job = a.job
    if not job:
        c = sqlite3.connect(f"file:{harness.resolve().as_posix()}?mode=ro", uri=True)
        try:
            jobs = [r[0] for r in c.execute("SELECT job_id FROM jobs ORDER BY created_at")]
        finally:
            c.close()
        if len(jobs) != 1:
            ap.error(f"--job is required: the state holds {len(jobs)} jobs: {', '.join(jobs)}")
        job = jobs[0]
    story = build_story(harness, job, journal_db=state / JOURNAL_NAME,
                        mail_db=state / "mail.db", erp_db=state / "erp.db")
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(story), encoding="utf-8")
    if a.json:
        Path(a.json).write_text(json.dumps(story, indent=2, default=str), encoding="utf-8")
    summary = {"job_id": job, "out": str(out), "entries": len(story["entries"]),
               "days": [d["day"] for d in story["days"]], "sources": story["sources"],
               "badges": {k: v for k, v in story["counts"].items() if k.startswith("badge:")}}
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
