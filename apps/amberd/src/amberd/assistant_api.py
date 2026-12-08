"""Scoped conversational projection and server-owned assistant workflows."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from amber_harness.actor_context import ActorScope, STATE_KEY
from amber_harness.core import EngineError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from amberd import assistant_actions as workflow, assistant_outcomes as outcomes, assistant_store as db, autonomy
from amberd.assistant_providers import (
    AssistantUnavailable,
    MAX_AUDIO,
    assistant_status,
    connector_call,
    generate_reply,
    transcribe_audio,
)


log = logging.getLogger(__name__)


def safe_ticket(ticket: dict) -> dict:
    return {
        k: ticket.get(k)
        for k in (
            "hitl_id",
            "job_id",
            "node_id",
            "trigger_type",
            "severity",
            "status",
            "title",
            "question",
            "proposed_diff",
            "citation_ids",
            "created_at",
        )
    }


class ClientDisconnected(Exception):
    pass


class TurnAborted(Exception):
    pass


AUTO_KINDS = ("approve", "answer_request", "start_job", "connector_call")
MAX_CONNECTOR_TOOLS = 40


async def until_disconnect(request: Request, work, abort=None):
    task = asyncio.create_task(work)

    async def disconnected():
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                return

    connection = asyncio.create_task(disconnected())
    try:
        waiting = (task, connection) if abort is None else (task, connection, abort)
        done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return await task
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        if abort is not None and abort in done:
            raise TurnAborted
        raise ClientDisconnected
    finally:
        connection.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await connection
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


class AssistantApi:
    def __init__(self, api: Any):
        self.api = api
        self.store = api.engine.store
        self.initialized = False
        self.job_creates = asyncio.Lock()
        self._turns: dict[str, dict] = {}
        from amberd.model_connection import ModelConnectionApi

        self.connections = ModelConnectionApi(self)

    async def record_usage(self, name: str, usage: Any, duration_ms: int) -> None:
        """Chat and connection-test token usage as an LLM span, so it shows on Settings -> Usage & spend (CLI
        subscription calls are priced as imputed, API-key calls as billed, by ``SpanRecorder.observe_llm``)."""
        spans = getattr(self.api.engine, "spans", None)
        if spans is None or usage is None:
            return
        try:
            await spans.observe_llm("assistant", name, usage, duration_ms)
        except Exception as exc:  # usage accounting must never break a reply
            log.warning("Could not record assistant usage: %s", type(exc).__name__)

    def abort_turns(self, job_id) -> list[dict]:
        """Abort every in-flight chat generation about ``job_id`` (the job is dead for everyone)."""
        aborted = []
        for entry in list(self._turns.values()):
            if entry["job_id"] == job_id and not entry["abort"].done():
                entry["abort"].set_result(True)
                aborted.append(entry)
        return aborted

    async def report_kill(self, request, job_id: str) -> dict:
        """After a user kill: stop in-flight replies about the job and post the kill report into the owner's threads."""
        from amberd import kill

        await self.initialize()
        owner = self.owner(request)
        aborted = self.abort_turns(job_id)
        extra = tuple(dict.fromkeys(
            e["thread_id"] for e in aborted if not e["new_thread"] and e["owner"] == owner
        ))
        threads = await self.store.tx(lambda c: kill.post_report(c, owner, job_id, extra_threads=extra))
        return {"threads": threads, "aborted_turns": len(aborted)}

    async def initialize(self):
        if not self.initialized:
            await self.store.tx(db.install)
            await self.store.tx(self.sweep_executing)
            for row in await self.store.read(lambda c: db.settings(c, autonomy.KEY)):
                autonomy.remember(self.store, row["tenant"], row["value"] == "1")
            self.initialized = True

    @staticmethod
    def sweep_executing(c):
        """A connector action left 'executing' by a crash/cancel may or may not have been sent: terminal, outcome unknown."""
        for row in c.execute("SELECT id, binding FROM assistant_actions WHERE state='executing' "
                             "AND json_extract(action, '$.kind')='connector_call'").fetchall():
            binding = json.loads(row["binding"])
            result = {"ok": False, "is_error": True, "text": "interrupted before the outcome was known",
                      "outcome_unknown": True, "called_at": None}
            c.execute("UPDATE assistant_actions SET state='done', receipt=? WHERE id=?",
                      (json.dumps(workflow.connector_receipt(row["id"], binding, result, auto=False)), row["id"]))

    @contextlib.asynccontextmanager
    async def lifespan(self):
        await self.initialize()
        tasks = []
        if os.getenv("AMBER_ASSISTANT_ROUTINE_SCHEDULER", "1") != "0":
            tasks.append(asyncio.create_task(self.maintenance()))
        if os.getenv("AMBER_UNRESTRICTED_RESOLVER", "1") != "0":
            tasks.append(asyncio.create_task(self.auto_resolver()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def auto_resolver(self):
        """Unrestricted mode's background approvals; a tick with the flag off is one settings read."""
        while True:
            try:
                await self.auto_resolve_once()
            except Exception:
                log.exception("Unrestricted mode auto-resolver tick failed")
            await asyncio.sleep(autonomy.INTERVAL)

    async def auto_resolve_once(self):
        await self.initialize()
        return await autonomy.resolve_tick(self.api.engine, identity_store=self.api.identity_store)

    # ---------------------------------------------------------------------------------------- Unrestricted mode
    def autonomy_tenant(self, request=None):
        """``""`` in local mode; the caller's tenant with an identity store; None when it cannot be known (flag off)."""
        if self.api.identity_store is None:
            return ""
        actor = (request.scope.get("state") or {}).get(STATE_KEY) if request is not None else None
        return actor.tenant_id if isinstance(actor, ActorScope) else None

    async def autonomy_row(self, request=None):
        await self.initialize()
        tenant = self.autonomy_tenant(request)
        if tenant is None:
            return None, None
        row = await self.store.read(lambda c: db.setting(c, tenant, autonomy.KEY))
        autonomy.remember(self.store, tenant, bool(row and row["value"] == "1"))
        return tenant, row

    async def autonomy_enabled(self, request=None) -> bool:
        """The single source of truth for Unrestricted mode (read from SQLite on every call)."""
        _, row = await self.autonomy_row(request)
        return bool(row and row["value"] == "1")

    async def autonomy(self, request):
        """GET/PUT /api/assistant/autonomy. Enabling requires ``acknowledge: true``; every change is logged and audited."""
        tenant, row = await self.autonomy_row(request)
        if tenant is None:
            raise EngineError("NOT_FOUND", "Workspace not available")
        if request.method == "PUT":
            body = await self.read_body(request, 4000)
            on = body.get("unrestricted")
            if not isinstance(on, bool):
                raise EngineError("INVALID_INPUT", "unrestricted must be true or false")
            acknowledged = body.get("acknowledge") is True
            if on and not acknowledged:
                return JSONResponse({"error": {
                    "code": "ACKNOWLEDGE_REQUIRED",
                    "message": "Turning on Unrestricted mode needs acknowledge: true (the agent acts without approvals "
                               "and uses a larger model, which increases API usage).",
                }}, status_code=422)
            actor = (request.scope.get("state") or {}).get(STATE_KEY)
            if isinstance(actor, ActorScope):
                by = actor.actor
            else:  # local open mode: a client-supplied label, recorded as such
                by = str(body.get("updated_by") or "local user").strip()[:200] or "local user"
            before = await self.store.tx(lambda c: autonomy.change(c, tenant, on, by, acknowledged=acknowledged))
            autonomy.remember(self.store, tenant, on)
            log.warning("Unrestricted mode %s by %s (tenant %r)", "ON" if on else "OFF", by, tenant)
            if self.api.identity_store is not None:
                self.api.identity_store.audit(by, "assistant.unrestricted_mode", "ON" if on else "OFF", tenant_id=tenant,
                                              detail={"previous": before["unrestricted"], "acknowledged": acknowledged})
            row = await self.store.read(lambda c: db.setting(c, tenant, autonomy.KEY))
        status = assistant_status(False, await self.connections.current(request))["chat"]
        return JSONResponse(autonomy.view(row) | {"models": status["models"], "provider": status["provider"]})

    def auto_actor(self, actor):
        """Who an automatic decision is resolved as: the script locally; under identity the requesting user, because the
        dispatch mandate gate refuses non-user approvers (see amberd.autonomy)."""
        return autonomy.ACTOR if self.api.identity_store is None else actor

    async def connector_context(self, request):
        """Connected apps and their tools for the model, bounded, scoped to the caller's projects under identity."""
        service = getattr(self.api, "connectors", None)
        if service is None or not hasattr(service, "agent_tools"):
            return []
        try:
            store = self.api.identity_store
            actor = (request.scope.get("state") or {}).get(STATE_KEY)
            if store is None or (isinstance(actor, ActorScope) and actor.actor == "legacy_static"):
                tools = await service.agent_tools(None)
            elif isinstance(actor, ActorScope) and actor.actor.startswith("user:"):
                with store.lock:
                    projects = store.visible_projects(actor.tenant_id, actor.actor.removeprefix("user:"))
                tools = [tool for project in projects for tool in await service.agent_tools(project)]
            else:
                return []
        except Exception as exc:
            log.warning("Connector tools unavailable for the assistant: %s", type(exc).__name__)
            return []
        grouped: dict[str, dict] = {}
        for tool in tools[:MAX_CONNECTOR_TOOLS]:
            schema = tool.get("input_schema") or {"type": "object"}
            if len(json.dumps(schema)) > 2000:
                props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
                schema = {"type": "object", "truncated": True, "required": schema.get("required", []),
                          "properties": {k: {"type": v.get("type")} if isinstance(v, dict) else {}
                                         for k, v in list(props.items())[:20]}}
            entry = grouped.setdefault(tool["connection_id"], {
                "connection_id": tool["connection_id"], "connector": tool["connector"], "label": tool["label"], "tools": [],
            })
            entry["tools"].append({"tool": tool["tool"], "description": str(tool.get("description") or "")[:300],
                                   "read_only": tool.get("read_only") is True, "input_schema": schema})
        return list(grouped.values())

    async def run_connector(self, request, call, *, auto):
        """One connector call during a turn. Failures come back as a failed result, never as an exception."""
        failed = {"ok": False, "is_error": True, "outcome_unknown": False, "called_at": None}
        service = getattr(self.api, "connectors", None)
        if service is None:
            return failed | {"text": "Connectors are not available."}
        try:
            scoped = await self.write_request(request, "mcpconn", call["connection_id"]) if auto else request
            state = (scoped.scope.get("state") or {}).get(STATE_KEY)
            actor = autonomy.ACTOR if auto else state.actor if isinstance(state, ActorScope) else self.owner(request)[1]
            return await service.call(call["connection_id"], call["tool"], call["arguments"], actor=actor, auto=auto,
                                      allow_write=auto)
        except Exception as exc:  # ConnectorError (unknown tool, bad arguments), a denied write: nothing was sent
            log.info("Assistant connector call %s refused: %s", call["tool"], exc)
            return failed | {"text": f"{getattr(exc, 'code', type(exc).__name__)}: {getattr(exc, 'message', str(exc))}"[:500]}

    async def auto_write(self, request, call, calls):
        """Run one Unrestricted-mode write and persist its action row + receipt immediately, as one shielded task, so an
        aborted/disconnected/timed-out turn never loses the record of a write that really happened."""
        async def work():
            result = await self.run_connector(request, call, auto=True)

            def persist(c):
                if calls["new_thread"] and not calls["thread_made"]:
                    db.create_thread(c, calls["owner"], calls["thread_id"], calls["message"], calls["page"])
                    calls["thread_made"] = True
                binding = {k: call[k] for k in ("connection_id", "connector", "label", "tool", "arguments")}
                row = db.issue_action(c, calls["thread_id"], self.connector_action(call), binding)
                receipt = workflow.connector_receipt(row["id"], call, result, auto=True)
                c.execute("UPDATE assistant_actions SET state='done', receipt=? WHERE id=?", (json.dumps(receipt), row["id"]))
                return row | {"state": "done"}, receipt

            calls["done"].append(await self.store.tx(persist))
            return result

        return await asyncio.shield(asyncio.ensure_future(work()))

    @staticmethod
    def connector_action(call):
        return {"kind": "connector_call", "label": workflow.connector_label(call), "money": True,
                "consequence": workflow.connector_consequence(call), "connector": call["connector"],
                "connection_id": call["connection_id"], "tool": call["tool"], "arguments": call["arguments"]}

    async def converse(self, request, message, history, snap, unrestricted, calls):
        """The model turn plus connector calls: read tools (and write tools in Unrestricted mode) run now and their
        results go back to the model for at most two more passes; other write calls become proposals."""
        context, seen = snap, set()
        for extra in range(3):
            connection = await self.connections.current(request)  # read per turn: a Settings switch applies at once
            started = asyncio.get_running_loop().time()
            chosen = {"connection": connection} if connection else {}  # nothing saved: the environment decides
            reply = await asyncio.wait_for(generate_reply(message, history, context, **chosen), 95)
            usage = reply.pop("_usage", None)
            if usage is not None:
                await self.record_usage(f"assistant.chat.{reply.get('provider')}", usage,
                                        int((asyncio.get_running_loop().time() - started) * 1000))
            final, ran = extra == 2, []
            for intent in reply.get("intents", []):
                call = connector_call(intent, snap)
                key = call and (call["connection_id"], call["tool"], json.dumps(call["arguments"], sort_keys=True))
                if call is None or key in seen or (final and call["read_only"]):
                    continue
                seen.add(key)
                if not call["read_only"] and not unrestricted:
                    calls["writes"].append(call)
                    continue
                if not call["read_only"]:
                    # Unrestricted mode may have been turned off since the turn began: re-check before EACH write.
                    if not await self.autonomy_enabled(request):
                        calls["writes"].append(call)
                        continue
                    result = await self.auto_write(request, call, calls)
                else:
                    result = await self.run_connector(request, call, auto=False)
                calls.setdefault("used", []).append({"connector": call["connector"], "tool": call["tool"],
                                                     "read_only": call["read_only"], "ok": bool(result.get("ok"))})
                ran.append({k: call[k] for k in ("connection_id", "connector", "tool", "arguments", "read_only")}
                           | {k: result.get(k) for k in ("ok", "is_error", "outcome_unknown")}
                           | {"text": str(result.get("text") or "")[:4000]})
            if not ran or final:
                return reply
            # Tell the model how many more connector rounds it gets, so on the last one it answers from what it has.
            context = {**snap, "connector_results": list(context.get("connector_results", [])) + ran,
                       "connector_rounds_left": 1 - extra}

    async def auto_execute(self, request, thread_id, action):
        """Unrestricted mode: stage a money action, then execute it without a confirmation (the flag is re-checked)."""
        try:
            if action["money"]:
                await self.stage_action(request, thread_id, action["id"])
            result = await self.execute_action(request, thread_id, action["id"], auto=True)
        except EngineError as exc:
            if exc.code not in ("PERMISSION_DENIED", "NOT_FOUND", "STALE", "STALE_NONCE", "CONFLICT", "INVALID_INPUT"):
                raise
            log.info("Unrestricted mode did not run %s: %s", action["kind"], exc.code)
            if exc.code == "STALE":
                action["state"] = "stale"
            return None
        if isinstance(result, Response):
            log.info("Unrestricted mode did not run %s: HTTP %s", action["kind"], result.status_code)
            return None
        return result

    async def maintenance(self):
        while True:
            try:
                await self.store.tx(self.run_due_maintenance)
            except Exception:
                log.exception("Assistant routine maintenance failed")
            await asyncio.sleep(3600)

    @staticmethod
    def run_due_maintenance(c):
        clock = datetime.now(timezone.utc)

        def due(task, days):
            row = c.execute("SELECT ran_at FROM assistant_maintenance WHERE task=?", (task,)).fetchone()
            if row and clock - datetime.fromisoformat(row["ran_at"]) < timedelta(days=days):
                return False
            c.execute("INSERT OR REPLACE INTO assistant_maintenance VALUES (?, ?)", (task, clock.isoformat()))
            return True

        if due("detect", 2):
            for tenant, actor in c.execute("SELECT DISTINCT tenant, actor FROM assistant_threads").fetchall():
                db.detect(c, (tenant, actor))
        if due("audit", 7):
            count, uses = c.execute("SELECT count(*), coalesce(sum(uses), 0) FROM assistant_routines").fetchone()
            log.warning("Assistant routine audit: %d routines with %d observed requests and runs", count, uses)

    def owner(self, request):
        actor = request.scope.get("state", {}).get(STATE_KEY)
        if isinstance(actor, ActorScope):
            return actor.tenant_id, actor.actor
        if self.api.identity_store is not None:
            raise EngineError("NOT_FOUND", "Workspace not available")
        return "legacy", "legacy_static"

    async def write_request(self, request, kind, resource_id=None):
        state = request.scope.get("state", {})
        authorize = state.get("amber_assistant_authorize")
        if authorize:
            actor = await authorize(kind, resource_id)
        else:
            tenant, identity = self.owner(request)
            actor = ActorScope(identity, tenant, None)
        return Request({**request.scope, "state": {**state, STATE_KEY: actor}})

    def _visible(self, request: Request) -> set[str] | None:
        """Filter before model input, rather than relying on the response-list middleware."""
        state = request.scope.get("state") or {}
        if "amber_assistant_jobs" in state:
            return set(state["amber_assistant_jobs"])
        store = self.api.identity_store
        if store is None:
            return None
        actor = (request.scope.get("state") or {}).get(STATE_KEY)
        if not isinstance(actor, ActorScope):
            raise EngineError("NOT_FOUND", "Workspace not available")
        if actor.actor == "legacy_static":
            return None
        if not actor.actor.startswith("user:"):
            raise EngineError("NOT_FOUND", "Workspace not available")
        with store.lock:
            projects = store.visible_projects(
                actor.tenant_id, actor.actor.removeprefix("user:")
            )
            return set(store.list_resources("job", actor.tenant_id, projects))

    async def _load_job_outputs(self, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        outputs = []
        for node in nodes:
            if (
                node["output_ref"]
                and node["status"] == "SUCCEEDED"
                and (
                    node["node_id"]
                    in {
                        "directory",
                        "level_bids",
                        "recommend",
                        "need_date",
                        "allowances",
                    }
                    or "forecast" in node["node_type"]
                )
            ):
                data = await self.api.blob_json(node["output_ref"])
                if data is not None and len(json.dumps(data)) < 18000:
                    outputs.append(
                        {
                            "node_id": node["node_id"],
                            "ref": node["output_ref"],
                            "data": data,
                        }
                    )
        return outputs[:8]

    @staticmethod
    def _collect_vendor_names(outputs: list[dict[str, Any]], names: dict[str, str] | None = None) -> dict[str, str]:
        resolved = {} if names is None else names

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                if isinstance(value.get("vendor_id"), str) and isinstance(value.get("legal_name"), str):
                    resolved[value["vendor_id"]] = value["legal_name"]
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(outputs)
        return resolved

    @staticmethod
    def _extract_need_date(outputs: list[dict[str, Any]]) -> str | None:
        for item in outputs:
            data = item.get("data")
            if not isinstance(data, dict):
                continue
            if item.get("node_id") == "need_date":
                result = data.get("result") if isinstance(data.get("result"), dict) else data
                if isinstance(result.get("need_date"), str):
                    return result["need_date"]
            if item.get("node_id") == "recommend" and isinstance(data.get("dates"), dict):
                if isinstance(data["dates"].get("need_date"), str):
                    return data["dates"]["need_date"]
        return None

    async def _job_review_context(self, job_id: str) -> dict[str, Any]:
        def read_job(c: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            job = c.execute("SELECT goal_spec FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            nodes = c.execute(
                """SELECT node_id, node_type, status, output_ref FROM dag_nodes
                   WHERE job_id=? ORDER BY node_id""",
                (job_id,),
            ).fetchall()
            spec = json.loads(job["goal_spec"]) if job and job["goal_spec"] else {}
            return spec, [dict(n) for n in nodes]

        goal_spec, nodes = await self.api._read(read_job)
        outputs = await self._load_job_outputs(nodes)
        return {
            "names": self._collect_vendor_names(outputs),
            "need_date": goal_spec.get("required_on_site_date") or self._extract_need_date(outputs),
            "budget_cap_usd": goal_spec.get("budget_cap_usd"),
        }

    async def snapshot(self, request: Request, page: dict, question: str = "", *, bindings=None) -> dict:
        from amberd.rest import _job_row, _hitl_row, _ledger_row
        from amber_harness.completion import completion

        visible = self._visible(request)
        job_id = page.get("job_id")
        focus = page.get("request_id")
        if job_id is not None and (not isinstance(job_id, str) or len(job_id) > 200):
            raise EngineError("INVALID_INPUT", "Invalid job context")
        if job_id and visible is not None and job_id not in visible:
            raise EngineError("NOT_FOUND", "Job not available")

        def read(c: Any) -> dict:
            # Scope in SQL before selecting/counting anything supplied to the model.
            where, params = "", []
            if visible is not None:
                if not visible:
                    return {
                        "jobs": [],
                        "requests": [],
                        "details": {},
                        "total_jobs": 0,
                        "total_requests": 0,
                        "truncated": False,
                    }
                where = " WHERE job_id IN (" + ",".join("?" for _ in visible) + ")"
                params = sorted(visible)
            total = c.execute("SELECT COUNT(*) FROM jobs" + where, params).fetchone()[0]
            rows = c.execute(
                "SELECT * FROM jobs" + where + " ORDER BY updated_at DESC LIMIT 100",
                params,
            ).fetchall()
            if job_id:
                selected = c.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if selected is None:
                    raise EngineError("NOT_FOUND", "Job not available")
                rows = [selected] + [r for r in rows if r["job_id"] != job_id]
            count_requests = c.execute(
                "SELECT COUNT(*) FROM hitl_requests h WHERE h.status='OPEN' AND h.job_id IN (SELECT job_id FROM jobs"
                + where
                + ") AND NOT EXISTS (SELECT 1 FROM dag_nodes n WHERE n.job_id=h.job_id AND n.node_id=h.node_id AND n.status='STALE')",
                params,
            ).fetchone()[0]
            if job_id and not any(r["job_id"] == job_id for r in rows):
                raise EngineError("NOT_FOUND", "Job not available")
            jobs, requests, details = [], [], {}
            # All visible job identities are available for navigation; detailed context is bounded.
            for r in rows[:100]:
                j = _job_row(r)
                tickets = [
                    safe_ticket(_hitl_row(h))
                    for h in c.execute(
                        "SELECT * FROM hitl_requests WHERE job_id=? AND status='OPEN' ORDER BY created_at",
                        (j["job_id"],),
                    )
                ]
                stale_nodes = {
                    n[0]
                    for n in c.execute(
                        "SELECT node_id FROM dag_nodes WHERE job_id=? AND status='STALE'",
                        (j["job_id"],),
                    )
                }
                tickets = [t for t in tickets if t["node_id"] not in stale_nodes]
                jobs.append(
                    {
                        k: j.get(k)
                        for k in (
                            "job_id",
                            "goal_text",
                            "status",
                            "updated_at",
                            "job_type",
                        )
                    }
                    | {"open_requests": len(tickets)}
                )
                requests.extend(tickets if not job_id or j["job_id"] == job_id else [])
            rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
            requests.sort(key=lambda t: (t["hitl_id"] != focus, rank.get(t["severity"], 5), t["created_at"]))
            chosen = (
                [job_id]
                if job_id
                else list(
                    dict.fromkeys(
                        [r["job_id"] for r in requests[:3]]
                        + [j["job_id"] for j in jobs[:2]]
                    )
                )[:4]
            )
            words = set(re.findall(r"[a-z0-9]+", question.casefold())) - {
                "what",
                "this",
                "that",
                "the",
                "about",
                "with",
                "have",
                "done",
                "been",
                "for",
                "and",
                "explain",
                "please",
                "tern",
                "amber",
                "needs",
                "attention",
                "job",
                "jobs",
                "work",
                "waiting",
            }
            matches = sorted(
                (
                    (
                        len(
                            words
                            & set(re.findall(r"[a-z0-9]+", j["goal_text"].casefold()))
                        ),
                        j["job_id"],
                    )
                    for j in jobs
                ),
                reverse=True,
            )
            matched = [jid for score, jid in matches if score >= 2][:2]
            chosen = list(
                dict.fromkeys(([job_id] if job_id else []) + matched + chosen)
            )[:4]
            for jid in chosen:
                row = next(r for r in rows if r["job_id"] == jid)
                details[jid] = {
                    "job": _job_row(row),
                    "completion": completion(c, jid),
                    "recent_actions": [
                        _ledger_row(r) | {"receipt_id": r["receipt_id"]}
                        for r in c.execute(
                            """SELECT l.*, d.receipt_id FROM idempotency_ledger l
                               LEFT JOIN dispatch_receipts d ON d.consumed_idem_key=l.idem_key
                               WHERE l.job_id=? ORDER BY l.prepared_at DESC LIMIT 8""",
                            (jid,),
                        )
                    ],
                    "recent_reviews": [
                        safe_ticket(_hitl_row(r))
                        for r in c.execute(
                            "SELECT * FROM hitl_requests WHERE job_id=? ORDER BY created_at DESC LIMIT 6",
                            (jid,),
                        )
                    ],
                    "nodes": [
                        dict(r)
                        for r in c.execute(
                            "SELECT node_id,node_type,status,output_ref,last_error FROM dag_nodes WHERE job_id=? ORDER BY node_id",
                            (jid,),
                        )
                    ],
                }
            if bindings is not None:
                for ticket in requests[:12]:
                    row = c.execute("SELECT * FROM hitl_requests WHERE hitl_id=?", (ticket["hitl_id"],)).fetchone()
                    bound = workflow.ticket_binding(c, row)
                    if bound:
                        bindings[ticket["hitl_id"]] = bound
            return {
                "jobs": jobs,
                "requests": requests[:12],
                "details": details,
                "total_jobs": total,
                "total_requests": len(requests) if job_id else count_requests,
                "truncated": total > 100 or len(requests) > 12,
            }

        snap = await self.api._read(read)
        # Only output blobs from selected, authorized jobs. Keep current reference alongside data.
        for detail in snap["details"].values():
            detail["current_outputs"] = await self._load_job_outputs(detail["nodes"])
        names: dict[str, str] = {}
        for detail in snap["details"].values():
            self._collect_vendor_names(detail["current_outputs"], names)
        extra_jobs = sorted({t["job_id"] for t in snap["requests"]} - set(snap["details"]))
        if extra_jobs:
            extra_nodes = await self.api._read(
                lambda c: [
                    dict(r)
                    for r in c.execute(
                        "SELECT node_id, node_type, status, output_ref FROM dag_nodes"
                        " WHERE job_id IN (" + ",".join("?" for _ in extra_jobs) + ")"
                        " AND node_id='directory' AND status='SUCCEEDED' AND output_ref IS NOT NULL",
                        extra_jobs,
                    )
                ]
            )
            self._collect_vendor_names(await self._load_job_outputs(extra_nodes), names)
        snap["supplier_names"] = names
        actions = []
        for ticket in snap["requests"]:
            proposal = ticket.get("proposed_diff") or {}
            vendor = proposal.get("recommended_vendor") if isinstance(proposal, dict) else None
            ticket["title"] = workflow.humanize_text(ticket["title"], names)
            ticket["display_title"] = (
                "Review " + names[vendor] + " quote" if vendor in names else ticket["title"]
            )
            request_id = ticket["hitl_id"]
            destination = {"job_id": ticket["job_id"], "request_id": request_id}
            actions.append({
                "id": "review:" + request_id, "kind": "review_request", "label": "Review request",
                "title": ticket["display_title"], **destination,
            })
            if bindings is None or request_id not in bindings:
                continue
            if ticket["trigger_type"] == "IRREVERSIBLE_ACTION":
                # Conservatively require confirmation for all irreversible approvals.
                actions.append({
                    "id": "approve:" + request_id, "kind": "approve", "label": ticket["title"],
                    "title": ticket["title"], "consequence": workflow.money_consequence(ticket),
                    "money": True, **destination,
                })
            if ticket["trigger_type"] == "MISSING_DATA" and ticket["node_id"].startswith("intake:"):
                field = ticket["node_id"].split(":", 1)[1]
                patch = workflow.answer_patch(question, field)
                if patch:
                    bindings[request_id]["patch"] = patch
                    actions.append({
                        "id": "answer:" + request_id, "kind": "answer_request", "label": "Submit " + field,
                        "consequence": "Provide the requested information so the job can continue.",
                        "money": False, **destination,
                    })
        for job in snap["jobs"][:30]:
            actions.append({
                "id": "job:" + job["job_id"], "kind": "open_job", "label": "Open job",
                "title": workflow.humanize_text(job["goal_text"], names), "job_id": job["job_id"],
            })
        snap.update(
            {
                "page_context": {
                    "job_id": job_id,
                    "view": str(page.get("view", "chat"))[:80],
                    "request_id": str(page.get("request_id") or "")[:200],
                },
                "actions": actions,
                "as_of": datetime.now(timezone.utc).isoformat(),
            }
        )
        return snap

    async def brief(self, request: Request):
        on = await self.autonomy_enabled(request)
        snap = await self.snapshot(
            request,
            {
                "job_id": request.query_params.get("job"),
                "view": request.query_params.get("view", "chat"),
            },
        )
        # No hidden LLM call on landing; these cards are a labelled live workspace projection.
        return JSONResponse(
            {
                k: snap[k]
                for k in (
                    "jobs",
                    "requests",
                    "actions",
                    "as_of",
                    "total_jobs",
                    "total_requests",
                    "truncated",
                )
                if k in snap
            }
            | {"status": assistant_status(on, await self.connections.current(request)) | {"unrestricted": on}}
        )

    async def threads(self, request):
        await self.initialize()
        try:
            limit = max(1, min(4, int(request.query_params.get("limit", "4"))))
        except ValueError:
            raise EngineError("INVALID_INPUT", "Invalid thread limit") from None
        owner, visible = self.owner(request), self._visible(request)
        return JSONResponse(await self.store.read(lambda c: db.threads(c, owner, visible, limit)))

    async def thread_detail(self, request):
        await self.initialize()
        owner, visible = self.owner(request), self._visible(request)
        thread_id = request.path_params["thread_id"]

        def detail(c):
            row = db.thread(c, owner, thread_id)
            if request.method == "DELETE":
                c.execute("DELETE FROM assistant_threads WHERE id=?", (thread_id,))
                return None
            if row["job_id"] and visible is not None and row["job_id"] not in visible:
                raise EngineError("NOT_FOUND", "Conversation not available")
            return {"id": thread_id, "title": row["title"], "messages": db.messages(c, owner, thread_id, visible)}

        if request.method == "DELETE":
            await self.store.tx(detail)
            return Response(status_code=204)
        return JSONResponse(await self.store.read(detail))

    async def action_body(self, request, *, require_thread=True):
        body = await self.read_body(request, workflow.ACTION_BODY_LIMIT)
        thread_id = body.get("thread_id")
        if thread_id is None and not require_thread:
            return body
        if not isinstance(thread_id, str) or not thread_id or len(thread_id) > 200:
            raise EngineError("INVALID_INPUT", "A thread_id is required")
        return body

    async def action_for(self, request, thread_id, action_id):
        owner, visible = self.owner(request), self._visible(request)
        row = await self.store.read(lambda c: db.action_row(c, owner, thread_id, action_id))
        action = json.loads(row["action"])
        if visible is not None and action.get("job_id") and action["job_id"] not in visible:
            raise EngineError("NOT_FOUND", "Action not available")
        return row, action, json.loads(row["binding"])

    async def stage(self, request):
        await self.initialize()
        body = await self.action_body(request, require_thread=False)
        action_id = request.path_params["action_id"]
        thread_id = body.get("thread_id")
        if thread_id is None:
            owner = self.owner(request)
            row = await self.store.read(lambda c: db.action_thread(c, owner, action_id))
            if row is None:
                raise EngineError("NOT_FOUND", "Action not available")
            thread_id = row["thread_id"]
        result = await self.stage_action(request, thread_id, action_id)
        return JSONResponse(result)

    async def stage_action(self, request, thread_id, action_id):
        owner = self.owner(request)
        _, action, binding = await self.action_for(request, thread_id, action_id)
        if not action["money"]:
            raise EngineError("INVALID_INPUT", "This action does not require a confirmation")
        if action["kind"] == "connector_call":
            await self.write_request(request, "mcpconn", binding["connection_id"])

            def stage_call(c):
                if db.action_row(c, owner, thread_id, action_id)["state"] not in ("available", "staged"):
                    raise workflow.stale()
                review = workflow.connector_review(action)
                c.execute("UPDATE assistant_actions SET state='staged', review=? WHERE id=?", (json.dumps(review), action_id))
                return {"action": action | {"state": "staged"}, "review": review,
                        "outcome": outcomes.outcome("staged", "Review ready for confirmation.")}

            return await self.store.tx(stage_call)
        await self.write_request(request, "hitl", binding["request_id"])
        context = await self._job_review_context(binding["job_id"])

        def stage(c):
            row = db.action_row(c, owner, thread_id, action_id)
            if row["state"] not in ("available", "staged"):
                raise workflow.stale()
            ticket = workflow.checked_ticket(c, binding)
            review = workflow.review(ticket, action, context=context)
            c.execute("UPDATE assistant_actions SET state='staged', review=? WHERE id=?",
                      (json.dumps(review), action_id))
            return {
                "action": action | {"state": "staged"}, "review": review,
                "outcome": outcomes.outcome("staged", "Review ready for confirmation."),
            }

        try:
            return await self.store.tx(stage)
        except EngineError as exc:
            if exc.code == "STALE":
                await self.mark_stale(action_id, binding)
            raise

    async def mark_stale(self, action_id, binding):
        def update(c):
            try:
                workflow.checked_ticket(c, binding)
            except EngineError as exc:
                if exc.code != "STALE":
                    raise
                c.execute("UPDATE assistant_actions SET state='stale' WHERE id=? AND state!='done'", (action_id,))

        await self.store.tx(update)

    async def execute(self, request):
        await self.initialize()
        body = await self.action_body(request)
        mode = body.get("input_mode")
        if mode not in ("text", "voice"):
            raise EngineError("INVALID_INPUT", "Invalid input_mode")
        result = await self.execute_action(
            request, body["thread_id"], request.path_params["action_id"],
            confirmed=mode == "text" and body.get("confirm") is True,
        )
        return result if isinstance(result, Response) else JSONResponse({
            "receipt": result, "outcome": outcomes.receipt_outcome(result),
        })

    async def execute_action(self, request, thread_id, action_id, *, confirmed=False, typed=False, auto=False):
        owner = self.owner(request)
        row, action, binding = await self.action_for(request, thread_id, action_id)
        enabled_by = None
        if auto:  # re-checked here: a switch-off that landed after the turn started wins
            _, flag = await self.autonomy_row(request)
            if not flag or flag["value"] != "1":
                raise EngineError("PERMISSION_DENIED", "Confirm this action by typing or tapping the card")
            enabled_by = flag["updated_by"]
        if action["money"] and not confirmed and not auto:
            raise EngineError("PERMISSION_DENIED", "Confirm this action by typing or tapping the card")
        if row["state"] == "done":
            if action["money"]:
                raise workflow.stale()
            return json.loads(row["receipt"])
        kind = action["kind"]
        if kind == "connector_call":
            return await self.execute_connector(request, owner, thread_id, action_id, binding, typed=typed, auto=auto)
        if kind in ("approve", "answer_request"):
            scoped = await self.write_request(request, "hitl", binding["request_id"])
            actor = scoped.scope["state"][STATE_KEY].actor
            guard = workflow.RESOLUTION_GUARD.set(
                (owner, thread_id, action_id, binding, typed, True) if auto else (owner, thread_id, action_id, binding, typed)
            )
            try:
                response = await self.api.resolve_request(binding["request_id"], {
                    "decision": "approve" if kind == "approve" else "edit",
                    "decision_nonce": binding["nonce"],
                    "resolved_by": self.auto_actor(actor) if auto else actor,
                    **({"constraint_patch": binding["patch"]} if kind == "answer_request" else {}),
                    **({"comment": autonomy.comment(enabled_by)} if auto else {}),
                }, scoped)
            finally:
                workflow.RESOLUTION_GUARD.reset(guard)
            if response.status_code != 200:
                if response.status_code == 409:
                    await self.mark_stale(action_id, binding)
                    raise workflow.stale()
                return response
            return await self.store.read(lambda c: json.loads(db.action_row(c, owner, thread_id, action_id)["receipt"]))

        def finish(c, receipt):
            db.action_row(c, owner, thread_id, action_id)
            c.execute("UPDATE assistant_actions SET state='done', receipt=? WHERE id=?",
                      (json.dumps(receipt), action_id))
            return receipt

        receipt = {"receipt_id": action_id, "action_id": action_id, "kind": kind}
        if auto:
            receipt.update(auto_approved=True, resolved_by=autonomy.ACTOR)
        if kind == "open_review":
            receipt.update({key: action[key] for key in ("job_id", "request_id") if key in action})
            return await self.store.tx(lambda c: finish(c, receipt))
        if kind != "start_job":
            raise EngineError("INVALID_INPUT", "Unsupported action")
        scoped = await self.write_request(request, "create")
        project = scoped.scope["state"][STATE_KEY].project_id
        if project != binding["project"]:
            raise EngineError("PERMISSION_DENIED", "Use the original project to start this job")
        async with self.job_creates:
            row, _, _ = await self.action_for(request, thread_id, action_id)
            if row["state"] == "done":
                return json.loads(row["receipt"])
            response = await self.api.create_job({
                "goal_text": binding["goal"], "client_request_id": action_id,
                **({"goal_overrides": binding["goal_overrides"]} if binding["goal_overrides"] else {}),
            }, scoped)
            if response.status_code != 200:
                return response
            receipt.update(json.loads(response.body)["result"])
            register = scoped.scope["state"].get("amber_assistant_register_job")
            if register:
                register(receipt["job_id"], project)
            return await self.store.tx(lambda c: finish(c, receipt))

    async def execute_connector(self, request, owner, thread_id, action_id, binding, *, typed, auto):
        """Run a confirmed (or Unrestricted-mode) connector write exactly once: the claim moves the action out of its
        pending state before the call, so a second confirm finds it gone; the call itself is never retried."""
        service = getattr(self.api, "connectors", None)
        if service is None:
            raise EngineError("NOT_FOUND", "Connectors are not available")
        scoped = await self.write_request(request, "mcpconn", binding["connection_id"])
        actor = autonomy.ACTOR if auto else scoped.scope["state"][STATE_KEY].actor
        expected = "confirming" if typed else "staged"

        def claim(c):
            if db.action_row(c, owner, thread_id, action_id)["state"] != expected:
                raise workflow.stale()
            if typed and db.pending_money(c, owner, thread_id):
                raise workflow.stale()
            c.execute("UPDATE assistant_actions SET state='executing' WHERE id=?", (action_id,))

        await self.store.tx(claim)

        def settle(result):
            receipt = workflow.connector_receipt(action_id, binding, result, auto=auto)
            return self.store.tx(lambda c: c.execute(
                "UPDATE assistant_actions SET state='done', receipt=? WHERE id=?", (json.dumps(receipt), action_id))) , receipt

        async def run():
            """Call + state write as one unit, shielded from request cancellation."""
            try:
                result = await service.call(binding["connection_id"], binding["tool"], binding["arguments"],
                                            actor=actor, auto=auto, allow_write=True)
            except asyncio.CancelledError:  # the call may have been sent: record an unknown outcome, never 'stale'
                result = {"ok": False, "is_error": True, "text": "cancelled before the outcome was known",
                          "outcome_unknown": True, "called_at": None}
                task, receipt = settle(result)
                await asyncio.shield(task)
                raise
            except Exception as exc:  # ConnectorError: unknown connection/tool or bad arguments; refused before any send
                await self.store.tx(lambda c: c.execute(
                    "UPDATE assistant_actions SET state='stale' WHERE id=? AND state='executing'", (action_id,)))
                raise EngineError("INVALID_INPUT", f"{getattr(exc, 'code', 'CONNECTOR_ERROR')}: "
                                                   f"{getattr(exc, 'message', str(exc))}"[:500]) from None
            task, receipt = settle(result)
            await task
            return receipt

        return await asyncio.shield(asyncio.ensure_future(run()))

    @staticmethod
    async def read_body(request, limit):
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise EngineError("PAYLOAD_TOO_LARGE", "Conversation too large")
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks) or b"{}")
        except ValueError:
            raise EngineError("INVALID_INPUT", "Request body must be JSON") from None
        if not isinstance(body, dict):
            raise EngineError("INVALID_INPUT", "Request body must be a JSON object")
        return body

    async def chat(self, request):
        try:
            body = await self.read_body(request, 150_000)
            return await self.turn(request, body)
        except Exception as exc:
            log.warning("Assistant chat failed before response: %s", type(exc).__name__)
            raise

    async def voice_simulate(self, request):
        """Dev/test: enter text exactly where a transcribed utterance would (transcribe, then chat in voice mode),
        run the real assistant turn, and return the reply with its rendered talkback audio.
        Disabled (404) unless AMBER_VOICE_SIMULATE=1."""
        from amberd import assistant_tts as tts

        if not tts.simulate_enabled():
            return JSONResponse({"error": {"message": "Not found"}}, status_code=404)
        body = await self.read_body(request, 20_000)
        text, page = body.get("text"), body.get("page_context", {})
        if not isinstance(text, str) or not text.strip() or len(text) > 8000 or not isinstance(page, dict):
            raise EngineError("INVALID_INPUT", "text is required")
        started = asyncio.get_running_loop().time()
        response = await self.turn(
            request,
            {"message": text.strip(), "page_context": page, "thread_id": body.get("thread_id"), "input_mode": "voice"},
        )
        if response.status_code != 200:
            return response
        reply = json.loads(response.body)
        chat_ms = round((asyncio.get_running_loop().time() - started) * 1000)
        spoken = tts.clean_text(reply.get("spoken_summary"))
        speech = await tts.render(spoken, body.get("engine", "auto")) if spoken and body.get("speak", True) else None
        return JSONResponse({"reply": reply, "spoken_text": spoken, "chat_ms": chat_ms, "tts": speech})

    async def turn(self, request, body, *, routine_id=None):
        await self.initialize()
        owner, visible = self.owner(request), self._visible(request)
        message, page = body.get("message"), body.get("page_context", {})
        thread_id, mode = body.get("thread_id"), body.get("input_mode", "text")
        history = body.get("history", [])
        if (not isinstance(message, str) or not message.strip() or len(message) > 8000
                or not isinstance(page, dict) or not isinstance(history, list)
                or mode not in ("text", "voice")
                or (thread_id is not None and (not isinstance(thread_id, str) or not 0 < len(thread_id) <= 200))):
            raise EngineError("INVALID_INPUT", "Invalid conversation or input_mode")
        new_thread = thread_id is None
        if new_thread:
            thread_id = db.identifier()
        else:
            row = await self.store.read(lambda c: db.thread(c, owner, thread_id))
            if row["job_id"] and visible is not None and row["job_id"] not in visible:
                raise EngineError("NOT_FOUND", "Conversation not available")
            if "job_id" not in page and row["job_id"]:
                page = {**page, "job_id": row["job_id"]}
            history = await self.store.read(lambda c: db.messages(c, owner, thread_id, visible, history=True))

        bindings = {}
        snap = await self.snapshot(request, page, message, bindings=bindings)
        page = snap["page_context"]
        unrestricted = await self.autonomy_enabled(request)
        calls = {"writes": [], "done": [], "owner": owner, "thread_id": thread_id, "new_thread": new_thread,
                 "thread_made": False, "message": message, "page": page, "used": []}
        if unrestricted:
            snap["unrestricted"] = True
        if connectors := await self.connector_context(request):
            snap["connectors"] = connectors
        jobs = {job["job_id"] for job in snap["jobs"]}
        executed = []
        actions = []
        review = None
        observed_outcome = outcomes.outcome()

        confirmation = bool(workflow.CONFIRM.fullmatch(message.strip()))
        reserved = None
        # A spoken "confirm" can never approve money, but it must not silently
        # discard the review either: keep the stage live for a typed/tapped confirm.
        voice_confirm = confirmation and mode == "voice"
        if voice_confirm and not new_thread:
            actions = await self.store.read(lambda c: [
                json.loads(row["action"]) | {"state": "staged"}
                for row in db.pending_money(c, owner, thread_id)
                if db.in_view(json.loads(row["action"]), visible)
            ])
        elif not new_thread:
            reserved, actions = await self.store.tx(lambda c: db.claim_money_turn(
                c, owner, thread_id, confirmation and mode == "text" and routine_id is None, visible,
            ))
        if confirmation:
            if reserved:
                try:
                    result = await self.execute_action(request, thread_id, reserved, confirmed=True, typed=True)
                finally:
                    await self.store.tx(lambda c: db.expire_confirmation(c, reserved))
                if isinstance(result, Response):
                    return result
                executed.append(result)
                summary = "The review has a receipt below."
            elif voice_confirm and actions:
                summary = "Payments need a typed or tapped confirmation. Type confirm, or tap Confirm on the review."
            elif actions:
                summary = "The review window expired. Request a fresh review to proceed."
            else:
                summary = "There is no pending approval in this conversation."
            reply = {"text": summary, "sections": [], "spoken_summary": summary}
        else:
            started = asyncio.get_running_loop().time()
            entry = {
                "owner": owner, "thread_id": thread_id, "new_thread": new_thread,
                "job_id": page.get("job_id"), "abort": asyncio.get_running_loop().create_future(),
            }
            turn_key = db.identifier()
            self._turns[turn_key] = entry
            try:
                reply = await until_disconnect(
                    request, self.converse(request, message, history, snap, unrestricted, calls),
                    abort=entry["abort"],
                )
            except TurnAborted:
                log.info("Assistant chat aborted: job %s was killed by the user", entry["job_id"])
                return JSONResponse({"error": {
                    "code": "JOB_KILLED",
                    "message": "Stopped: this job was killed by the user, so Tern stopped this reply.",
                }}, status_code=409)
            except ClientDisconnected:
                level = logging.WARNING if os.getenv("AMBER_ASSISTANT_DIAGNOSTICS_DIR") else logging.INFO
                log.log(level, "Assistant chat disconnected: ClientDisconnected")
                return JSONResponse({}, status_code=499)
            except asyncio.TimeoutError as exc:
                log.warning("Assistant chat deadline: %s", type(exc).__name__)
                return JSONResponse({"error": {"message": "Tern took too long to respond. Try again."}}, status_code=503)
            except AssistantUnavailable as exc:
                log.warning(
                    "Assistant chat provider failure after %.2fs: %s (cause: %s)",
                    asyncio.get_running_loop().time() - started,
                    type(exc).__name__, type(exc.__cause__).__name__,
                )
                return JSONResponse({"error": {"message": str(exc)}}, status_code=503)
            finally:
                self._turns.pop(turn_key, None)

            if calls["thread_made"]:
                new_thread = False
            for row, receipt in calls["done"]:  # Unrestricted writes already persisted inside the turn
                actions.append(row)
                executed.append(receipt)
            fresh_bindings = {}
            fresh = await self.snapshot(request, page, message, bindings=fresh_bindings)
            names = fresh["supplier_names"]
            reply["suggestions"] = [
                {
                    "label": workflow.humanize_text(suggestion["label"], names),
                    "prompt": workflow.humanize_text(suggestion["prompt"], names),
                }
                for suggestion in reply.get("suggestions", [])
                if not workflow.CONFIRM.fullmatch(suggestion["prompt"].strip())
                and not workflow.delegated_instruction(suggestion["prompt"])
            ]
            observed_outcome = outcomes.snapshot_outcome(fresh, page)
            allowed = {action["id"]: action for action in fresh["actions"]}
            tickets_by_id = {ticket["hitl_id"]: ticket for ticket in fresh["requests"]}
            selected = []
            for candidate in dict.fromkeys(reply.pop("action_ids", [])):
                action = allowed.get(candidate)
                if action is None:
                    continue
                request_id = action.get("request_id")
                binding = bindings.get(request_id)
                if request_id and (binding is None or binding != fresh_bindings.get(request_id)):
                    continue
                kind = action["kind"]
                if kind in ("review_request", "open_job"):
                    consequence = (
                        workflow.open_review_consequence(tickets_by_id[request_id], names)
                        if kind == "review_request" and request_id in tickets_by_id
                        else ""
                    )
                    action = {**action, "kind": "open_review", "money": False, "consequence": consequence}
                selected.append((action, binding or {"job_id": action["job_id"]}))
            for intent in [i for i in reply.pop("intents", []) if i["kind"] == "start_job"][:1]:
                # Accept a literal user goal, not a model-generated rewording or a bare delegation.
                goal = intent["goal"].strip()
                if not 10 <= len(goal) <= 4000 or goal.casefold() not in message.casefold():
                    continue
                if goal.rstrip(".!").casefold() in {"handle it", "do it end to end"}:
                    continue
                constraints = {item["field"]: patch[item["field"]]
                               for item in intent["constraints"]
                               if (patch := workflow.answer_patch(message, item["field"]))}
                # The existing tool accepts a complete GoalSpec when supplying overrides.
                overrides = {}
                if constraints:
                    from amber_harness.planner.goals import goal_validator, parse_goal

                    overrides, _ = await parse_goal(goal, constraints, {})
                    if not goal_validator().is_valid(overrides):
                        continue
                try:
                    scoped = await self.write_request(request, "create")
                except EngineError:
                    continue
                project = scoped.scope["state"][STATE_KEY].project_id
                selected.append((
                    {"kind": "start_job", "label": "Start job", "money": False,
                     "consequence": "Start a job with the goal you supplied."},
                    {"goal": goal, "goal_overrides": overrides, "project": project},
                ))

            for call in calls["writes"]:
                selected.append((self.connector_action(call),
                                 {k: call[k] for k in ("connection_id", "connector", "label", "tool", "arguments")}))

            def issue(c):
                if new_thread:
                    db.create_thread(c, owner, thread_id, message, page)
                else:
                    db.thread(c, owner, thread_id)
                return [db.issue_action(c, thread_id, action, binding) for action, binding in selected]

            issued = []
            if selected:
                issued = await self.store.tx(issue)
                actions.extend(issued)
                new_thread = False
            if unrestricted:
                unrestricted = await self.autonomy_enabled(request)  # may have been switched off during the turn
            if unrestricted:
                for action in issued:
                    if action["kind"] in AUTO_KINDS and action["state"] in ("available", "staged"):
                        result = await self.auto_execute(request, thread_id, action)
                        if result is not None:
                            executed.append(result)
                            action["state"] = "done"
            approvals = [action for action in issued if action["money"] and action["state"] != "done"]
            if not unrestricted and len(approvals) == 1 and routine_id is None and workflow.APPROVE.match(message.strip()):
                try:
                    staged = await self.stage_action(request, thread_id, approvals[0]["id"])
                except EngineError as exc:
                    if exc.code not in ("PERMISSION_DENIED", "NOT_FOUND", "STALE"):
                        raise
                    if exc.code == "STALE":
                        approvals[0]["state"] = "stale"
                else:
                    review = staged["review"]
                    approvals[0].update(staged["action"])

            instruction = workflow.delegated_instruction(message) if routine_id is None and not unrestricted else ""
            if instruction:
                for action, (_, binding) in zip(issued, selected, strict=True):
                    if action["kind"] == "start_job":
                        delegated = workflow.delegates_start(instruction, binding)
                    elif action["kind"] == "answer_request":
                        focus = page["request_id"]
                        targets = [
                            candidate["request_id"] for candidate in allowed.values()
                            if candidate["kind"] == "answer_request"
                            and fresh_bindings[candidate["request_id"]]["patch"].keys() == binding["patch"].keys()
                            and (not focus or candidate["request_id"] == focus)
                        ]
                        delegated = targets == [action["request_id"]] and workflow.delegates_answer(
                            instruction, binding["patch"],
                        )
                    else:
                        continue
                    if delegated:
                        result = await self.execute_action(request, thread_id, action["id"])
                        if isinstance(result, Response):
                            return result
                        executed.append(result)
                        action["state"] = "done"

        if executed:
            observed_outcome = outcomes.receipt_outcome(executed[0])
        elif review is not None:
            observed_outcome = staged["outcome"]
        reply["outcome"] = observed_outcome
        reply["unrestricted"] = unrestricted
        reply["connectors_used"] = calls.get("used", [])  # which connector tools ran during this turn (shown under the answer)
        reply.update(thread_id=thread_id, message_id=db.identifier(), actions=actions, as_of=snap["as_of"],
                     page_context=page, summary=reply["text"])
        if confirmation:
            reply["guard"] = {"removed": 0}
        else:
            outcomes.guard_reply(reply, fresh, executed)
        for section in reply["sections"]:
            section["title"] = section["heading"]
        reply["spoken_summary"] = workflow.plain_summary(reply.get("spoken_summary") or reply["summary"])
        if not reply.get("suggestions"):
            reply["suggestions"] = self.default_suggestions(snap)
        if executed:
            reply["executed"] = executed
            jobs.update(receipt["job_id"] for receipt in executed if receipt.get("job_id"))
        if review is not None:
            reply["review"] = review
        if routine_id is None and (match := await self.store.read(lambda c: db.match_routine(c, owner, message, page))):
            reply["routine_id"] = match

        def save(c):
            if new_thread:
                db.create_thread(c, owner, thread_id, message, page)
            db.save_turn(c, owner, thread_id, message, mode, reply, jobs, routine_id)

        await self.store.tx(save)
        return JSONResponse(reply)

    @staticmethod
    def default_suggestions(snap):
        if snap["requests"]:
            return [
                {"label": "Review open requests", "prompt": "What decisions are waiting for review?"},
                {"label": "Explain the evidence", "prompt": "What evidence supports the current requests?"},
            ]
        return [
            {"label": "Get a work update", "prompt": "Summarize the jobs I can see."},
            {"label": "Check for blockers", "prompt": "Which jobs need more information?"},
        ]

    async def routines(self, request):
        await self.initialize()
        owner, visible = self.owner(request), self._visible(request)
        rows = await self.store.read(lambda c: db.routines(c, owner))
        return JSONResponse([db.routine_view(row) for row in rows if db.routine_visible(row, visible)])

    async def detect(self, request):
        await self.initialize()
        owner, visible = self.owner(request), self._visible(request)
        return JSONResponse({"created": await self.store.tx(lambda c: db.detect(c, owner, visible))})

    async def run_routine(self, request):
        await self.initialize()
        owner, visible = self.owner(request), self._visible(request)
        routine_id = request.path_params["routine_id"]
        body = await self.read_body(request, workflow.ACTION_BODY_LIMIT)
        rows = await self.store.read(lambda c: db.routines(c, owner))
        row = next((row for row in rows if row["id"] == routine_id and db.routine_visible(row, visible)), None)
        if row is None:
            raise EngineError("NOT_FOUND", "Routine not available")
        return await self.turn(request, {
            "thread_id": body.get("thread_id"), "message": row["prompt"],
            "page_context": json.loads(row["page"]), "input_mode": "text",
        }, routine_id=routine_id)

    async def transcribe(self, request: Request):
        try:
            # Bounded streaming read also protects local token mode without IdentityAuth.
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_AUDIO + 65536:
                    return JSONResponse(
                        {"error": {"message": "Recording exceeds 8 MB."}},
                        status_code=413,
                    )
                chunks.append(chunk)
            # Reuse Starlette's multipart parser only after the bounded body is cached.
            request._body = b"".join(chunks)
            async with request.form(
                max_files=1, max_fields=0, max_part_size=MAX_AUDIO
            ) as form:
                file = form.get("file")
                if not file or not hasattr(file, "read"):
                    raise ValueError("Missing audio")
                mime = (file.content_type or "").split(";")[0]
                if mime not in {
                    "audio/webm",
                    "audio/wav",
                    "audio/x-wav",
                    "audio/mpeg",
                    "audio/mp4",
                    "audio/ogg",
                }:
                    return JSONResponse(
                        {"error": {"message": "Audio format is not supported."}},
                        status_code=415,
                    )
                data = await file.read(MAX_AUDIO + 1)
                return JSONResponse(await transcribe_audio(data, "recording", mime))
        except ValueError as exc:
            return JSONResponse({"error": {"message": str(exc)}}, status_code=422)
        except AssistantUnavailable as exc:
            return JSONResponse({"error": {"message": str(exc)}}, status_code=503)
