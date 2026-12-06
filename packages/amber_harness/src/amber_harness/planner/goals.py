"""Ground structured planner fields in the goal text before compiling."""
from __future__ import annotations

import re
from datetime import date
from time import perf_counter
from typing import Any

from amber_schemas.validate import _ref_closure
from jsonschema import Draft202012Validator

from amber_harness.llm import LlmUnavailable

_FIELD_TYPES = {
    "package_id": "string", "spec_section": "string", "budget_cap_usd": "integer",
    "order_by_date": "string", "required_on_site_date": "string", "vendor_pool": "array",
}


def goal_validator() -> Draft202012Validator:
    defs = _ref_closure("GoalSpec")
    return Draft202012Validator({**defs["GoalSpec"], "$defs": defs},
                                format_checker=Draft202012Validator.FORMAT_CHECKER)


_CLI_MISSING = "CLI not found on PATH"  # amber_specialist_common.cli_providers.resolve_binary's message
_DATE_FIELDS = frozenset({"order_by_date", "required_on_site_date"})


def _grounded(name: str, value: Any, text: str) -> bool:
    if name == "budget_cap_usd":
        # Decimals are captured so "$250.50" can never ground a cap of 250.
        return any(float(n.replace(",", "")) == value for n in re.findall(r"\$\s*(\d[\d,]*(?:\.\d+)?)", text))
    if name in _DATE_FIELDS:
        # Only an ISO date copied from the request grounds a date field; "May 10" stays unresolved.
        try:
            return isinstance(value, str) and date.fromisoformat(value).isoformat() == value and value in text
        except ValueError:
            return False
    if name == "vendor_pool":
        return bool(value) and all(re.search(rf"(?<![\w-]){re.escape(v)}(?![\w-])", text, re.I) for v in value)
    return isinstance(value, str) and bool(value) and value.casefold() in text.casefold()


# Catalog operations a recognised-but-unsupported intent would need. The admission layer diffs these against the
# real tool registry, so a gap ticket names exactly what is missing (R-01) instead of guessing a plan.
INTENT_CATALOG_NEEDS: dict[str, list[str]] = {
    "chase_delivery_confirmations": ["mcp-erp.list_purchase_orders", "mcp-erp.get_delivery_confirmation"],
}

_NOUN_ORDERS = re.compile(r"\b(?:purchase|work|change|sales|standing|open|existing)\s+orders?\b|\bPOs?\b", re.I)
_SUBMITTAL_CHASE = re.compile(
    r"\b(?:chase|chasing|overdue|late|behind|past due|follow[- ]?up|remind\w*|nudg\w+|expedit\w+|escalat\w+|outstanding"
    r"|pending|still waiting|missing)\b"
    r"|\b(?:ha(?:ve|s)n'?t|not|never)\s+(?:yet\s+)?(?:been\s+)?(?:received|returned|submitted|responded|approved)\b")
# A negation cue within two words (no punctuation between) before an action verb cancels that verb:
# "do not procure this package", "don't buy it yet", "no need to order", "hold off on purchasing", "never chase".
_NEG_CUE = (r"\b(?:do\s+not|don'?t|dont|never|not|no\s+need\s+to|no\s+longer|need\s+not|without|avoid\w*|stop|cancel\w*|skip\w*"
            r"|hold(?:ing)?\s+off(?:\s+on)?|shouldn'?t|should\s+not|must\s+not|mustn'?t|won'?t|will\s+not|isn'?t\s+to|not\s+to)"
            r"(?:\s+[\w'-]+){0,2}?\s+")
