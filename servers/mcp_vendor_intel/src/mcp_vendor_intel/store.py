"""mcp-vendor-intel core: READ-ONLY, sourced records only.

* ``vendor_history`` / ``financial_flags`` derive from the ERP ``vendors`` row (past jobs: ``on_time_ratio``,
  ``mean_slip_weeks``, ``jobs_completed``, ``status``), opened read-only.
* ``registry_check`` matches a legal name against a local SAM-like registry fixture (``data/registry.json``, stamped
  SYNTHETIC). Matching is EXACT after normalisation (case, punctuation, the ``(SYNTHETIC)`` tag); there is no fuzzy or
  generated matching, so an unknown name yields ``found=false`` and ``matches=[]``, never an invented vendor.
* every returned fact carries a ``DB_ROW`` citation whose ``artifact_id`` is the sha256 of the canonical source record,
  stored in the shared BlobStore so the citation verifier can re-open it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolFailure

REGISTRY_PATH = Path(__file__).parent / "data" / "registry.json"
ON_TIME_FLAG = 0.75
ON_TIME_HIGH = 0.70
SLIP_FLAG_WEEKS = 3.0
SLIP_HIGH_WEEKS = 4.0
THIN_HISTORY_JOBS = 5


def normalise(name: str) -> str:
    s = re.sub(r"\(.*?\)", " ", name).casefold()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class VendorIntel:
    def __init__(self, erp_db: str | Path, *, blob_dir: str | Path | None = None,
                 registry_path: str | Path | None = None) -> None:
        self.erp_db = Path(erp_db)
        if not self.erp_db.is_file():
            raise FileNotFoundError(f"ERP db not found: {self.erp_db} (vendor-intel derives from ERP history)")
        self.blobs = BlobStore(blob_dir)
        doc = json.loads(Path(registry_path or REGISTRY_PATH).read_text())
        assert "SYNTHETIC" in doc["_stamp"], "registry fixture must be stamped SYNTHETIC"
        self.registry: list[dict[str, Any]] = doc["registry"]
        self._by_name: dict[str, list[dict[str, Any]]] = {}
        for e in self.registry:
            for n in [e["legal_name"], *e.get("aliases", [])]:
                self._by_name.setdefault(normalise(n), []).append(e)

    def _erp_vendor(self, vendor_id: str) -> sqlite3.Row:
        conn = sqlite3.connect(f"file:{self.erp_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ToolFailure("NOT_FOUND", f"vendor {vendor_id!r} is not an ERP vendors row; no history exists to report "
                                           "(nothing is generated for unknown vendors)")
        return row

    def _citation(self, record: dict[str, Any], db_ref: str, quoted: str, logical: str) -> dict[str, Any]:
        aid, _ = self.blobs.put_bytes(_canonical(record))
        cid = "cit_" + hashlib.sha256(f"{aid}|{db_ref}|{quoted}".encode()).hexdigest()[:16]
        return {"citation_id": cid, "artifact_id": aid, "logical_name": logical, "anchor_type": "DB_ROW", "db_ref": db_ref,
                "quoted_text": quoted[:600], "verified": True, "verifier": "db_lookup"}

    def _vendor_cit(self, v: sqlite3.Row, field_text: str) -> dict[str, Any]:
        rec = {k: v[k] for k in v.keys()}
        return self._citation(rec, f"vendors:{v['vendor_id']}", f"{v['vendor_id']} {field_text}", f"erp:vendors:{v['vendor_id']}")

    # ------------------------------------------------------------------------------------------ tools
    def vendor_history(self, vendor_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        v = self._erp_vendor(vendor_id)
        cit = self._vendor_cit(v, f"jobs_completed={v['jobs_completed']} on_time_ratio={v['on_time_ratio']} "
                                  f"mean_slip_weeks={v['mean_slip_weeks']}")
        return ({"vendor_id": vendor_id, "jobs_completed": v["jobs_completed"], "on_time_ratio": v["on_time_ratio"],
                 "mean_slip_weeks": v["mean_slip_weeks"], "citation_ids": [cit["citation_id"]]}, [cit])

    def registry_check(self, legal_name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        hits = self._by_name.get(normalise(legal_name), []) if normalise(legal_name) else []
        uniq = list({e["registry_id"]: e for e in hits}.values())
        cits, matches = [], []
        for e in uniq:
            cit = self._citation(e, f"registry:{e['registry_id']}", f"{e['registry_id']} {e['legal_name']} {e['status']}",
                                 f"registry:{e['registry_id']}")
            cits.append(cit)
            matches.append({"registry_id": e["registry_id"], "legal_name": e["legal_name"], "status": e["status"],
                            "source": e["source"]})
        return {"found": bool(matches), "matches": matches, "citation_ids": [c["citation_id"] for c in cits]}, cits

    def financial_flags(self, vendor_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        v = self._erp_vendor(vendor_id)
        flags: list[dict[str, Any]] = []
        cits: list[dict[str, Any]] = []

        def add(code: str, severity: str, source: str, quoted: str) -> None:
            c = self._vendor_cit(v, quoted)
            cits.append(c)
            flags.append({"code": code, "severity": severity, "source": f"erp.db vendors:{vendor_id} {source}",
                          "citation_id": c["citation_id"]})
        otr, slip, jobs = v["on_time_ratio"], v["mean_slip_weeks"], v["jobs_completed"]
        if otr is not None and otr < ON_TIME_FLAG:
            add("ON_TIME_RATIO_BELOW_0_75", "HIGH" if otr < ON_TIME_HIGH else "MEDIUM", f"on_time_ratio={otr} < {ON_TIME_FLAG}",
                f"on_time_ratio={otr}")
        if slip is not None and slip >= SLIP_FLAG_WEEKS:
            add("MEAN_SLIP_AT_LEAST_3_WEEKS", "HIGH" if slip >= SLIP_HIGH_WEEKS else "MEDIUM",
                f"mean_slip_weeks={slip} >= {SLIP_FLAG_WEEKS}", f"mean_slip_weeks={slip}")
        if jobs < THIN_HISTORY_JOBS:
            add("THIN_JOB_HISTORY", "LOW", f"jobs_completed={jobs} < {THIN_HISTORY_JOBS}", f"jobs_completed={jobs}")
        if v["status"] != "ACTIVE":
            add(f"ERP_STATUS_{v['status']}", "HIGH", f"status={v['status']}", f"status={v['status']}")
        reg, reg_cits = self.registry_check(v["legal_name"])
        if not reg["found"]:
            add("NOT_IN_REGISTRY", "MEDIUM", "legal_name has no record in the registry fixture", f"legal_name={v['legal_name']}")
        else:
            bad = [m for m in reg["matches"] if m["status"] != "ACTIVE_REGISTRATION"]
            if bad:
                add("REGISTRY_NOT_ACTIVE", "MEDIUM", f"registry status={bad[0]['status']}", f"registry status={bad[0]['status']}")
        return {"flags": flags}, cits
