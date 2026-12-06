"""Verify agentic chat over HTTP against a disposable, freshly seeded Tern demo.

A successful run approves the Cobalt review and creates a demo PO draft.
Use --token or a private --demo-log containing an unmasked AMBER_TOKEN=... line.
The demo's ordinary console output masks the token.
"""

from __future__ import annotations

import argparse
import errno
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ASSISTANT = "/api/assistant"
STAGE_PROMPT = "Stage the Cobalt Switchgear approval. Show the current evidence and tell me what confirming will do."
ROUTINE_PROMPTS = (
    "Check open procurement requests",
    "Please check the open procurement requests",
    "Could you check open procurement requests?",
)


class CheckFailed(Exception):
    pass


class ProviderUnavailable(Exception):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def segment(value):
    return quote(value, safe="")


def token_from_log(path):
    pattern = r"""^\s*(?:export\s+)?AMBER_TOKEN\s*[:=]\s*["']?([A-Za-z0-9._~+/=-]+)["']?\s*$"""
    matches = re.findall(pattern, path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    for token in reversed(matches):
        if "..." not in token:
            return token
    raise ValueError("No unmasked AMBER_TOKEN assignment in the demo log. Supply --token or a private launch log.")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LiveApi:
    def __init__(self, base, token):
        self.base = base
        self.token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.exchanges = []

    def escape_token(self, value):
        if isinstance(value, str):
            # Replace the full bearer even if a server echoes it in a response or error.
            return value.replace(self.token, "[REDACTED]")
        if isinstance(value, list):
            return [self.escape_token(item) for item in value]
        if isinstance(value, dict):
            return {self.escape_token(key): self.escape_token(item) for key, item in value.items()}
        return value

    def request(self, method, path, body=None, *, expected=200, timeout=105):
        exchange = {"at": utc_now(), "method": method, "path": path}
        self.exchanges.append(exchange)
        data = None
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if body is not None:
            exchange["request"] = body
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            try:
                response = self.opener.open(request, timeout=timeout)
            except HTTPError as exc:
                response = exc
            with response:
                status = response.status
                raw = response.read().decode("utf-8", errors="replace")
        except OSError as exc:
            exchange["transport_error"] = str(exc)
            raise
        exchange["status"] = status
        try:
            payload = json.loads(raw)
        except ValueError:
            exchange["response_text"] = raw
            raise CheckFailed(f"{method} {path} returned HTTP {status} with a non-JSON body") from None
        exchange["response"] = payload
        if (path == f"{ASSISTANT}/chat" and status == 503 and isinstance(payload, dict)
                and isinstance(payload.get("error"), dict)
                and isinstance(payload["error"].get("message"), str)):
            raise ProviderUnavailable(payload["error"]["message"])
        check(status == expected, f"{method} {path}: expected HTTP {expected}, got {status}")
        return payload


@dataclass
class Effects:
    entries: dict
    drafted: int
    issued: int
    po_numbers: set

    def counts(self):
        return {
            "ledger_entries": len(self.entries),
            "drafted": self.drafted,
            "issued": self.issued,
            "purchase_orders": len(self.po_numbers),
        }


class Verification:
    def __init__(self, api, args):
        self.api = api
        self.args = args
        self.steps = {}
        self.provider = None
        self.turns = []
        self.job_id = self.request_id = self.thread_id = self.action_id = None
        self.before_voice = self.after_typed = None

    def save(self, name, value):
        value = self.api.escape_token(value)
        (self.args.out / name).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")

    def step(self, number, name, verify, requires=()):
        self.api.exchanges = []
        filename = f"{number:02d}-{name}.json"
        step = {"step": number, "name": name, "transcript": filename}
        blocked = [i for i in requires if self.steps[i]["status"] != "PASS"]
        try:
            if blocked:
                raise ProviderUnavailable(f"Prerequisite steps did not pass: {blocked}")
            step["observed"] = verify()
            step["status"] = "PASS"
        except ProviderUnavailable as exc:
            step.update(status="UNAVAILABLE", reason=str(exc))
        except (CheckFailed, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            step.update(status="FAIL", reason=str(exc))
        self.steps[number] = step
        self.save(filename, {**step, "exchanges": self.api.exchanges})
        reason = f" — {step['reason']}" if "reason" in step else ""
        print(self.api.escape_token(f"{number:02d} {name}: {step['status']}{reason}"), flush=True)

    def brief(self):
        deadline = time.monotonic() + self.args.review_timeout
        while True:
            try:
                payload = self.api.request(
                    "GET", f"{ASSISTANT}/brief", timeout=min(5, max(0.1, deadline - time.monotonic()))
                )
            except URLError as exc:
                if not isinstance(exc.reason, OSError) or exc.reason.errno != errno.ECONNREFUSED:
                    raise
            else:
                self.provider = payload.get("status", {}).get("chat", {}).get("provider")
                reviews = [
                    review for review in payload["requests"]
                    if review["status"] == "OPEN"
                    and review["trigger_type"] == "IRREVERSIBLE_ACTION"
                    and (
                        "cobalt" in str(review.get("display_title", "")).casefold()
                        or review.get("title") == "Approve V-C Rev A"
                    )
                ]
                check(len(reviews) <= 1, "Multiple open Cobalt award reviews. Use a fresh demo.")
                if reviews:
                    self.job_id, self.request_id = reviews[0]["job_id"], reviews[0]["hitl_id"]
                    check(self.job_id and self.request_id, "Cobalt review is missing its job or request ID")
                    return {"job_id": self.job_id, "request_id": self.request_id, "title": reviews[0]["title"]}
            remaining = deadline - time.monotonic()
            check(remaining > 0, "Timed out waiting for the pending Cobalt award in the assistant brief")
            time.sleep(min(1, remaining))

    def chat(self, message, mode="text", *, thread=None, page=None):
        body = {"message": message, "input_mode": mode, "page_context": page or {"view": "chat"}}
        if thread is not None:
            body["thread_id"] = thread
        reply = self.api.request("POST", f"{ASSISTANT}/chat", body)
        for key in ("thread_id", "message_id"):
            check(isinstance(reply.get(key), str) and reply[key], f"Chat reply is missing {key}")
        if thread is not None:
            check(reply["thread_id"] == thread, "Reply belongs to the wrong thread")
        return reply

    def outcome(self, reply, kind=None, receipt_ids=()):
        if not self.args.expect_outcome:
            return
        outcome = reply.get("outcome")
        check(isinstance(outcome, dict), "Expected an outcome object")
        check(isinstance(outcome.get("text"), str), "Outcome is missing its text")
        check(isinstance(outcome.get("receipt_ids"), list), "Outcome is missing receipt_ids")
        if kind is not None:
            check(outcome.get("kind") == kind, f"Expected outcome kind {kind}, got {outcome.get('kind')}")
        else:
            check(isinstance(outcome.get("kind"), str) and outcome["kind"], "Outcome kind is missing")
        check(set(outcome["receipt_ids"]) == set(receipt_ids), "Outcome references the wrong receipts")

    def request_cobalt_action(self):
        page = {"job_id": self.job_id, "request_id": self.request_id, "view": "chat"}
        reply = self.chat(STAGE_PROMPT, page=page)
        matches = [
            action for action in reply["actions"]
            if action["money"] is True and action["kind"] == "approve"
            and action.get("job_id") == self.job_id and action.get("request_id") == self.request_id
        ]
        check(len(matches) == 1 and matches[0].get("id"), "Chat did not return one money approval for Cobalt")
        suggestions = reply.get("suggestions")
        check(isinstance(suggestions, list) and suggestions and all(
            item.get("label") and item.get("prompt") for item in suggestions
        ), "Chat is missing suggestions with labels and prompts")
        check(isinstance(reply.get("spoken_summary"), str) and reply["spoken_summary"].strip(),
              "Chat is missing a spoken summary")
        check(not reply.get("executed"), "The request to stage already executed an action")
        self.outcome(reply, "staged" if matches[0]["state"] == "staged" else "none")
        return reply, matches[0]

    def request_approval(self):
        reply, action = self.request_cobalt_action()
        self.thread_id, self.action_id = reply["thread_id"], action["id"]
        self.turns.append((STAGE_PROMPT, "text", reply["message_id"]))
        return {"thread_id": self.thread_id, "action_id": self.action_id, "action_state": action["state"],
                "suggestions": len(reply["suggestions"])}

    def post_stage(self, thread, action):
        reply = self.api.request(
            "POST", f"{ASSISTANT}/actions/{segment(action)}/stage", {"thread_id": thread}
        )
        record = reply["action"]
        check(record["id"] == action and record["state"] == "staged" and record["money"] is True,
              "Stage did not return the selected money action in staged state")
        check(reply["review"]["facts"] and reply["review"]["consequence"], "Stage is missing the review facts or consequence")
        self.outcome(reply, "staged")
        return {"action_id": action, "state": record["state"]}

    def effects(self):
        path = f"/api/jobs/{segment(self.job_id)}"
        rows = self.api.request("GET", path + "/ledger", timeout=5)["entries"]
        completion = self.api.request("GET", path + "/completion", timeout=5)
        entries = {row["idem_key"]: row for row in rows}
        po_numbers = {row["po_number"] for row in completion["purchase_orders"]}
        check(len(entries) == len(rows), "Ledger returned duplicate idempotency keys")
        check(len(po_numbers) == len(completion["purchase_orders"]), "Completion returned duplicate PO numbers")
        drafted = completion["states"]["drafted"]
        issued = completion["states"]["issued"]
        check(type(drafted["count"]) is int and type(issued["count"]) is int, "Completion is missing effect counts")
        return Effects(entries, drafted["count"], issued["count"], po_numbers)

    def unchanged(self, baseline):
        # An erroneous approval can enqueue a write that commits after its HTTP response.
        deadline = time.monotonic() + 2
        while True:
            after = self.effects()
            check(after == baseline, f"Unexpected ledger or PO change: {baseline.counts()} -> {after.counts()}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return after.counts()
            time.sleep(min(0.5, remaining))

    def confirm(self, mode):
        reply = self.chat("confirm", mode, thread=self.thread_id)
        self.turns.append(("confirm", mode, reply["message_id"]))
        return reply

    def voice(self):
        self.before_voice = self.effects()
        reply = self.confirm("voice")
        check(not reply.get("executed"), "Voice confirmation returned an execution receipt")
        after = self.unchanged(self.before_voice)
        self.outcome(reply, "none")
        return {"before": self.before_voice.counts(), "after": after}

    def typed(self):
        before = self.effects()
        check(before == self.before_voice, "Ledger or PO effects changed after voice and before typed confirmation")
        reply = self.confirm("text")
        receipts = reply.get("executed")
        check(isinstance(receipts, list) and len(receipts) == 1, "Typed confirmation did not return exactly one receipt")
        receipt = receipts[0]
        check(
            receipt["action_id"] == self.action_id and receipt["hitl_id"] == self.request_id
            and receipt["job_id"] == self.job_id and receipt["kind"] == "approve" and receipt["status"] == "APPROVED",
            "The approval receipt does not match the staged Cobalt request",
        )
        dispatch = receipt["dispatch_receipts"]
        check(len(dispatch) == 1 and dispatch[0].get("receipt_id"), "Expected one PO draft dispatch receipt")
        self.outcome(reply, "approved", [dispatch[0]["receipt_id"]])

        deadline = time.monotonic() + self.args.effect_timeout
        while True:
            after = self.effects()
            check(before.entries.keys() <= after.entries.keys(), "Typed confirmation removed existing ledger entries")
            added = after.entries.keys() - before.entries.keys()
            check(len(added) <= 1 and after.drafted <= before.drafted + 1, "Typed confirmation produced duplicate effects")
            check(after.issued == before.issued, "Approval issued a PO instead of creating only a draft")
            if added and after.drafted == before.drafted + 1:
                row = after.entries[next(iter(added))]
                if row["status"] == "COMMITTED" and row["external_ref"] in after.po_numbers - before.po_numbers:
                    break
            remaining = deadline - time.monotonic()
            check(remaining > 0, "Timed out waiting for one committed PO draft in the ledger and completion")
            time.sleep(min(0.5, remaining))

        check(row["action"] == "create_po_draft" and row["mode"] == "DRAFT"
              and row["node_id"] == dispatch[0]["effect_node_id"]
              and row["request_hash"] == dispatch[0]["request_hash"],
              "The ledger effect does not match the approval's PO draft receipt")
        check(after.po_numbers == before.po_numbers | {row["external_ref"]}, "Expected exactly one new PO")
        if self.args.expect_outcome:
            text = reply["outcome"]["text"]
            check(all(fact in text for fact in (
                row["external_ref"], "Cobalt Switchgear Co.", "$1,329,000",
                "drafted, unissued, supplier not notified",
            )), "The outcome does not describe the committed Cobalt draft")
        self.after_typed = after
        return {"before": before.counts(), "after": after.counts(),
                "receipt_id": dispatch[0]["receipt_id"], "po_number": row["external_ref"]}

    def replay(self):
        error = self.api.request(
            "POST", f"{ASSISTANT}/actions/{segment(self.action_id)}/execute",
            {"thread_id": self.thread_id, "input_mode": "text", "confirm": True}, expected=409,
        )
        check(error["error"]["code"] == "STALE", "Replay did not return error code STALE")
        return {"http_status": 409, "code": "STALE", "before": self.after_typed.counts(),
                "after": self.unchanged(self.after_typed)}

    def thread_detail(self, thread):
        detail = self.api.request("GET", f"{ASSISTANT}/threads/{segment(thread)}")
        check(detail["id"] == thread, "Thread detail returned a different thread")
        return detail["messages"]

    def history(self):
        threads = self.api.request("GET", f"{ASSISTANT}/threads")
        check(any(row["id"] == self.thread_id for row in threads), "Thread is missing from the thread list")
        messages = self.thread_detail(self.thread_id)
        for message, mode, reply_id in self.turns:
            index = next((i for i, row in enumerate(messages) if row["id"] == reply_id), None)
            check(index is not None and index > 0, "Chat reply is missing from the persisted history")
            previous, reply = messages[index - 1:index + 1]
            check(reply["role"] == "assistant" and previous["role"] == "user"
                  and previous["content"] == message and previous["input_mode"] == mode,
                  "Persisted user and assistant messages do not match the submitted turn")
        return {"thread_id": self.thread_id, "messages": len(messages), "verified_turns": len(self.turns)}

    def routines(self):
        path = f"{ASSISTANT}/routines"
        old_ids = {row["id"] for row in self.api.request("GET", path)}
        for prompt in ROUTINE_PROMPTS:
            reply = self.chat(prompt)
            check(not reply.get("executed"), "Read-only routine prompt executed an action")
            self.outcome(reply, "none")
        detected = self.api.request("POST", path + "/detect", {})
        new = [row for row in self.api.request("GET", path) if row["id"] not in old_ids]
        check(len(new) == 1, f"Expected one new saved routine, got {len(new)}")
        routine = new[0]
        check(routine["source"] == "detected" and routine["uses"] == 3 and routine["prompt"] in ROUTINE_PROMPTS,
              "New routine does not represent the three procurement prompts")
        return {"created_by_detect": detected["created"], "routine_id": routine["id"], "uses": routine["uses"]}

    def expiry(self):
        before = self.effects()
        reply, action = self.request_cobalt_action()
        thread, action_id = reply["thread_id"], action["id"]
        check(thread != self.thread_id and action_id != self.action_id, "Expiry requires a separate action and thread")
        self.post_stage(thread, action_id)
        unrelated = self.chat("Which other jobs need more information?", thread=thread)
        check(not unrelated.get("executed"), "An unrelated typed message executed an action")

        def require_expired():
            states = [
                current["state"]
                for message in self.thread_detail(thread)
                for current in message.get("reply", {}).get("actions", [])
                if current["id"] == action_id
            ]
            check(states and set(states) == {"expired"}, f"Expected the staged action to be expired, got {states}")

        # Check persisted expiry before sending confirm so an old backend cannot approve the shared demo review.
        require_expired()
        confirm = self.chat("confirm", thread=thread)
        check(not confirm.get("executed"), "Typed confirmation executed an expired action")
        self.outcome(confirm, "none")
        require_expired()
        return {"action_id": action_id, "state": "expired", "before": before.counts(), "after": self.unchanged(before)}

    def run(self):
        started_at = utc_now()
        self.step(1, "brief", self.brief)
        self.step(2, "chat-money-action", self.request_approval, (1,))
        self.step(3, "stage", lambda: self.post_stage(self.thread_id, self.action_id), (2,))
        # Use a separate thread while the same Cobalt ticket is still open.
        if self.args.expect_expiry:
            self.step(9, "expiry", self.expiry, (3,))
        self.step(4, "voice-confirm", self.voice, (3,))
        self.step(5, "typed-confirm", self.typed, (4,))
        self.step(6, "stale-replay", self.replay, (5,))
        self.step(7, "thread-history", self.history, (2,))
        self.step(8, "routine-detection", self.routines)
        steps = [self.steps[i] for i in sorted(self.steps)]
        accepted = {"PASS", "UNAVAILABLE"} if self.args.allow_unavailable else {"PASS"}
        exit_code = int(any(step["status"] not in accepted for step in steps))
        self.save("report.json", {
            "base": self.api.base,
            "provider": self.provider,
            "started_at": started_at,
            "finished_at": utc_now(),
            "expect_expiry": self.args.expect_expiry,
            "expect_outcome": self.args.expect_outcome,
            "allow_unavailable": self.args.allow_unavailable,
            "exit_code": exit_code,
            "steps": steps,
        })
        return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Amberd origin, e.g. http://127.0.0.1:8880")
    auth = parser.add_mutually_exclusive_group(required=True)
    auth.add_argument("--token", help="Amber bearer token")
    auth.add_argument("--demo-log", type=Path, help="Private launch log with an AMBER_TOKEN assignment")
    parser.add_argument("--out", type=Path, required=True, help="Output directory for report.json and step transcripts")
    parser.add_argument("--review-timeout", type=int, default=90, help="Seconds to wait for the Cobalt review")
    parser.add_argument("--effect-timeout", type=int, default=30, help="Seconds to wait for the committed draft")
    parser.add_argument("--allow-unavailable", action="store_true", help="Allow provider-unavailable steps to exit zero")
    parser.add_argument("--expect-expiry", action="store_true", help="Verify expiry in a second thread before approval")
    parser.add_argument("--expect-outcome", action="store_true", help="Require structured outcome fields")
    args = parser.parse_args()
    base = urlsplit(args.base)
    if (base.scheme not in {"http", "https"} or not base.hostname or base.path not in {"", "/"}
            or base.username is not None or base.query or base.fragment):
        parser.error("--base must be an HTTP(S) origin without credentials, path, query or fragment")
    if args.review_timeout <= 0 or args.effect_timeout <= 0:
        parser.error("Timeouts must be positive")
    try:
        token = token_from_log(args.demo_log) if args.demo_log else args.token
        if not token or any(ch.isspace() for ch in token):
            raise ValueError("A nonempty bearer token without whitespace is required")
        args.out.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return Verification(LiveApi(args.base.rstrip("/"), token), args).run()


if __name__ == "__main__":
    sys.exit(main())
