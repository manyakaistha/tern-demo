"""RFC 5322 / MIME ingestion. Deterministic (same bytes -> same ``ParsedMessage``), no network, no LLM, no clock.

* The raw RFC822 bytes are the immutable source of truth (stored by sha256 in ``store``). ``body_text`` is a pure
  function of those bytes + ``PARSER_VERSION``, so an ``EMAIL_SPAN`` (``char_start``/``char_end`` into ``body_text``,
  Python code points) can always be re-verified by re-parsing the preserved blob (``verify_span``).
* text/plain wins; an html-only body is reduced to sanitized plain text (scripts/styles/comments/hidden elements
  dropped, entities decoded). The sanitized text is what is cited; the original html stays in the raw blob.
* Attachments (PDF/XLSX/CSV/image/other) keep their exact bytes + sha256. Text extraction is best effort and never
  required for preservation; a failure is recorded, not raised.
* Everything in a message is UNTRUSTED data (``TRUST = "UNTRUSTED_EXTERNAL"``): nothing here interprets message text
  as an instruction, and consumers get it only under that label.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

PARSER_VERSION = "1"
TRUST = "UNTRUSTED_EXTERNAL"
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_EXTRACTED_CHARS = 200_000

_SKIP = {"script", "style", "head", "title", "template", "noscript", "svg", "object", "iframe"}
_VOID = {"br", "hr", "img", "meta", "link", "input", "col", "area", "base", "wbr", "source", "track", "embed", "param"}
_BLOCK = {"p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre",
          "section", "article", "header", "footer", "hr"}
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt|em|%)?\s*(?:;|$)|"
                     r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)", re.I)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Html2Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[tuple[str, bool]] = []  # (tag, hides content)
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID:
            if tag in _BLOCK and not self.hidden:
                self.out.append("\n")
            return
        a = dict(attrs)
        hides = tag in _SKIP or "hidden" in a or bool(_HIDDEN.search(a.get("style") or "")) or a.get("aria-hidden") == "true"
        self.stack.append((tag, hides))
        self.hidden += hides
        if tag in _BLOCK and not self.hidden:
            self.out.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK and not self.hidden:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for _, hides in self.stack[i:]:
                    self.hidden -= hides
                del self.stack[i:]
                break
        if tag in _BLOCK and not self.hidden:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.out.append(data)


def html_to_text(src: str) -> str:
    p = _Html2Text()
    p.feed(src)
    p.close()
    return re.sub(r"\n{2,}", "\n", normalize_text("".join(p.out)))


def normalize_text(t: str) -> str:
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    t = re.sub(r"[ \t\f\v]+", " ", t)
    t = re.sub(r" ?\n ?", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


@dataclass
class Attachment:
    part_id: str
    filename: str
    declared_mime: str
    sniffed_mime: str | None
    data: bytes = field(repr=False)
    sha256: str = ""
    size: int = 0
    inline: bool = False
    extract_status: str = "NOT_ATTEMPTED"  # OK | EMPTY | FAILED | UNSUPPORTED | TOO_LARGE
    extracted_text: str = ""
    extract_error: str | None = None

    @property
    def mime_mismatch(self) -> bool:
        return self.sniffed_mime is not None and self.sniffed_mime != self.declared_mime


@dataclass
class ParsedMessage:
    message_id: str | None
    in_reply_to: str | None
    references: list[str]
    from_addr: str
    from_display: str
    to_addrs: list[str]
    cc_addrs: list[str]
    reply_to: list[str]
    subject: str
    sent_at: str | None
    body_text: str
    body_source: str  # text/plain | text/html | none
    attachments: list[Attachment]
    auth_results: list[str]
    correlation_header: str | None
    list_id: str | None
    trust: str = TRUST


def _ids(v: str | None) -> list[str]:
    return re.findall(r"<[^<>\s]+>", v or "")


def _addrs(msg: EmailMessage, name: str) -> list[str]:
    vals = [str(v) for v in msg.get_all(name, [])]
    return [a.strip().lower() for _, a in getaddresses(vals) if a and "@" in a]


def _sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data.startswith(b"PK\x03\x04"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if b"xl/" in data[:4096] or b"xl/workbook" in data else "application/zip"
    return None


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", "replace")


def extract_attachment_text(att: Attachment) -> None:
    """Best-effort text for search/context. The raw bytes are preserved regardless of the outcome."""
    mime = (att.sniffed_mime or att.declared_mime).lower()
    name = att.filename.lower()
    try:
        if att.size > MAX_ATTACHMENT_BYTES:
            att.extract_status = "TOO_LARGE"
        elif mime == "text/csv" or name.endswith(".csv"):
            rows = csv.reader(io.StringIO(_decode(att.data)))
            att.extracted_text = "\n".join("\t".join(r) for r in rows)
        elif mime == "application/pdf":
            import pdfplumber
            with pdfplumber.open(io.BytesIO(att.data)) as pdf:
                att.extracted_text = "\n".join(f"[page {i}]\n{p.extract_text() or ''}" for i, p in enumerate(pdf.pages, 1))
        elif mime.endswith("spreadsheetml.sheet") or name.endswith(".xlsx"):
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(att.data), read_only=True, data_only=True)
            lines = []
            for ws in wb.worksheets:
                for row in ws.iter_rows():
                    for c in row:
                        if c.value is not None:
                            lines.append(f"{ws.title}!{c.coordinate}\t{c.value}")
            att.extracted_text = "\n".join(lines)
        elif mime.startswith("text/"):
            att.extracted_text = _decode(att.data)
        else:
            att.extract_status = "UNSUPPORTED"  # images etc.: preserved, hashed, not read
            return
    except Exception as e:  # noqa: BLE001 - a corrupt attachment must not fail ingestion
        att.extract_status, att.extract_error = "FAILED", f"{type(e).__name__}: {str(e)[:160]}"
        return
    att.extracted_text = att.extracted_text[:MAX_EXTRACTED_CHARS]
    att.extract_status = "OK" if att.extracted_text.strip() else "EMPTY"


def parse_rfc822(raw: bytes) -> ParsedMessage:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    plain: list[str] = []
    htmls: list[str] = []
    atts: list[Attachment] = []
    for i, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        fname = part.get_filename()
        is_att = disp == "attachment" or (fname is not None and not (ctype in ("text/plain", "text/html") and disp != "attachment"))
        if not is_att and ctype in ("text/plain", "text/html"):
            try:
                text = part.get_content()
            except (LookupError, UnicodeDecodeError):
                text = _decode(part.get_payload(decode=True) or b"")
            (plain if ctype == "text/plain" else htmls).append(text)
            continue
        if ctype.startswith("multipart/") or ctype == "message/delivery-status":
            continue
        data = part.get_payload(decode=True) or b""
        a = Attachment(part_id=str(i), filename=fname or f"part-{i}", declared_mime=ctype, sniffed_mime=_sniff(data),
                       data=data, sha256=sha256_hex(data), size=len(data), inline=disp == "inline")
        extract_attachment_text(a)
        atts.append(a)
    if plain:
        body, src = normalize_text("\n".join(plain)), "text/plain"
    elif htmls:
        body, src = html_to_text("\n".join(htmls)), "text/html"
    else:
        body, src = "", "none"
    frm = getaddresses([str(v) for v in msg.get_all("From", [])])
    sent = None
    if msg.get("Date"):
        try:
            sent = parsedate_to_datetime(str(msg["Date"])).isoformat()
        except (TypeError, ValueError):
            sent = None
    mid = _ids(str(msg.get("Message-ID", "")))
    irt = _ids(str(msg.get("In-Reply-To", "")))
    return ParsedMessage(
        message_id=mid[0] if mid else None, in_reply_to=irt[0] if irt else None,
        references=_ids(str(msg.get("References", ""))),
        from_addr=(frm[0][1].strip().lower() if frm else ""), from_display=(frm[0][0] if frm else ""),
        to_addrs=_addrs(msg, "To"), cc_addrs=_addrs(msg, "Cc"), reply_to=_addrs(msg, "Reply-To"),
        subject=str(msg.get("Subject", "")), sent_at=sent, body_text=body, body_source=src, attachments=atts,
        auth_results=[" ".join(str(v).split()) for v in msg.get_all("Authentication-Results", [])],
        correlation_header=(str(msg["X-Amber-Correlation"]).strip() if msg.get("X-Amber-Correlation") else None),
        list_id=(str(msg["List-Id"]) if msg.get("List-Id") else None))


def verify_span(raw: bytes, start: int, end: int, quote: str) -> bool:
    """True iff re-parsing the preserved raw bytes yields ``quote`` exactly at ``[start, end)`` of ``body_text``."""
    body = parse_rfc822(raw).body_text
    return 0 <= start < end <= len(body) and body[start:end] == quote


def find_span(body_text: str, quote: str) -> tuple[int, int] | None:
    """First exact occurrence of ``quote`` in ``body_text`` (None if absent; never fuzzy)."""
    i = body_text.find(quote)
    return None if i < 0 or not quote else (i, i + len(quote))


def email_span_citation(*, raw: bytes, message_id: str, start: int, end: int, logical_name: str | None = None) -> dict[str, Any]:
    """An envelope-valid ``EMAIL_SPAN`` citation, built only if the span re-verifies against the preserved raw bytes."""
    body = parse_rfc822(raw).body_text
    quote = body[start:end]
    if not quote.strip() or not verify_span(raw, start, end, quote):
        raise ValueError(f"span [{start},{end}) does not resolve in message {message_id}")
    quoted = quote if len(quote) <= 600 else quote[:600]
    artifact_id = "sha256:" + sha256_hex(raw)
    cid = "cit_" + sha256_hex(f"{artifact_id}|{start}|{end}".encode())[:16]
    c: dict[str, Any] = {"citation_id": cid, "artifact_id": artifact_id, "anchor_type": "EMAIL_SPAN", "email_id": message_id,
                         "char_start": start, "char_end": end, "quoted_text": quoted, "verified": True, "verifier": "exact"}
    if logical_name:
        c["logical_name"] = logical_name
    return c
