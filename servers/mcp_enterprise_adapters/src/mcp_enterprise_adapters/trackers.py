"""Official Jira (Atlassian Rovo remote MCP) and Linear (remote MCP) tracker connectors (E9 feature 60).

Tickets are an OUTPUT of durable job transitions (escalations, exceptions, capability gaps); they never displace the
procurement system of record. Each transition key yields EXACTLY ONE ticket:

1. a local durable store (``tk:<transition_key>``) answers a duplicate event with the original ticket;
2. before creating, a read-only search for the transition's marker (a label on Jira, a line in the Linear description)
   adopts a ticket that already exists (crash, lost local store, another worker);
3. a timeout/503 around the create is ``UNKNOWN_OUTCOME``: reconcile by marker, never re-create blindly.

Tool names and argument spellings follow the vendors' PUBLIC docs and are the DEFAULT mapping; they are overridable
(``ops=``) and must be re-verified against the live servers at the owner gate (no live endpoint is ever called in tests):
Atlassian Rovo remote MCP ``https://mcp.atlassian.com/v2/mcp`` (``createJiraIssue``, ``addCommentToJiraIssue``,
``searchJiraIssuesUsingJql``, ``getJiraIssue``; ``cloudId`` required) and Linear remote MCP ``https://mcp.linear.app/mcp``
(``create_issue``, ``create_comment``, ``list_issues``, ``get_issue``).
"""
from __future__ import annotations

from typing import Any

from amber_connectors_sdk.registry import TraceContext

from mcp_enterprise_adapters.base import (
    AdapterError, OpSpec, RemoteConnector, Scope, TransportResult, args_hash, sha256_hex,
)

JIRA_ENDPOINT = "https://mcp.atlassian.com/v2/mcp"
LINEAR_ENDPOINT = "https://mcp.linear.app/mcp"
TRANSITION_KINDS = ("escalation", "exception", "capability_gap")


def transition_marker(scope: Scope, transition_key: str) -> str:
    return "amber-" + sha256_hex(f"{scope.key()}|{transition_key}")[:16]


def _items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("issues", "nodes", "results", "items"):
            if isinstance(payload.get(k), list):
                return [x for x in payload[k] if isinstance(x, dict)]
    return []


def render_body(kind: str, body: str, transition_key: str, marker: str, trace: TraceContext | None, links: list[str]) -> str:
    lines = [body.strip(), "", f"Amber transition: {kind} ({transition_key})", f"amber-marker: {marker}"]
    if trace:
        lines.append(f"amber-trace-id: {trace.trace_id}")
    lines += [f"Link: {u}" for u in links]
    return "\n".join(lines)


