"""EML -> ``ParsedEmail`` (stdlib ``email``). Attachments are written to the BlobStore and returned as artifact ids."""
from __future__ import annotations

import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any

from amber_connectors_sdk.blobs import BlobStore

PARSER_VERSION = "mcp-doc-parser/0.1.0 email-stdlib"
_FILE = re.compile(r"[\w][\w\-. ]{0,80}\.(?:pdf|xlsx?|docx?|csv|dwg|zip|png|jpe?g)\b", re.I)
_PHRASE = re.compile(r"\b(data ?sheets?|spec(?:ification)? sheets?|cut ?sheets?|drawings?|submittals?|certificates?)\b"
                     r"[^.\n]{0,25}\b(?:are |is )?(?:attached|enclosed)\b", re.I)


def _body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        text = part.get_content()
    else:
        h = msg.get_body(preferencelist=("html",))
        text = re.sub(r"<[^>]+>", " ", h.get_content()) if h is not None else ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _paragraphs(body: str) -> list[tuple[int, int]]:
    spans = []
    for m in re.finditer(r"(?:[^\n]+\n?)+", body):
        s, e = m.start(), m.end()
        while e > s and body[e - 1] in "\n":
            e -= 1
        if body[s:e].strip():
            spans.append((s, e))
    return spans


def _missing(body: str, names: list[str]) -> list[str]:
    have = {n.lower() for n in names}
    out: list[str] = []
    for m in _FILE.finditer(body):
        fn = m.group(0).strip()
        if fn.lower() not in have and fn not in out:
            out.append(fn)
    for m in _PHRASE.finditer(body):
        kind = re.sub(r"\s+", " ", m.group(1).lower())
        stem = re.sub(r"[^a-z]", "", kind)[:4]
        covered = any(stem in re.sub(r"[^a-z]", "", n.lower()) for n in names) or any(
            re.sub(r"[^a-z]", "", o.lower()).find(stem) >= 0 for o in out)
        if not covered and kind not in out:
            out.append(kind)
    return out


def parse_eml(data: bytes, blobs: BlobStore) -> dict[str, Any]:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    assert isinstance(msg, EmailMessage)
    mid = (msg["Message-ID"] or "").strip()
    irt = (msg["In-Reply-To"] or "").strip() or None
    refs = re.findall(r"<[^>]+>", str(msg["References"] or ""))
    thread = refs[0] if refs else (irt or mid)
    frm = (getaddresses([str(msg["From"] or "")]) or [("", "")])[0][1]
    to = [a for _, a in getaddresses([str(x) for x in msg.get_all("To", [])]) if a]
    raw_date = str(msg["Date"] or "")
    try:
        date = parsedate_to_datetime(raw_date).isoformat()
    except (TypeError, ValueError):
        date = raw_date
    body = _body(msg)
    body_blocks = [{"block_id": f"e{i}", "char_start": s, "char_end": e, "text": body[s:e]}
                   for i, (s, e) in enumerate(_paragraphs(body), start=1)]
    atts, names = [], []
    for part in msg.iter_attachments():
        fn = part.get_filename() or "attachment"
        payload = part.get_payload(decode=True) or b""
        aid, _ = blobs.put_bytes(payload)
        atts.append({"filename": fn, "artifact_id": aid, "mime_type": part.get_content_type()})
        names.append(fn)
    parsed = {"message_id": mid, "in_reply_to": irt, "thread_id": thread, "from_addr": frm, "to_addrs": to,
              "subject": str(msg["Subject"] or ""), "date": date, "body_blocks": body_blocks, "attachments": atts,
              "referenced_but_missing_attachments": _missing(body, names)}
    return {"parsed": parsed, "body": body}