_CHASE_VERBS = r"(?:chase|chasing|follow[- ]?up|remind|nudg|expedit|escalat)\w*\b"
_NEGATION = re.compile(_NEG_CUE + r"(?:procure|purchas|buy|bought|order|acquire|rfq)\w*\b|" + _NEG_CUE + _CHASE_VERBS)
# a negated chase verb disowns the rest of its clause too ("do not chase the late submittals")
_NEG_CHASE_CLAUSE = re.compile(_NEG_CUE + _CHASE_VERBS + r"[^.;!?]*")
_DELIVERY_CONFIRM = re.compile(
    r"\bdelivery\s+confirmations?\b|\bconfirm(?:ed|ing)?\s+(?:the\s+)?(?:delivery|ship(?:ping)?\s+dates?)\b"
    r"|\b(?:ship|delivery)\s+date\s+confirmations?\b|\bwithout\s+a\s+confirmed\s+(?:ship|delivery)\b")
_ACQUIRE = re.compile(r"\b(?:procure\w*|purchas\w*|buy|bought|order(?:ed|ing)?|acquire)\b")
_PLACE_ORDER = re.compile(r"\bplace\s+(?:an?|the)\s+order\b")
_NOT_ACQUIRE = re.compile(r"\border\s+(?:status|confirmation|number|history|of magnitude)\b"
                          r"|\b(?:the|of|an?|in|this|that|their|our)\s+orders?\b")
_PACKAGE = re.compile(r"\bpackages?\b")
_BUDGET = re.compile(r"\bwithin\s+(?:a\s+)?budget\b|\bbudget\s+(?:of\s+)?(?:\$|x\b|usd)|\bunder\s+\$"
                     r"|\bbudget\s+(?:cap(?:ped)?\s+)?(?:at\s+)?\$|\bcapped\s+at\s+\$|\bnot\s+to\s+exceed\s+\$")
_BY_DATE = re.compile(r"\b(?:by|before)\s+\d{4}-\d{2}-\d{2}\b")
_RFQ = re.compile(r"\brfqs?\b|\brequests?\s+(?:for\s+)?quot(?:e|ation)s?\b|\bsolicit\w*\s+(?:bids|quot\w+)\b")


def classify_job_type(text: str) -> str:
    """Deterministic intent: ``chase_late_submittals`` | ``procure_package`` | ``chase_delivery_confirmations`` |
    ``generic``. A delivery-confirmation chase mentions purchase orders but is not a procurement (R-04), and
    "get/order the ... package ... by DATE within budget" is one (R-58)."""
    # A negated instruction ("do not procure this package", "no need to chase") is not an instruction at all.
    low = _PLACE_ORDER.sub("procure", text.casefold())
    # a negated chase verb disowns the rest of its clause too ("do not chase the late submittals")
    low = _NEG_CHASE_CLAUSE.sub(" ", low)
    low = _NEGATION.sub(" ", low)
    if "submittal" in low and _SUBMITTAL_CHASE.search(low):
        return "chase_late_submittals"
    if _DELIVERY_CONFIRM.search(low):
        return "chase_delivery_confirmations"
    # "open purchase orders" / "the order status" are nouns, not an instruction to buy
    bare = _NOT_ACQUIRE.sub(" ", _NOUN_ORDERS.sub(" ", low).casefold())
    if _ACQUIRE.search(bare) and (_PACKAGE.search(bare) or _BUDGET.search(bare) or _BY_DATE.search(bare)):
        return "procure_package"
    if _RFQ.search(bare) and _PACKAGE.search(bare):
        return "procure_package"
    if re.search(r"\bprocure\w*", bare):
        return "procure_package"
    if re.search(r"\bget\b", bare) and _PACKAGE.search(bare) and _BUDGET.search(bare):
        return "procure_package"
    return "generic"


_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
     "december"], 1)}
