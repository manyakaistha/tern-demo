"""Per-tenant/project rate limits and model-call token/USD budgets, with structured operational alerts.

``check_model_call`` is the pre-dispatch guard: call it before every model call; it raises ``BudgetExhausted``
(and records a ``BUDGET_EXHAUSTED`` alert) instead of letting the call happen. Spend is summed as ``Decimal``.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from collections.abc import Callable
from decimal import Decimal

from amberd.identity.store import IdentityStore

log = logging.getLogger("amberd.alerts")

SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_limits(
  tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, max_usd TEXT NOT NULL, max_tokens INTEGER NOT NULL,
  warning_ratio REAL NOT NULL DEFAULT 0.8, PRIMARY KEY(tenant_id, project_id));
CREATE TABLE IF NOT EXISTS budget_usage(
  usage_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
  model TEXT NOT NULL, tokens INTEGER NOT NULL, usd TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts(
  alert_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, tenant_id TEXT NOT NULL, project_id TEXT,
  code TEXT NOT NULL, detail TEXT NOT NULL);
"""


class BudgetExhausted(Exception):
    def __init__(self, tenant_id: str, project_id: str, detail: dict) -> None:
        super().__init__(f"BUDGET_EXHAUSTED: {tenant_id}/{project_id}: {detail}")
        self.detail = detail


class RateLimited(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"RATE_LIMITED: retry in {retry_after:.1f}s")
        self.retry_after = retry_after


