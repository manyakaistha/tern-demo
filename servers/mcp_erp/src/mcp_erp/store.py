"""ERP system of record (``erp.db``): every operation of ``mcp-erp`` as a plain async method.

The MCP tools (``server.py``) and the ``LedgeredConnector`` adapter (``connector.py``) are thin wrappers over this
class, so the engine-side adapter and the HTTP tool exercise exactly the same code and the same DB file.

Invariants (each has a test on the real DB file):
* ``create_po_draft`` only ever creates a DRAFT and needs a ``hitl_approval_id``; ``issue_po`` (E6) is a separate
  operation that needs a DIFFERENT, never-before-used approval id (the draft's award approval can not issue), re-checks
  budget and the order-by / required-on-site dates itself, and refuses a stale PO version;
* every write is idempotent on ``idempotency_key``; the same key with different arguments is ``CONFLICT``;
* a vendor id that is not an ERP ``vendors`` row is ``NOT_FOUND``: nothing is created for, or ordered from, it.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sqlite_actor import SqliteActor
from amber_connectors_sdk.tools import ToolFailure

from mcp_erp.ddl import erp_ddl
from mcp_erp.lifecycle import ack_discrepancies, deadline_violations, parse_iso, po_state

SUBMITTAL_STATUSES = frozenset({"NOT_SUBMITTED", "SUBMITTED", "IN_REVIEW", "APPROVED", "APPROVED_AS_NOTED",
                                "REVISE_RESUBMIT", "REJECTED"})
BALL_IN_COURT = frozenset({"VENDOR", "GC", "ARCHITECT", "ENGINEER", "OWNER"})
PATCHABLE_COLUMNS = frozenset({"status", "ball_in_court", "last_activity_at"})
PO_SEQ_START = 123


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_hash(action: str, args: dict[str, Any]) -> str:
    body = {k: v for k, v in args.items() if k != "idempotency_key"}
    return hashlib.sha256(json.dumps([action, body], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ErpStore:
    name = "erp"

    def __init__(self, path: str | Path, *, blob_dir: str | Path | None = None) -> None:
        self.path = str(path)
        self.db = SqliteActor(path, init_sql=erp_ddl(), name="erp")
        self.blobs = BlobStore(blob_dir)

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------------- idempotency log helpers
    @staticmethod
    def _replay(c: sqlite3.Connection, key: str, action: str, rh: str) -> dict[str, Any] | None:
        row = c.execute("SELECT action, request_hash, result FROM erp_idempotency WHERE idempotency_key=?",
                        (key,)).fetchone()
        if row is None:
            return None
        if row["action"] != action or row["request_hash"] != rh:
            raise ToolFailure("CONFLICT", f"idempotency_key {key[:12]}... was already used for a different request "
                                          f"({row['action']}); refusing to replay or re-run")
        return json.loads(row["result"])

    @staticmethod
    def _remember(c: sqlite3.Connection, key: str, action: str, rh: str, result: dict[str, Any]) -> None:
        c.execute("INSERT INTO erp_idempotency(idempotency_key, action, request_hash, result, created_at)"
                  " VALUES (?,?,?,?,?)", (key, action, rh, json.dumps(result, sort_keys=True), now_iso()))

    async def _tx(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        try:
            return await self.db.tx(fn)
        except sqlite3.IntegrityError as e:  # a constraint the checks above did not foresee: typed, never INTERNAL
            raise ToolFailure("CONFLICT", f"constraint violated: {e}") from e

    # ---------------------------------------------------------------- reads
    async def list_vendors(self, spec_section: str | None = None, prequalified_only: bool = False) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            out = []
            for r in c.execute("SELECT * FROM vendors ORDER BY vendor_id"):
                scope = json.loads(r["prequal_scope"])
                if spec_section and spec_section not in scope:
                    continue
                if prequalified_only and not r["prequalified"]:
                    continue
                out.append({"vendor_id": r["vendor_id"], "legal_name": r["legal_name"],
                            "prequalified": bool(r["prequalified"]), "prequal_scope": scope,
                            "rfq_email": r["rfq_email"], "status": r["status"], "db_ref": f"vendors:{r['vendor_id']}"})
            return {"vendors": out}
        return await self.db.read(_r)

    async def get_budget(self, budget_code: str) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            r = c.execute("SELECT * FROM budget_lines WHERE budget_code=?", (budget_code,)).fetchone()
            if r is None:
                raise ToolFailure("NOT_FOUND", f"budget_code {budget_code!r} is not an ERP budget line")
            return {"budget_code": r["budget_code"], "description": r["description"], "budget_usd": r["budget_usd"],
                    "committed_usd": r["committed_usd"], "available_usd": r["budget_usd"] - r["committed_usd"],
                    "db_ref": f"budget_lines:{r['budget_code']}"}
        return await self.db.read(_r)

    async def list_submittals(self, status_not_in: list[str] | None = None, due_before: str | None = None,
                              spec_section: str | None = None) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            rows = c.execute("SELECT * FROM submittals ORDER BY due_date, submittal_id").fetchall()
            out = []
            for r in rows:
                if status_not_in and r["status"] in status_not_in:
                    continue
                if due_before and not r["due_date"] < due_before:
                    continue
                if spec_section and r["spec_section"] != spec_section:
                    continue
                out.append({"submittal_id": r["submittal_id"], "spec_section": r["spec_section"], "title": r["title"],
                            "responsible_vendor_id": r["responsible_vendor_id"], "ball_in_court": r["ball_in_court"],
                            "due_date": r["due_date"], "status": r["status"], "last_activity_at": r["last_activity_at"],
                            "db_ref": f"submittals:{r['submittal_id']}"})
            return {"submittals": out}
        return await self.db.read(_r)

    async def list_project_parties(self) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            return {"parties": [{"role": r["role"], "display_name": r["display_name"], "email": r["email"],
                                 "status": r["status"], "db_ref": f"project_parties:{r['role']}"}
                                for r in c.execute("SELECT * FROM project_parties ORDER BY role")]}
        return await self.db.read(_r)

    # ---------------------------------------------------------------- vendor guard (shared with create_*)
    @staticmethod
    def _require_vendor(c: sqlite3.Connection, vendor_id: str, spec_section: str | None = None) -> sqlite3.Row:
        v = c.execute("SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,)).fetchone()
        if v is None:
            raise ToolFailure("NOT_FOUND", f"vendor {vendor_id!r} is not an ERP vendors row; refusing (never invent "
                                           "or contact vendors outside the ERP master)")
        if v["status"] != "ACTIVE":
            raise ToolFailure("INVALID_INPUT", f"vendor {vendor_id} has status {v['status']}")
        if not v["prequalified"]:
            raise ToolFailure("INVALID_INPUT", f"vendor {vendor_id} is not prequalified")
        if spec_section and spec_section not in json.loads(v["prequal_scope"]):
            raise ToolFailure("INVALID_INPUT", f"vendor {vendor_id} is not prequalified for {spec_section}")
        return v

    # ---------------------------------------------------------------- create_rfq
    async def create_rfq(self, *, idempotency_key: str, erp_item_id: str, bid_due_at: str,
                         vendor_ids: list[str]) -> dict[str, Any]:
        if not vendor_ids:
            raise ToolFailure("INVALID_INPUT", "vendor_ids must name at least one vendor")
        rh = request_hash("create_rfq", {"erp_item_id": erp_item_id, "bid_due_at": bid_due_at, "vendor_ids": vendor_ids})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "create_rfq", rh)
            if prior is not None:
                return {**prior, "created": False}
            item = c.execute("SELECT * FROM equipment_items WHERE erp_item_id=?", (erp_item_id,)).fetchone()
            if item is None:
                raise ToolFailure("NOT_FOUND", f"erp_item_id {erp_item_id!r} is not an ERP equipment item")
            for vid in dict.fromkeys(vendor_ids):
                self._require_vendor(c, vid, item["spec_section"])
            n = c.execute("SELECT COUNT(*) FROM rfq_packages").fetchone()[0]
            rfq_id = f"RFQ-{item['package_id'].rsplit('-', 1)[-1]}-{2601 + n}"
            c.execute("INSERT INTO rfq_packages(rfq_id, erp_item_id, issued_at, bid_due_at, status) VALUES (?,?,?,?,?)",
                      (rfq_id, erp_item_id, now_iso(), bid_due_at, "ISSUED"))
            for vid in dict.fromkeys(vendor_ids):
                c.execute("INSERT INTO rfq_invitations(rfq_id, vendor_id) VALUES (?,?)", (rfq_id, vid))
            res = {"rfq_id": rfq_id, "status": "ISSUED", "created": True}
            self._remember(c, idempotency_key, "create_rfq", rh, res)
            return res
        return await self._tx(_tx)

    # ---------------------------------------------------------------- record_quote
    async def record_quote(self, *, idempotency_key: str, rfq_id: str, vendor_id: str, rev: str, artifact_id: str,
                           leveled_total_usd: int | None = None,
                           supersedes_quote_id: str | None = None) -> dict[str, Any]:
        rh = request_hash("record_quote", {"rfq_id": rfq_id, "vendor_id": vendor_id, "rev": rev, "artifact_id": artifact_id,
                                           "leveled_total_usd": leveled_total_usd,
                                           "supersedes_quote_id": supersedes_quote_id})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "record_quote", rh)
            if prior is not None:
                return {**prior, "created": False}
            if not c.execute("SELECT 1 FROM rfq_packages WHERE rfq_id=?", (rfq_id,)).fetchone():
                raise ToolFailure("NOT_FOUND", f"rfq_id {rfq_id!r} does not exist")
            self._require_vendor(c, vendor_id)
            if not c.execute("SELECT 1 FROM rfq_invitations WHERE rfq_id=? AND vendor_id=?", (rfq_id, vendor_id)).fetchone():
                raise ToolFailure("CONFLICT", f"vendor {vendor_id} was not invited to {rfq_id}; an unsolicited quote is "
                                              "not recorded against the RFQ")
            if not self.blobs.exists(artifact_id):
                raise ToolFailure("NOT_FOUND", f"artifact {artifact_id} is not in the vault blob store")
            quote_id = f"Q-{vendor_id}-{rev}"
            existing = c.execute("SELECT * FROM quotes WHERE rfq_id=? AND vendor_id=? AND rev=?",
                                 (rfq_id, vendor_id, rev)).fetchone()
            if existing is not None:
                if existing["artifact_id"] != artifact_id:
                    raise ToolFailure("CONFLICT", f"{vendor_id} rev {rev} is already recorded with a different artifact")
                res = {"quote_id": existing["quote_id"], "created": False}
                self._remember(c, idempotency_key, "record_quote", rh, {"quote_id": existing["quote_id"], "created": True})
                return res
            if supersedes_quote_id is not None:
                old = c.execute("SELECT * FROM quotes WHERE quote_id=?", (supersedes_quote_id,)).fetchone()
                if old is None or old["rfq_id"] != rfq_id or old["vendor_id"] != vendor_id:
                    raise ToolFailure("NOT_FOUND", f"supersedes_quote_id {supersedes_quote_id!r} is not a quote of "
                                                   f"{vendor_id} on {rfq_id}")
                if old["superseded_by"] is not None:
                    raise ToolFailure("CONFLICT", f"{supersedes_quote_id} is already superseded by {old['superseded_by']}")
            c.execute("INSERT INTO quotes(quote_id, rfq_id, vendor_id, rev, artifact_id, leveled_total_usd, received_at)"
                      " VALUES (?,?,?,?,?,?,?)", (quote_id, rfq_id, vendor_id, rev, artifact_id, leveled_total_usd, now_iso()))
            if supersedes_quote_id is not None:
                c.execute("UPDATE quotes SET superseded_by=? WHERE quote_id=?", (quote_id, supersedes_quote_id))
            c.execute("UPDATE rfq_invitations SET response='QUOTED' WHERE rfq_id=? AND vendor_id=?", (rfq_id, vendor_id))
            res = {"quote_id": quote_id, "created": True}
            self._remember(c, idempotency_key, "record_quote", rh, res)
            return res
        return await self._tx(_tx)

    # ---------------------------------------------------------------- create_po_draft (DRAFT ONLY)
    async def create_po_draft(self, *, idempotency_key: str, vendor_id: str, erp_item_id: str, budget_code: str,
                              amount_usd: int, terms: dict[str, Any], hitl_approval_id: str) -> dict[str, Any]:
        if not hitl_approval_id.strip():
            raise ToolFailure("INVALID_INPUT", "hitl_approval_id is required: a PO draft needs the award approval")
        if amount_usd <= 0:
            raise ToolFailure("INVALID_INPUT", "amount_usd must be positive")
        terms_json = json.dumps(terms, sort_keys=True)

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = c.execute("SELECT * FROM purchase_orders WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if prior is not None:
                same = (prior["vendor_id"], prior["erp_item_id"], prior["budget_code"], prior["amount_usd"],
                        prior["terms"]) == (vendor_id, erp_item_id, budget_code, amount_usd, terms_json)
                if not same:
                    raise ToolFailure("CONFLICT", f"idempotency_key {idempotency_key[:12]}... already created "
                                                  f"{prior['po_number']} with different arguments")
                return {"po_number": prior["po_number"], "status": "DRAFT", "created": False}  # the draft call's own result; get_po has the live status
            item = c.execute("SELECT * FROM equipment_items WHERE erp_item_id=?", (erp_item_id,)).fetchone()
            if item is None:
                raise ToolFailure("NOT_FOUND", f"erp_item_id {erp_item_id!r} is not an ERP equipment item")
            self._require_vendor(c, vendor_id, item["spec_section"])
            if item["budget_code"] != budget_code:
                raise ToolFailure("INVALID_INPUT", f"{erp_item_id} is budgeted under {item['budget_code']}, not {budget_code}")
            bl = c.execute("SELECT * FROM budget_lines WHERE budget_code=?", (budget_code,)).fetchone()
            if bl is None:
                raise ToolFailure("NOT_FOUND", f"budget_code {budget_code!r} is not an ERP budget line")
            if amount_usd > bl["budget_usd"] - bl["committed_usd"]:
                raise ToolFailure("BUDGET_EXCEEDED", f"amount_usd {amount_usd} exceeds available "
                                                     f"{bl['budget_usd'] - bl['committed_usd']} on {budget_code}")
            seq = PO_SEQ_START + c.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0]
            po = f"PO-{item['package_id'].rsplit('-', 1)[-1]}-{seq:06d}"
            c.execute("INSERT INTO purchase_orders(po_number, idempotency_key, vendor_id, erp_item_id, budget_code,"
                      " amount_usd, status, terms, created_at) VALUES (?,?,?,?,?,?,'DRAFT',?,?)",
                      (po, idempotency_key, vendor_id, erp_item_id, budget_code, amount_usd, terms_json, now_iso()))
            c.execute("INSERT INTO po_approvals(po_number, hitl_approval_id) VALUES (?,?)", (po, hitl_approval_id))
            c.execute("INSERT INTO po_versions(po_number, version, amount_usd, terms, reason, created_at) VALUES (?,?,?,?,?,?)",
                      (po, 1, amount_usd, terms_json, "draft", now_iso()))
            c.execute("INSERT OR IGNORE INTO po_authorizations(hitl_approval_id, po_number, version, kind) VALUES (?,?,?,'DRAFT')",
                      (hitl_approval_id, po, 1))
            return {"po_number": po, "status": "DRAFT", "created": True}
        return await self._tx(_tx)

    # ---------------------------------------------------------------- void_po (compensation)
    async def void_po(self, *, idempotency_key: str, po_number: str, reason: str) -> dict[str, Any]:
        rh = request_hash("void_po", {"po_number": po_number, "reason": reason})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "void_po", rh)
            if prior is not None:
                return prior
            po = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
            if po is None:
                raise ToolFailure("NOT_FOUND", f"po_number {po_number!r} does not exist")
            if po["status"] == "ISSUED":
                raise ToolFailure("CONFLICT", f"{po_number} is ISSUED in the ERP and cannot be voided by this connector")
            if po["status"] != "VOID":
                c.execute("UPDATE purchase_orders SET status='VOID' WHERE po_number=?", (po_number,))
                c.execute("INSERT INTO po_voids(po_number, idempotency_key, reason, voided_at) VALUES (?,?,?,?)",
                          (po_number, idempotency_key, reason, now_iso()))
            res = {"po_number": po_number, "status": "VOID"}
            self._remember(c, idempotency_key, "void_po", rh, res)
            return res
        return await self._tx(_tx)

    # ---------------------------------------------------------------- update_submittal (DRAFT | COMMIT)
    async def update_submittal(self, *, idempotency_key: str, submittal_id: str, patch: dict[str, Any],
                               mode: str) -> dict[str, Any]:
        if not patch:
            raise ToolFailure("INVALID_INPUT", "patch is empty")
        if set(patch) - PATCHABLE_COLUMNS:  # the SQL below interpolates column names: only these three may ever reach it
            raise ToolFailure("INVALID_INPUT", f"patch may only set {sorted(PATCHABLE_COLUMNS)}, got {sorted(set(patch) - PATCHABLE_COLUMNS)}")
        if "last_activity_at" in patch and not isinstance(patch["last_activity_at"], str):
            raise ToolFailure("INVALID_INPUT", "last_activity_at must be a string timestamp")
        if "status" in patch and patch["status"] not in SUBMITTAL_STATUSES:
            raise ToolFailure("INVALID_INPUT", f"unknown submittal status {patch['status']!r}")
        if "ball_in_court" in patch and patch["ball_in_court"] not in BALL_IN_COURT:
            raise ToolFailure("INVALID_INPUT", f"unknown ball_in_court {patch['ball_in_court']!r}")
        rh = request_hash("update_submittal", {"submittal_id": submittal_id, "patch": patch, "mode": mode})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "update_submittal", rh)
            if prior is not None:
                return prior
            if not c.execute("SELECT 1 FROM submittals WHERE submittal_id=?", (submittal_id,)).fetchone():
                raise ToolFailure("NOT_FOUND", f"submittal {submittal_id!r} does not exist")
            if mode == "COMMIT":
                sets = ", ".join(f"{k}=?" for k in patch)  # keys are schema-restricted to 3 known columns
                c.execute(f"UPDATE submittals SET {sets} WHERE submittal_id=?", (*patch.values(), submittal_id))  # noqa: S608
            else:
                c.execute("INSERT INTO submittal_drafts(idempotency_key, submittal_id, patch, created_at) VALUES (?,?,?,?)",
                          (idempotency_key, submittal_id, json.dumps(patch, sort_keys=True), now_iso()))
            res = {"submittal_id": submittal_id, "applied": mode == "COMMIT", "mode": mode}
            self._remember(c, idempotency_key, "update_submittal", rh, res)
            return res
        return await self._tx(_tx)

    # ================================================================= E6: PO lifecycle (issue / ack / amend / delivery)
    @staticmethod
    def _po(c: sqlite3.Connection, po_number: str) -> sqlite3.Row:
        po = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
        if po is None:
            raise ToolFailure("NOT_FOUND", f"po_number {po_number!r} does not exist")
        return po

    @staticmethod
    def _current_version(c: sqlite3.Connection, po_number: str) -> sqlite3.Row:
        v = c.execute("SELECT * FROM po_versions WHERE po_number=? AND superseded_at IS NULL ORDER BY version DESC LIMIT 1",
                      (po_number,)).fetchone()
        if v is None:  # a PO drafted before E6: its row IS version 1
            po = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
            c.execute("INSERT INTO po_versions(po_number, version, amount_usd, terms, reason, created_at) VALUES (?,?,?,?,?,?)",
                      (po_number, 1, po["amount_usd"], po["terms"], "draft", po["created_at"]))
            v = c.execute("SELECT * FROM po_versions WHERE po_number=? AND version=1", (po_number,)).fetchone()
        return v

    @staticmethod
    def _need_iso(name: str, v: Any, *, required: bool = True) -> Any:
        if v is None and not required:
            return None
        d = parse_iso(v)
        if d is None:
            raise ToolFailure("INVALID_INPUT", f"{name} must be an ISO date (YYYY-MM-DD), got {v!r}")
        return d

    async def issue_po(self, *, idempotency_key: str, po_number: str, version: int, hitl_approval_id: str,
                       ordered_qty: int, as_of_date: str, order_by_date: str | None = None,
                       required_on_site: str | None = None, lead_time_days: int | None = None) -> dict[str, Any]:
        """Issue a PO to the supplier. Needs its OWN approval id (never the draft's), the current version, and passes the
        hard gates again here: budget availability and the order-by / required-on-site dates."""
        if not hitl_approval_id.strip():
            raise ToolFailure("INVALID_INPUT", "hitl_approval_id is required: issuing a PO needs its own approval")
        if ordered_qty <= 0:
            raise ToolFailure("INVALID_INPUT", "ordered_qty must be positive")
        if lead_time_days is not None and lead_time_days < 0:
            raise ToolFailure("INVALID_INPUT", "lead_time_days must not be negative")
        as_of = self._need_iso("as_of_date", as_of_date)
        order_by = self._need_iso("order_by_date", order_by_date, required=False)
        need = self._need_iso("required_on_site", required_on_site, required=False)
        rh = request_hash("issue_po", {"po_number": po_number, "version": version, "hitl_approval_id": hitl_approval_id,
                                       "ordered_qty": ordered_qty, "as_of_date": as_of_date, "order_by_date": order_by_date,
                                       "required_on_site": required_on_site, "lead_time_days": lead_time_days})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "issue_po", rh)
            if prior is not None:
                return {**prior, "created": False}
            po = self._po(c, po_number)
            cur = self._current_version(c, po_number)
            if po["status"] == "ISSUED":
                raise ToolFailure("CONFLICT", f"{po_number} is already ISSUED")
            if po["status"] not in ("DRAFT", "PENDING_APPROVAL"):
                raise ToolFailure("CONFLICT", f"{po_number} is {po['status']} and cannot be issued")
            if cur["version"] != version:
                raise ToolFailure("CONFLICT", f"{po_number} is at version {cur['version']}, not {version}: the approval "
                                              "was for a superseded version")
            used = c.execute("SELECT po_number, version, kind FROM po_authorizations WHERE hitl_approval_id=?",
                             (hitl_approval_id,)).fetchone()
            if used is not None:
                raise ToolFailure("CONFLICT", f"approval {hitl_approval_id[:12]}... was already used as the {used['kind']} "
                                              f"approval of {used['po_number']} v{used['version']}; a PO issue needs its own")
            if c.execute("SELECT 1 FROM po_approvals WHERE hitl_approval_id=?", (hitl_approval_id,)).fetchone():
                raise ToolFailure("CONFLICT", "that approval authorised a PO draft; a PO issue needs its own approval")
            bad = deadline_violations(as_of=as_of, order_by=order_by, required_on_site=need, lead_time_days=lead_time_days)
            if bad:
                raise ToolFailure("CONFLICT", f"deadline gate: {json.dumps(bad, sort_keys=True)}")
            bl = c.execute("SELECT * FROM budget_lines WHERE budget_code=?", (po["budget_code"],)).fetchone()
            avail = bl["budget_usd"] - bl["committed_usd"]
            if cur["amount_usd"] > avail:
                raise ToolFailure("BUDGET_EXCEEDED", f"amount_usd {cur['amount_usd']} exceeds available {avail} on "
                                                     f"{po['budget_code']}")
            now = now_iso()
            c.execute("INSERT INTO po_authorizations(hitl_approval_id, po_number, version, kind) VALUES (?,?,?,'ISSUE')",
                      (hitl_approval_id, po_number, version))
            c.execute("INSERT INTO po_issues(po_number, version, idempotency_key, hitl_approval_id, ordered_qty, as_of_date,"
                      " order_by_date, required_on_site, lead_time_days, issued_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (po_number, version, idempotency_key, hitl_approval_id, ordered_qty, as_of_date, order_by_date,
                       required_on_site, lead_time_days, now))
            c.execute("UPDATE purchase_orders SET status='ISSUED', issued_at=?, amount_usd=?, terms=? WHERE po_number=?",
                      (now, cur["amount_usd"], cur["terms"], po_number))
            c.execute("UPDATE budget_lines SET committed_usd=committed_usd+? WHERE budget_code=?",
                      (cur["amount_usd"], po["budget_code"]))
            res = {"po_number": po_number, "status": "ISSUED", "version": version, "amount_usd": cur["amount_usd"],
                   "ordered_qty": ordered_qty, "created": True}
            self._remember(c, idempotency_key, "issue_po", rh, res)
            return res
        return await self._tx(_tx)

    async def record_supplier_ack(self, *, idempotency_key: str, po_number: str, acked_version: int, acked_amount: str,
                                  acked_qty: int, acked_delivery_date: str,
                                  citation: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record a supplier acknowledgment. It must name the CURRENT issued version (a stale or foreign ack is refused,
        never recorded as acceptance); price / quantity / date differences are stored as discrepancies and open an
        exception, and then the PO does NOT read ACCEPTED."""
        try:
            amount = Decimal(str(acked_amount).replace(",", "").lstrip("$"))
        except InvalidOperation as e:
            raise ToolFailure("INVALID_INPUT", f"acked_amount {acked_amount!r} is not an amount") from e
        if acked_qty <= 0:
            raise ToolFailure("INVALID_INPUT", "acked_qty must be positive")
        when = self._need_iso("acked_delivery_date", acked_delivery_date)
        rh = request_hash("record_supplier_ack", {"po_number": po_number, "acked_version": acked_version,
                                                  "acked_amount": str(amount), "acked_qty": acked_qty,
                                                  "acked_delivery_date": acked_delivery_date, "citation": citation})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "record_supplier_ack", rh)
            if prior is not None:
                return {**prior, "created": False}
            po = self._po(c, po_number)
            if po["status"] != "ISSUED":
                raise ToolFailure("CONFLICT", f"{po_number} is {po['status']}: only an ISSUED PO can be acknowledged "
                                              "(a draft was never sent to the supplier)")
            issue = c.execute("SELECT * FROM po_issues WHERE po_number=? ORDER BY version DESC LIMIT 1", (po_number,)).fetchone()
            if acked_version != issue["version"]:
                raise ToolFailure("CONFLICT", f"acknowledgment is for version {acked_version} but {po_number} was issued "
                                              f"as version {issue['version']}; not recorded")
            disc = ack_discrepancies(po_amount_usd=po["amount_usd"], ordered_qty=issue["ordered_qty"],
                                     required_on_site=issue["required_on_site"], acked_amount=amount, acked_qty=acked_qty,
                                     acked_delivery_date=when)
            status = "DISCREPANT" if disc else "ACCEPTED"
            now = now_iso()
            c.execute("UPDATE po_acks SET status='SUPERSEDED' WHERE po_number=? AND status!='SUPERSEDED'", (po_number,))
            cur = c.execute("INSERT INTO po_acks(idempotency_key, po_number, acked_version, acked_amount, acked_qty,"
                            " acked_delivery_date, status, discrepancies, citation, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (idempotency_key, po_number, acked_version, str(amount), acked_qty, acked_delivery_date, status,
                             json.dumps(disc, sort_keys=True), None if citation is None else json.dumps(citation, sort_keys=True),
                             now))
            c.execute("UPDATE po_exceptions SET status='RESOLVED', resolved_at=?, resolution='superseded by a newer acknowledgment'"
                      " WHERE po_number=? AND kind='ACK_DISCREPANCY' AND status='OPEN'", (now, po_number))
            if disc:
                c.execute("INSERT INTO po_exceptions(po_number, kind, detail, source_ref, opened_at) VALUES (?,?,?,?,?)",
                          (po_number, "ACK_DISCREPANCY", json.dumps(disc, sort_keys=True), f"po_acks:{cur.lastrowid}", now))
            res = {"po_number": po_number, "ack_id": cur.lastrowid, "status": status, "discrepancies": disc,
                   "version": acked_version, "created": True}
            self._remember(c, idempotency_key, "record_supplier_ack", rh, res)
            return res
        return await self._tx(_tx)

    async def amend_po(self, *, idempotency_key: str, po_number: str, expected_version: int, reason: str,
                       amount_usd: int | None = None, terms: dict[str, Any] | None = None) -> dict[str, Any]:
        """New PO version. Every approval and acknowledgment of the older versions is invalidated: the new version needs its
        own issue approval, and an issued PO stops counting as issued/committed until it is re-issued."""
        if amount_usd is None and terms is None:
            raise ToolFailure("INVALID_INPUT", "amend_po needs amount_usd and/or terms")
        if amount_usd is not None and amount_usd <= 0:
            raise ToolFailure("INVALID_INPUT", "amount_usd must be positive")
        if not reason.strip():
            raise ToolFailure("INVALID_INPUT", "reason is required")
        rh = request_hash("amend_po", {"po_number": po_number, "expected_version": expected_version, "reason": reason,
                                       "amount_usd": amount_usd, "terms": terms})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "amend_po", rh)
            if prior is not None:
                return {**prior, "created": False}
            po = self._po(c, po_number)
            cur = self._current_version(c, po_number)
            if po["status"] == "VOID":
                raise ToolFailure("CONFLICT", f"{po_number} is VOID")
            if cur["version"] != expected_version:
                raise ToolFailure("CONFLICT", f"{po_number} is at version {cur['version']}, not {expected_version}")
            if c.execute("SELECT 1 FROM po_deliveries WHERE po_number=?", (po_number,)).fetchone():
                raise ToolFailure("CONFLICT", f"{po_number} already has deliveries recorded; amend by a new PO instead")
            now = now_iso()
            new_amount = cur["amount_usd"] if amount_usd is None else amount_usd
            new_terms = cur["terms"] if terms is None else json.dumps(terms, sort_keys=True)
            n = cur["version"] + 1
            c.execute("UPDATE po_versions SET superseded_at=? WHERE po_number=? AND version=?", (now, po_number, cur["version"]))
            c.execute("INSERT INTO po_versions(po_number, version, amount_usd, terms, reason, created_at) VALUES (?,?,?,?,?,?)",
                      (po_number, n, new_amount, new_terms, reason, now))
            c.execute("UPDATE po_authorizations SET invalidated_at=?, invalidated_reason=? WHERE po_number=? AND version<? "
                      "AND invalidated_at IS NULL", (now, f"superseded by v{n}: {reason}", po_number, n))
            c.execute("UPDATE po_acks SET status='SUPERSEDED' WHERE po_number=?", (po_number,))
            c.execute("UPDATE po_exceptions SET status='RESOLVED', resolved_at=?, resolution='PO amended' "
                      "WHERE po_number=? AND kind='ACK_DISCREPANCY' AND status='OPEN'", (now, po_number))
            was_issued = po["status"] == "ISSUED"
            if was_issued:  # it is no longer an issued commitment until re-issued under its own approval
                c.execute("UPDATE budget_lines SET committed_usd=committed_usd-? WHERE budget_code=?",
                          (po["amount_usd"], po["budget_code"]))
                c.execute("UPDATE purchase_orders SET status='PENDING_APPROVAL', amount_usd=?, terms=? WHERE po_number=?",
                          (new_amount, new_terms, po_number))
            else:
                c.execute("UPDATE purchase_orders SET amount_usd=?, terms=? WHERE po_number=?", (new_amount, new_terms, po_number))
            res = {"po_number": po_number, "version": n, "superseded_version": cur["version"], "amount_usd": new_amount,
                   "status": "PENDING_APPROVAL" if was_issued else po["status"], "approvals_invalidated": True, "created": True}
            self._remember(c, idempotency_key, "amend_po", rh, res)
            return res
        return await self._tx(_tx)

    async def record_delivery(self, *, idempotency_key: str, po_number: str, received_qty: int, received_on: str,
                              damaged_qty: int = 0, note: str = "",
                              citation: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record a (possibly partial) delivery against the issued version. ``damaged_qty`` units do not count as
        delivered; damage and over-delivery open exceptions; the shortage is reported, never rounded away."""
        if received_qty <= 0 or damaged_qty < 0 or damaged_qty > received_qty:
            raise ToolFailure("INVALID_INPUT", "received_qty must be positive and 0 <= damaged_qty <= received_qty")
        on = self._need_iso("received_on", received_on)
        rh = request_hash("record_delivery", {"po_number": po_number, "received_qty": received_qty, "damaged_qty": damaged_qty,
                                              "received_on": received_on, "note": note, "citation": citation})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "record_delivery", rh)
            if prior is not None:
                return {**prior, "created": False}
            po = self._po(c, po_number)
            if po["status"] != "ISSUED":
                raise ToolFailure("CONFLICT", f"{po_number} is {po['status']}: only an ISSUED PO can receive deliveries")
            issue = c.execute("SELECT * FROM po_issues WHERE po_number=? ORDER BY version DESC LIMIT 1", (po_number,)).fetchone()
            now = now_iso()
            cur = c.execute("INSERT INTO po_deliveries(idempotency_key, po_number, version, received_qty, damaged_qty, received_on,"
                            " note, citation, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (idempotency_key, po_number, issue["version"], received_qty, damaged_qty, on.isoformat(), note,
                             None if citation is None else json.dumps(citation, sort_keys=True), now))
            did = cur.lastrowid
            if damaged_qty:
                c.execute("INSERT INTO po_exceptions(po_number, kind, qty, detail, source_ref, opened_at) VALUES (?,?,?,?,?,?)",
                          (po_number, "DAMAGE", damaged_qty, note or f"{damaged_qty} unit(s) damaged on receipt",
                           f"po_deliveries:{did}", now))
            totals = c.execute("SELECT SUM(received_qty), SUM(damaged_qty) FROM po_deliveries WHERE po_number=? AND version=?",
                               (po_number, issue["version"])).fetchone()
            received, damaged = totals[0], totals[1]
            if received - damaged > issue["ordered_qty"] and not c.execute(
                    "SELECT 1 FROM po_exceptions WHERE po_number=? AND kind='OVER_DELIVERY' AND status='OPEN'", (po_number,)).fetchone():
                c.execute("INSERT INTO po_exceptions(po_number, kind, qty, detail, source_ref, opened_at) VALUES (?,?,?,?,?,?)",
                          (po_number, "OVER_DELIVERY", received - damaged - issue["ordered_qty"],
                           f"received {received - damaged} good units against {issue['ordered_qty']} ordered", f"po_deliveries:{did}", now))
            state = self._state(c, po_number)
            status = {"DELIVERED": "COMPLETE", "PARTIALLY_DELIVERED": "PARTIAL"}.get(state["state"], "COMPLETE_WITH_EXCEPTIONS")
            res = {"po_number": po_number, "delivery_id": did, "version": issue["version"], "ordered_qty": issue["ordered_qty"],
                   "received_qty": received, "damaged_qty": damaged, "good_qty": received - damaged,
                   "shortage_qty": max(0, issue["ordered_qty"] - (received - damaged)), "state": state["state"],
                   "delivery_status": status,
                   "open_exceptions": [dict(r) for r in c.execute(
                       "SELECT exception_id, kind, qty, detail FROM po_exceptions WHERE po_number=? AND status='OPEN' "
                       "ORDER BY exception_id", (po_number,))], "created": True}
            self._remember(c, idempotency_key, "record_delivery", rh, res)
            return res
        return await self._tx(_tx)

    async def resolve_po_exception(self, *, idempotency_key: str, exception_id: int, resolution: str) -> dict[str, Any]:
        rh = request_hash("resolve_po_exception", {"exception_id": exception_id, "resolution": resolution})

        def _tx(c: sqlite3.Connection) -> dict[str, Any]:
            prior = self._replay(c, idempotency_key, "resolve_po_exception", rh)
            if prior is not None:
                return prior
            ex = c.execute("SELECT * FROM po_exceptions WHERE exception_id=?", (exception_id,)).fetchone()
            if ex is None:
                raise ToolFailure("NOT_FOUND", f"exception {exception_id} does not exist")
            if not resolution.strip():
                raise ToolFailure("INVALID_INPUT", "resolution is required")
            c.execute("UPDATE po_exceptions SET status='RESOLVED', resolved_at=?, resolution=? WHERE exception_id=?",
                      (now_iso(), resolution, exception_id))
            res = {"po_number": ex["po_number"], "exception_id": exception_id, "status": "RESOLVED",
                   "state": self._state(c, ex["po_number"])["state"]}
            self._remember(c, idempotency_key, "resolve_po_exception", rh, res)
            return res
        return await self._tx(_tx)

    @staticmethod
    def _state(c: sqlite3.Connection, po_number: str) -> dict[str, Any]:
        po = c.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
        issue = c.execute("SELECT * FROM po_issues WHERE po_number=? ORDER BY version DESC LIMIT 1", (po_number,)).fetchone()
        ack = c.execute("SELECT * FROM po_acks WHERE po_number=? AND status!='SUPERSEDED' ORDER BY ack_id DESC LIMIT 1",
                        (po_number,)).fetchone()
        facts = {"status": po["status"],
                 "issued": None if issue is None or po["status"] != "ISSUED" else {"version": issue["version"],
                                                                                   "ordered_qty": issue["ordered_qty"]},
                 "ack": None if ack is None else {"acked_version": ack["acked_version"], "status": ack["status"]},
                 "deliveries": [dict(r) for r in c.execute("SELECT version, received_qty, damaged_qty FROM po_deliveries "
                                                           "WHERE po_number=?", (po_number,))],
                 "open_exceptions": [dict(r) for r in c.execute("SELECT kind FROM po_exceptions WHERE po_number=? AND status='OPEN'",
                                                                (po_number,))]}
        return po_state(facts)

    async def get_po(self, po_number: str) -> dict[str, Any]:
        def _r(c: sqlite3.Connection) -> dict[str, Any]:
            po = self._po(c, po_number)
            st = self._state(c, po_number)
            issue = c.execute("SELECT * FROM po_issues WHERE po_number=? ORDER BY version DESC LIMIT 1", (po_number,)).fetchone()
            return {"po_number": po_number, "status": po["status"], "amount_usd": po["amount_usd"], "vendor_id": po["vendor_id"],
                    "budget_code": po["budget_code"], **st,
                    "issued": None if issue is None else {k: issue[k] for k in (
                        "version", "ordered_qty", "as_of_date", "order_by_date", "required_on_site", "lead_time_days", "issued_at")},
                    "versions": [dict(r) for r in c.execute("SELECT version, amount_usd, reason, superseded_at FROM po_versions "
                                                            "WHERE po_number=? ORDER BY version", (po_number,))],
                    "acks": [{**dict(r), "discrepancies": json.loads(r["discrepancies"])} for r in c.execute(
                        "SELECT ack_id, acked_version, acked_amount, acked_qty, acked_delivery_date, status, discrepancies "
                        "FROM po_acks WHERE po_number=? ORDER BY ack_id", (po_number,))],
                    "deliveries": [dict(r) for r in c.execute(
                        "SELECT delivery_id, version, received_qty, damaged_qty, received_on, note FROM po_deliveries "
                        "WHERE po_number=? ORDER BY delivery_id", (po_number,))],
                    "open_exceptions": [dict(r) for r in c.execute(
                        "SELECT exception_id, kind, qty, detail FROM po_exceptions WHERE po_number=? AND status='OPEN' "
                        "ORDER BY exception_id", (po_number,))]}
        return await self.db.read(_r)

    # ---------------------------------------------------------------- reconcile lookup (LedgeredConnector)
    async def lookup_by_key(self, action: str, idempotency_key: str) -> dict[str, Any] | None:
        def _r(c: sqlite3.Connection) -> dict[str, Any] | None:
            if action == "create_po_draft":
                po = c.execute("SELECT po_number, status FROM purchase_orders WHERE idempotency_key=?",
                               (idempotency_key,)).fetchone()
                return None if po is None else {"po_number": po["po_number"], "status": po["status"], "created": False}
            row = c.execute("SELECT action, result FROM erp_idempotency WHERE idempotency_key=?",
                            (idempotency_key,)).fetchone()
            if row is None or row["action"] != action:
                return None
            res = json.loads(row["result"])
            if "created" in res:
                res["created"] = False
            return res
        return await self.db.read(_r)
