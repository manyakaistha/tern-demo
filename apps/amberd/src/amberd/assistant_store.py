"""Assistant state in the harness's single-owner SQLite database."""

from datetime import datetime, timezone
import json
import re
from difflib import SequenceMatcher
from uuid import uuid4

from amber_harness.core import EngineError

from amberd import assistant_outcomes as outcomes

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS assistant_threads(
        id TEXT PRIMARY KEY, tenant TEXT NOT NULL, actor TEXT NOT NULL,
        title TEXT NOT NULL, updated_at TEXT NOT NULL, job_id TEXT, preview TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS assistant_threads_owner
        ON assistant_threads(tenant, actor, updated_at DESC)""",
    """CREATE TABLE IF NOT EXISTS assistant_messages(
        id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES assistant_threads(id) ON DELETE CASCADE,
        role TEXT NOT NULL, content TEXT NOT NULL, input_mode TEXT, created_at TEXT NOT NULL,
        page TEXT NOT NULL, jobs TEXT NOT NULL, reply TEXT)""",
    """CREATE INDEX IF NOT EXISTS assistant_messages_thread ON assistant_messages(thread_id)""",
    """CREATE TABLE IF NOT EXISTS assistant_actions(
        id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES assistant_threads(id) ON DELETE CASCADE,
        action TEXT NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT, review TEXT)""",
    """CREATE INDEX IF NOT EXISTS assistant_actions_thread ON assistant_actions(thread_id, state)""",
    """CREATE TABLE IF NOT EXISTS assistant_routines(
        id TEXT PRIMARY KEY, tenant TEXT NOT NULL, actor TEXT NOT NULL,
        title TEXT NOT NULL, prompt TEXT NOT NULL, uses INTEGER NOT NULL, last_used TEXT NOT NULL,
        source TEXT NOT NULL, page TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS assistant_routines_owner ON assistant_routines(tenant, actor)""",
    """CREATE TABLE IF NOT EXISTS assistant_maintenance(task TEXT PRIMARY KEY, ran_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS assistant_settings(
        tenant TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, updated_by TEXT, updated_at REAL,
        PRIMARY KEY(tenant, key))""",
    """CREATE TABLE IF NOT EXISTS assistant_settings_log(
        tenant TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, changed_by TEXT, changed_at REAL NOT NULL,
        detail TEXT NOT NULL)""",
)


def install(c):
    for statement in _SCHEMA:
        c.execute(statement)


def now():
    return datetime.now(timezone.utc).isoformat()


def identifier():
    return uuid4().hex


def short(text, limit):
    return " ".join(text.split())[:limit]


def thread(c, owner, thread_id):
    row = c.execute(
        "SELECT * FROM assistant_threads WHERE tenant=? AND actor=? AND id=?", (*owner, thread_id)
    ).fetchone()
    if row is None:
        raise EngineError("NOT_FOUND", "Conversation not available")
    return row


def threads(c, owner, visible, limit):
    rows = c.execute(
        "SELECT * FROM assistant_threads WHERE tenant=? AND actor=? ORDER BY updated_at DESC, id",
        owner,
    )
    result = []
    for row in rows:
        if row["job_id"] and visible is not None and row["job_id"] not in visible:
            continue
        result.append({k: row[k] for k in ("id", "title", "updated_at", "job_id", "preview")})
        if len(result) == limit:
            break
    return result


def messages(c, owner, thread_id, visible, *, history=False):
    thread(c, owner, thread_id)
    rows = c.execute(
        "SELECT * FROM assistant_messages WHERE thread_id=? ORDER BY rowid DESC" + (" LIMIT 20" if history else ""),
        (thread_id,),
    ).fetchall()
    result = []
    for row in reversed(rows):
        if visible is not None and not set(json.loads(row["jobs"])) <= visible:
            continue
        message = {k: row[k] for k in ("role", "content")}
        if not history:
            message.update(id=row["id"], created_at=row["created_at"])
            if row["input_mode"]:
                message["input_mode"] = row["input_mode"]
            if row["reply"]:
                reply = json.loads(row["reply"])
                if "guard" not in reply:
                    outcomes.guard_reply(reply, {"details": {}, "page_context": {}})
                    reply["outcome"] = (
                        outcomes.receipt_outcome(reply["executed"][0]) if reply.get("executed") else outcomes.outcome()
                    )
                    message["content"] = reply["summary"]
                executed = list(reply.get("executed") or [])
                seen_action_ids = {
                    item.get("action_id")
                    for item in executed
                    if isinstance(item, dict) and item.get("action_id")
                }
                new_receipts = []
                for action in reply["actions"]:
                    current = c.execute(
                        "SELECT state, review, receipt FROM assistant_actions WHERE id=?",
                        (action["id"],),
                    ).fetchone()
                    if current:
                        action["state"] = "expired" if current["state"] == "confirming" else current["state"]
                        if current["review"]:
                            reply.setdefault("review", json.loads(current["review"]))
                        if current["receipt"]:
                            receipt = json.loads(current["receipt"])
                            action["receipt"] = receipt
                            if receipt.get("action_id") not in seen_action_ids:
                                executed.append(receipt)
                                if receipt.get("action_id"):
                                    seen_action_ids.add(receipt["action_id"])
                            new_receipts.append(receipt)
                if executed:
                    reply["executed"] = executed
                if new_receipts:
                    reply["outcome"] = next(
                        (out for r in executed if (out := outcomes.receipt_outcome(r))["kind"] != "none"),
                        outcomes.receipt_outcome(executed[0]),
                    )
                message["reply"] = reply
        result.append(message)
    return result


def create_thread(c, owner, thread_id, message, page):
    c.execute(
        "INSERT INTO assistant_threads VALUES (?, ?, ?, ?, ?, ?, ?)",
        (thread_id, *owner, short(message, 80), now(), page.get("job_id"), short(message, 160)),
    )


def save_turn(c, owner, thread_id, message, input_mode, reply, jobs, routine_id=None):
    thread(c, owner, thread_id)
    timestamp = now()
    page = json.dumps(reply["page_context"])
    c.executemany(
        "INSERT INTO assistant_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            (identifier(), thread_id, "user", message, input_mode, timestamp, page, json.dumps([]), None),
            (reply["message_id"], thread_id, "assistant", reply["summary"], None, timestamp, page,
             json.dumps(sorted(jobs)), json.dumps(reply)),
        ),
    )
    c.execute("UPDATE assistant_threads SET updated_at=?, preview=? WHERE id=?",
              (timestamp, short(message, 160), thread_id))
    if routine_id:
        c.execute(
            "UPDATE assistant_routines SET uses=uses+1, last_used=? WHERE tenant=? AND actor=? AND id=?",
            (timestamp, *owner, routine_id),
        )


def action_thread(c, owner, action_id):
    return c.execute(
        """SELECT a.thread_id FROM assistant_actions a JOIN assistant_threads t ON t.id=a.thread_id
           WHERE t.tenant=? AND t.actor=? AND a.id=?""", (*owner, action_id),
    ).fetchone()


def action_row(c, owner, thread_id, action_id):
    thread(c, owner, thread_id)
    row = c.execute("SELECT * FROM assistant_actions WHERE id=? AND thread_id=?", (action_id, thread_id)).fetchone()
    if row is None:
        raise EngineError("NOT_FOUND", "Action not available")
    return row


def setting(c, tenant, key):
    return c.execute("SELECT * FROM assistant_settings WHERE tenant=? AND key=?", (tenant, key)).fetchone()


def settings(c, key):
    return c.execute("SELECT * FROM assistant_settings WHERE key=?", (key,)).fetchall()


def put_setting(c, tenant, key, value, by, at):
    c.execute(
        """INSERT INTO assistant_settings VALUES (?, ?, ?, ?, ?) ON CONFLICT(tenant, key)
           DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (tenant, key, value, by, at),
    )


def in_view(action, visible):
    """Connector actions carry no job: they are scoped by their owner's thread, not by job visibility."""
    return visible is None or not action.get("job_id") or action["job_id"] in visible


def pending_money(c, owner, thread_id):
    thread(c, owner, thread_id)
    return c.execute(
        """SELECT id, action FROM assistant_actions WHERE thread_id=? AND state='staged'
           AND json_extract(action, '$.money')=1""", (thread_id,)
    ).fetchall()


def claim_money_turn(c, owner, thread_id, confirm, visible):
    pending = pending_money(c, owner, thread_id)
    candidate = pending[0] if confirm and len(pending) == 1 else None
    if candidate and in_view(json.loads(candidate["action"]), visible):
        # Consume the stage before authorizing/resolving asynchronously. Only this
        # turn can use the reservation, and the resolver still checks the packet.
        c.execute("UPDATE assistant_actions SET state='confirming' WHERE id=?", (candidate["id"],))
        return candidate["id"], []
    c.executemany("UPDATE assistant_actions SET state='expired' WHERE id=?", [(row["id"],) for row in pending])
    return None, [
        action | {"state": "expired"} for action in (json.loads(row["action"]) for row in pending)
        if in_view(action, visible)
    ]


def expire_confirmation(c, action_id):
    c.execute("UPDATE assistant_actions SET state='expired' WHERE id=? AND state='confirming'", (action_id,))


def issue_action(c, thread_id, action, binding):
    # Reuse the exact reviewed packet. A refreshed, changed packet receives its own ID.
    action = {**action, "state": "available", "id": identifier()}
    encoded = json.dumps(binding, sort_keys=True)
    row = c.execute(
        """SELECT action, state FROM assistant_actions WHERE thread_id=? AND binding=?
           AND json_extract(action, '$.kind')=? AND state IN ('available', 'staged')""",
        (thread_id, encoded, action["kind"]),
    ).fetchone()
    if row:
        return json.loads(row["action"]) | {"state": row["state"]}
    c.execute("INSERT INTO assistant_actions(id, thread_id, action, binding, state) VALUES (?, ?, ?, ?, 'available')",
              (action["id"], thread_id, json.dumps(action), encoded))
    return action


_STOP_WORDS = {"a", "an", "the", "please", "me", "can", "could", "you", "tern", "amber", "to", "for", "of", "my"}


def normalize(prompt):
    return " ".join(word for word in re.findall(r"\w+", prompt.casefold()) if word not in _STOP_WORDS)


def similar(first, second):
    return bool(first and second) and (
        first == second or SequenceMatcher(None, first, second, autojunk=False).ratio() >= 0.85
    )


def routines(c, owner):
    return c.execute(
        "SELECT * FROM assistant_routines WHERE tenant=? AND actor=? ORDER BY last_used DESC, id",
        owner,
    ).fetchall()


def routine_view(row):
    return {k: row[k] for k in ("id", "title", "prompt", "uses", "last_used", "source")}


def routine_visible(row, visible):
    job_id = json.loads(row["page"]).get("job_id")
    return not job_id or visible is None or job_id in visible


def match_routine(c, owner, message, page):
    normalized = normalize(message)
    return next(
        (row["id"] for row in routines(c, owner)
         if json.loads(row["page"]).get("job_id") == page.get("job_id")
         and similar(normalized, normalize(row["prompt"]))),
        None,
    )


def detect(c, owner, visible=None):
    groups = []
    existing = [(normalize(row["prompt"]), json.loads(row["page"]).get("job_id"))
                for row in routines(c, owner)]
    rows = c.execute(
        """SELECT m.content, m.created_at, m.page FROM assistant_messages m
           JOIN assistant_threads t ON m.thread_id=t.id
           WHERE t.tenant=? AND t.actor=? AND m.role='user'
           ORDER BY m.rowid DESC LIMIT 1000""",
        owner,
    )
    for row in rows:
        prompt = normalize(row["content"])
        job = json.loads(row["page"]).get("job_id")
        if (len(prompt.split()) < 3 or len(row["content"]) > 500
                or (job and visible is not None and job not in visible)):
            continue
        group = next((group for group in groups if group[1] == job and similar(prompt, group[0])), None)
        if group is None:
            if any(job == previous_job and similar(prompt, previous_prompt)
                   for previous_prompt, previous_job in existing):
                continue
            groups.append([prompt, job, row, 1])
        else:
            group[3] += 1
    created = 0
    for _, _, row, count in groups:
        if count >= 3:
            c.execute(
                "INSERT INTO assistant_routines VALUES (?, ?, ?, ?, ?, ?, ?, 'detected', ?)",
                (identifier(), *owner, short(row["content"], 80), row["content"], count, row["created_at"], row["page"]),
            )
            created += 1
    return created