class Budgets:
    def __init__(self, store: IdentityStore, *, clock: Callable[[], float] = time.time) -> None:
        self.store, self.clock = store, clock
        with store.lock:
            store.conn.executescript(SCHEMA)
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._warned: set[tuple[str, str]] = set()

    # ---- rate limit (sliding window, in-process) --------------------------------------------------------------
    def check_rate(self, tenant_id: str, project_id: str, *, limit: int, window_seconds: float = 60.0) -> None:
        q, now = self._hits[(tenant_id, project_id)], self.clock()
        while q and q[0] <= now - window_seconds:
            q.popleft()
        if len(q) >= limit:
            self.alert(tenant_id, project_id, "RATE_LIMIT_EXCEEDED", {"limit": limit, "window_seconds": window_seconds})
            raise RateLimited(q[0] + window_seconds - now)
        q.append(now)

    # ---- model budgets ----------------------------------------------------------------------------------------
    def set_limit(self, tenant_id: str, project_id: str, *, max_usd: Decimal | str, max_tokens: int,
                  warning_ratio: float = 0.8) -> None:
        with self.store.lock:
            self.store.conn.execute("INSERT OR REPLACE INTO budget_limits VALUES(?,?,?,?,?)",
                                    (tenant_id, project_id, str(Decimal(str(max_usd))), max_tokens, warning_ratio))
        self._warned.discard((tenant_id, project_id))

    def usage(self, tenant_id: str, project_id: str) -> tuple[Decimal, int]:
        rows = self.store.conn.execute("SELECT usd, tokens FROM budget_usage WHERE tenant_id=? AND project_id=?",
                                       (tenant_id, project_id)).fetchall()
        return sum((Decimal(r["usd"]) for r in rows), Decimal(0)), sum(r["tokens"] for r in rows)

    def check_model_call(self, tenant_id: str, project_id: str, *, est_usd: Decimal | str = "0", est_tokens: int = 0) -> None:
        """Refuse (raise) when this call would push the project past its USD or token cap. No limit row = unbudgeted."""
        row = self.store.conn.execute("SELECT * FROM budget_limits WHERE tenant_id=? AND project_id=?",
                                      (tenant_id, project_id)).fetchone()
        if row is None:
            return
        used_usd, used_tok = self.usage(tenant_id, project_id)
        want_usd, cap_usd = used_usd + Decimal(str(est_usd)), Decimal(row["max_usd"])
        want_tok = used_tok + est_tokens
        if want_usd > cap_usd or want_tok > row["max_tokens"]:
            detail = {"used_usd": str(used_usd), "max_usd": str(cap_usd), "used_tokens": used_tok,
                      "max_tokens": row["max_tokens"], "est_usd": str(est_usd), "est_tokens": est_tokens}
            self.alert(tenant_id, project_id, "BUDGET_EXHAUSTED", detail)
            raise BudgetExhausted(tenant_id, project_id, detail)
        if (want_usd >= cap_usd * Decimal(str(row["warning_ratio"])) or want_tok >= row["max_tokens"] * row["warning_ratio"]) \
                and (tenant_id, project_id) not in self._warned:
            self._warned.add((tenant_id, project_id))
            self.alert(tenant_id, project_id, "BUDGET_WARNING", {"used_usd": str(used_usd), "max_usd": str(cap_usd),
                                                                  "used_tokens": used_tok, "max_tokens": row["max_tokens"]})

    def limit(self, tenant_id: str, project_id: str) -> dict | None:
        """The project's cap row (None = unbudgeted), as plain values."""
        row = self.store.conn.execute("SELECT * FROM budget_limits WHERE tenant_id=? AND project_id=?",
                                      (tenant_id, project_id)).fetchone()
        return None if row is None else {"max_usd": Decimal(row["max_usd"]), "max_tokens": row["max_tokens"],
                                         "warning_ratio": row["warning_ratio"]}

    def exhausted(self, tenant_id: str, project_id: str) -> dict | None:
        """Detail when the project has ALREADY reached its USD or token cap (used >= cap), else None. ``check_model_call``
        only refuses a call that would go past the cap; once the cap is exactly met nothing further may be called."""
        lim = self.limit(tenant_id, project_id)
        if lim is None:
            return None
        used_usd, used_tok = self.usage(tenant_id, project_id)
        if used_usd >= lim["max_usd"] or used_tok >= lim["max_tokens"]:
            detail = {"used_usd": str(used_usd), "max_usd": str(lim["max_usd"]), "used_tokens": used_tok,
                      "max_tokens": lim["max_tokens"]}
            self.alert(tenant_id, project_id, "BUDGET_EXHAUSTED", detail)
            return detail
        return None

    def record_usage_once(self, ref: str, tenant_id: str, project_id: str, *, model: str, tokens: int, usd: Decimal | str) -> bool:
        """``record_usage`` keyed by ``ref`` (e.g. a telemetry span id): a second call with the same ref (a re-settled node, a
        restart) records nothing. Returns whether a row was written."""
        marker = f"{model}@{ref}"
        with self.store.lock:
            if self.store.conn.execute("SELECT 1 FROM budget_usage WHERE tenant_id=? AND project_id=? AND model=?",
                                       (tenant_id, project_id, marker)).fetchone():
                return False
        self.record_usage(tenant_id, project_id, model=marker, tokens=tokens, usd=usd)
        return True

    def record_usage(self, tenant_id: str, project_id: str, *, model: str, tokens: int, usd: Decimal | str) -> None:
        with self.store.lock:
            self.store.conn.execute("INSERT INTO budget_usage(ts,tenant_id,project_id,model,tokens,usd) VALUES(?,?,?,?,?,?)",
                                    (self.clock(), tenant_id, project_id, model, tokens, str(Decimal(str(usd)))))

    # ---- alerts -----------------------------------------------------------------------------------------------
    def alert(self, tenant_id: str, project_id: str | None, code: str, detail: dict) -> None:
        with self.store.lock:
            self.store.conn.execute("INSERT INTO alerts(ts,tenant_id,project_id,code,detail) VALUES(?,?,?,?,?)",
                                    (self.clock(), tenant_id, project_id, code, json.dumps(detail, sort_keys=True)))
        log.warning("ALERT %s", json.dumps({"code": code, "tenant_id": tenant_id, "project_id": project_id, **detail}, sort_keys=True))

    def alerts(self, tenant_id: str, project_id: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM alerts WHERE tenant_id=?", [tenant_id]
        if project_id is not None:
            q, args = q + " AND project_id=?", [*args, project_id]
        return [{"code": r["code"], "project_id": r["project_id"], "ts": r["ts"], **json.loads(r["detail"])}
                for r in self.store.conn.execute(q + " ORDER BY alert_id", args)]