_ORDER_BY_ISO = re.compile(r"\b(?:order(?:ed|ing)?|placed?|get\s+it)?\s*\bby\s+(\d{4}-\d{2}-\d{2})\b")
_ORDER_BY_TEXT = re.compile(r"\bby\s+(?:the\s+)?([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
_MONEY = re.compile(r"(?:\$\s*(\d[\d,]*(?:\.\d+)?)|\b(\d[\d,]*(?:\.\d+)?))\s*(million|thousand|mm|m|k)?\b(?:\s*(?:usd|dollars))?")
_BUDGET_CUE = re.compile(r"\b(?:budget|cap(?:ped)?|not\s+to\s+exceed|under|within)\b")


def extract_constraints(text: str) -> dict[str, Any]:
    """Deterministic, grounded constraints stated in the goal text: ``order_by_date`` (ISO, or "by March 15, 2027")
    and ``budget_cap_usd`` (whole USD; "$1,250,000", "$1.25M", "1,250,000 USD"). A placeholder ("budget X"), a
    non-numeric or impossible value yields nothing, so intake asks for it."""
    out: dict[str, Any] = {}
    low = text.casefold()
    m = _ORDER_BY_ISO.search(low)
    iso = m.group(1) if m else None
    if iso is None and (t := _ORDER_BY_TEXT.search(low)):
        month = next((i for name, i in _MONTHS.items() if name == t.group(1) or (len(t.group(1)) == 3 and name.startswith(t.group(1)))), None)
        if month:
            iso = f"{t.group(3)}-{month:02d}-{int(t.group(2)):02d}"
    if iso:
        try:
            out["order_by_date"] = date.fromisoformat(iso).isoformat()
        except ValueError:
            pass
    for cue in _BUDGET_CUE.finditer(low):
        mm = _MONEY.search(low, cue.end(), cue.end() + 40)
        if not mm or (mm.group(2) and not (mm.group(3) or "usd" in mm.group(0) or "dollars" in mm.group(0)
                                           or "," in mm.group(2))):
            continue
        n = float((mm.group(1) or mm.group(2)).replace(",", ""))
        n *= {"million": 1e6, "mm": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}.get(mm.group(3) or "", 1)
        if n > 0 and abs(n - round(n)) < 1e-6:
            out["budget_cap_usd"] = int(round(n))
            break
    return out


async def parse_goal(text: str, overrides: dict, templates: dict, router=None) -> tuple[dict, Any | None]:
    goal = {"job_type": "generic", "objective": text[:2000]}
    # Conservative local intent detection still permits an offline setup.
    goal["job_type"] = classify_job_type(text)
    if goal["job_type"] == "procure_package":
        goal.update(extract_constraints(text))  # only what the text states; never package, spec or vendors

    usage = None
    if router is not None and "job_type" not in overrides:
        fields = {}
        for name, kind in _FIELD_TYPES.items():
            typed = {"type": [kind, "null"]}
            if kind == "array":
                typed["items"] = {"type": "string"}
            fields[name] = typed
        schema = {"type": "object", "properties": {
            "job_type": {"type": "string", "enum": sorted(set(templates) | {"generic"})}, **fields,
        }, "required": ["job_type", *fields], "additionalProperties": False}
        started = perf_counter()
        try:
            result = await router.complete(
                system="Classify the user's request. Copy only grounded goal fields. Use null for missing values.",
                messages=[{"role": "user", "content": text}], schema=schema,
            )
        except LlmUnavailable as e:
            # A configured but absent `claude` / `codex` CLI is an operator error, not "no LLM": fail loudly with the
            # provider's own message (the catalog planner surfaces the same text in its gap ticket). Every other
            # unavailability (replay miss, offline, rate limit) keeps the offline-capable local classification.
            if _CLI_MISSING in str(e):
                raise
            result = None
        if result is not None:
            # The call was made and billed even when its reply is unusable, so its usage is always reported.
            usage = (result.usage, int((perf_counter() - started) * 1000))
        if result is not None and Draft202012Validator(schema).is_valid(result.data):
            candidate = result.data
            # A confident local classification wins over the model; the model only fills a generic intent.
            if goal["job_type"] == "generic":
                goal["job_type"] = candidate["job_type"]
            dropped = []
            for name in fields:
                value = candidate.get(name)
                if value is None:
                    continue
                if _grounded(name, value, text):
                    goal[name] = value
                else:
                    dropped.append(name)
            if dropped:
                goal["unresolved_fields"] = sorted(dropped)
    return {**goal, **overrides}, usage