class TrackerConnector(RemoteConnector):
    """Shared transition logic. Subclasses supply op specs, create args and result parsing."""

    system = "tracker"

    # -- subclass hooks
    def create_args(self, kind: str, title: str, body: str, marker: str, extra: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def comment_args(self, ref: str, text: str) -> dict[str, Any]:
        raise NotImplementedError

    def find_args(self, marker: str) -> dict[str, Any]:
        raise NotImplementedError

    def confirms(self, item: dict[str, Any], marker: str) -> bool:
        return True

    def ref_of(self, item: dict[str, Any]) -> str | None:
        return item.get("key") or item.get("identifier") or item.get("id")

    # -- reconcile by marker
    def reconcile_args(self, op: OpSpec, args: dict[str, Any], key: str) -> dict[str, Any]:
        return self.find_args(self._marker_for_key(key))

    def _marker_for_key(self, key: str) -> str:
        return transition_marker(self.scope, key.removeprefix("tk:"))

    def parse_reconcile(self, op: OpSpec, payload: Any) -> dict[str, Any] | None:
        marker_hit = [i for i in _items(payload) if self.confirms(i, getattr(self, "_probe_marker", ""))]
        # _probe_marker is set by _reconcile below; fall through to the first confirmed item
        ref = self.ref_of(marker_hit[0]) if marker_hit else None
        return {"external_ref": str(ref), "raw": marker_hit[0]} if ref else None

    async def _reconcile(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any] | None:
        if not key.startswith("tk:"):
            return None  # comments have no remote reconcile (local store only)
        self._probe_marker = self._marker_for_key(key)
        return await super()._reconcile(op, args, key, trace)

    def parse_write_result(self, op: OpSpec, r: TransportResult) -> dict[str, Any]:
        p = r.payload()
        ref = self.ref_of(p) if isinstance(p, dict) else None
        if not ref:
            raise AdapterError("REMOTE_RESULT_INVALID", f"{self.name}/{op.name}: remote result carries no ticket identifier")
        return {"external_ref": str(ref), "raw": p}

    # -- API
    async def emit_transition(self, transition_key: str, kind: str, title: str, body: str, *, links: list[str] | None = None,
                              trace: TraceContext | None = None, **extra: Any) -> dict[str, Any]:
        """Create (once) the ticket for a durable transition. Duplicate events return the original ticket."""
        if kind not in TRANSITION_KINDS:
            raise AdapterError("INVALID_INPUT", f"kind must be one of {TRANSITION_KINDS}")
        if not transition_key or not title:
            raise AdapterError("INVALID_INPUT", "transition_key and title are required")
        args = {"transition_key": transition_key, "kind": kind, "title": title[:250], "body": body, "links": links or [], **extra}
        return await self.act("create_ticket", args, idempotency_key=f"tk:{transition_key}", mode="COMMIT", trace=trace)

    async def comment_transition(self, transition_key: str, update_key: str, text: str, *,
                                 trace: TraceContext | None = None) -> dict[str, Any]:
        """Idempotent progress update on the ticket created for ``transition_key`` (one comment per ``update_key``)."""
        prior = self.store.get(self.scope, f"tk:{transition_key}")
        if prior is None or prior["state"] != "DONE":
            raise AdapterError("NO_TICKET", f"no ticket recorded for transition {transition_key!r}; emit_transition first")
        ref = prior["result"]["external_ref"]
        return await self.act("add_comment", {"ref": ref, "text": text}, idempotency_key=f"tc:{transition_key}:{update_key}",
                              mode="COMMIT", trace=trace)

    async def act(self, action: str, args: dict[str, Any], *, idempotency_key: str, mode: str = "COMMIT",
                  scope: Scope | None = None, trace: TraceContext | None = None, gate_key: str | None = None) -> dict[str, Any]:
        """Ledger entry point. A ``create_ticket`` carrying a ``transition_key`` is deduped on THAT key whatever the
        ledger's own key is; the ledger key is stored as an alias so ``lookup`` keeps answering it."""
        tk = args.get("transition_key") if action == "create_ticket" else None
        if tk and not idempotency_key.startswith("tk:"):
            out = await super().act(action, args, idempotency_key=f"tk:{tk}", mode=mode, scope=scope, trace=trace,
                                    gate_key=idempotency_key)
            self.store.put(self.scope, idempotency_key, action, args_hash(self.name, action, args, mode), "DONE",
                           {"external_ref": out["external_ref"]})
            return out
        return await super().act(action, args, idempotency_key=idempotency_key, mode=mode, scope=scope, trace=trace,
                                 gate_key=gate_key)

    def translate(self, op: OpSpec, args: dict[str, Any], key: str, trace: TraceContext | None) -> dict[str, Any]:
        """Logical args -> the remote tool's argument spelling."""
        if op.name == "create_ticket":
            marker = self._marker_for_key(key)
            body = render_body(args["kind"], args["body"], args["transition_key"], marker, trace, args.get("links", []))
            return self.create_args(args["kind"], args["title"], body, marker,
                                    {k: v for k, v in args.items() if k not in ("kind", "title", "body", "links", "transition_key")})
        if op.name == "add_comment":
            return self.comment_args(args["ref"], args["text"])
        return args


class JiraConnector(TrackerConnector):
    """Atlassian Rovo remote MCP. ``cloud_id`` (site) and ``project_key`` are customer configuration."""

    system = "jira"

    def __init__(self, scope: Scope, transport: Any, *, cloud_id: str, project_key: str, issue_type: str = "Task", **kw: Any) -> None:
        self.cloud_id, self.project_key, self.issue_type = cloud_id, project_key, issue_type
        ops = [
            OpSpec("find_ticket", "searchJiraIssuesUsingJql", "read_only"),
            OpSpec("get_ticket", "getJiraIssue", "read_only"),
            OpSpec("create_ticket", "createJiraIssue", "external_send", reconcile="find_ticket", permission="update_record"),
            OpSpec("add_comment", "addCommentToJiraIssue", "external_send", permission="update_record"),
        ]
        super().__init__("jira", scope, transport, ops, **kw)

    def create_args(self, kind: str, title: str, body: str, marker: str, extra: dict[str, Any]) -> dict[str, Any]:
        return {"cloudId": self.cloud_id, "projectKey": self.project_key, "issueTypeName": extra.get("issue_type", self.issue_type),
                "summary": title, "description": body, "additional_fields": {"labels": ["amber", f"amber-{kind}", marker]}}

    def comment_args(self, ref: str, text: str) -> dict[str, Any]:
        return {"cloudId": self.cloud_id, "issueIdOrKey": ref, "commentBody": text}

    def find_args(self, marker: str) -> dict[str, Any]:
        return {"cloudId": self.cloud_id, "jql": f'project = "{self.project_key}" AND labels = "{marker}"', "maxResults": 5,
                "fields": ["summary", "labels"]}

    def confirms(self, item: dict[str, Any], marker: str) -> bool:
        labels = (item.get("fields") or {}).get("labels", item.get("labels"))
        return True if labels is None else marker in labels  # JQL label match is exact; verify when labels are returned


class LinearConnector(TrackerConnector):
    """Linear remote MCP. ``team`` is the team name/key issues are filed under."""

    system = "linear"

    def __init__(self, scope: Scope, transport: Any, *, team: str, **kw: Any) -> None:
        self.team = team
        ops = [
            OpSpec("find_ticket", "list_issues", "read_only"),
            OpSpec("get_ticket", "get_issue", "read_only"),
            OpSpec("create_ticket", "create_issue", "external_send", reconcile="find_ticket", permission="update_record"),
            OpSpec("add_comment", "create_comment", "external_send", permission="update_record"),
        ]
        super().__init__("linear", scope, transport, ops, **kw)

    def create_args(self, kind: str, title: str, body: str, marker: str, extra: dict[str, Any]) -> dict[str, Any]:
        return {"title": title, "team": self.team, "description": body}

    def comment_args(self, ref: str, text: str) -> dict[str, Any]:
        return {"issueId": ref, "body": text}

    def find_args(self, marker: str) -> dict[str, Any]:
        return {"query": marker, "team": self.team, "limit": 5}

    def confirms(self, item: dict[str, Any], marker: str) -> bool:
        text = f"{item.get('description', '')}\n{item.get('title', '')}"
        return marker in text  # list_issues text search is fuzzy: only an exact marker line counts as "already created"
