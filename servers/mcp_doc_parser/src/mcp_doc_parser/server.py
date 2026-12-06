"""``mcp-doc-parser`` MCP server: 4 tools, all through ``register_tool``; no LLM; no stdout logging."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolOutcome, register_tool
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from .service import SERVER, VERSION, Service

IDEMPOTENT = ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False, openWorldHint=False)
INSTRUCTIONS = ("Deterministic document parser (no LLM). parse_document (PDF, with OCR for scans when tesseract is present), "
                "parse_xlsx, parse_email and get_block all take an artifact_id (sha256:<hex>) from the shared blob store. "
                "Block ids: b<N> (PDF span / xlsx cell), t<T>.r<R> (table row), t<T>.r<R>.c<C> (table cell), "
                "<Sheet>!<A1> (xlsx cell), e<N> (email body paragraph).")


def build_server(blob_dir: str | Path | None = None) -> MCPServer:
    blobs = BlobStore(blob_dir)
    svc = Service(blobs)
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)

    async def parse_document(a: dict[str, Any]) -> ToolOutcome:
        hints = a.get("hints") or {}
        ld = await svc.load(a["artifact_id"], "pdf", hints.get("ocr", "auto"), hints.get("expect_tables", True))
        status, conf, warns = svc.confidence_and_warnings(ld.record)
        return ToolOutcome(result=svc.doc_result(a["artifact_id"], ld.record), status=status, confidence=conf, warnings=warns)

    async def parse_xlsx(a: dict[str, Any]) -> ToolOutcome:
        ld = await svc.load(a["artifact_id"], "xlsx")
        status, conf, warns = svc.confidence_and_warnings(ld.record)
        return ToolOutcome(result=svc.doc_result(a["artifact_id"], ld.record), status=status, confidence=conf, warnings=warns)

    async def parse_email(a: dict[str, Any]) -> ToolOutcome:
        ld = await svc.load(a["artifact_id"], "eml")
        status, conf, warns = svc.confidence_and_warnings(ld.record)
        return ToolOutcome(result=ld.record["parsed"], status=status, confidence=conf, warnings=warns)

    async def get_block(a: dict[str, Any]) -> ToolOutcome:
        ld = await svc.load_latest(a["artifact_id"])
        return ToolOutcome(result=svc.resolve(a["artifact_id"], ld.kind, ld.record, a["block_id"]))

    register_tool(s, server_name=SERVER, tool="parse_document", fn=parse_document, annotations=IDEMPOTENT,
                  tool_version=VERSION,
                  description="Parse a PDF into cited blocks (b<N>, PDF-point bbox, top-left origin) and tables (stitched "
                              "across pages when the header repeats). Scans are OCR'd with ocrmypdf when tesseract is on "
                              "PATH; otherwise extraction confidence < 0.80 and a warning (never silent empty text).")
    register_tool(s, server_name=SERVER, tool="parse_email", fn=parse_email, annotations=IDEMPOTENT, tool_version=VERSION,
                  description="Parse an EML: Message-ID / In-Reply-To / thread id, body paragraph spans, attachments "
                              "written to the blob store, and attachments the body mentions but did not include.")
    register_tool(s, server_name=SERVER, tool="parse_xlsx", fn=parse_xlsx, annotations=IDEMPOTENT, tool_version=VERSION,
                  description="Parse an XLSX: sheets[].cells keyed by A1 ref (XLSX_CELL anchors Sheet!A1), one block per "
                              "non-empty cell, and tables (header row + rows, each cell carrying its own ref).")
    register_tool(s, server_name=SERVER, tool="get_block", fn=get_block, annotations=IDEMPOTENT, tool_version=VERSION,
                  description="Return the exact text and anchor of one block id from the cached parse (citation verifier).")
    return s
