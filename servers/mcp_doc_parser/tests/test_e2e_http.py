"""e2e: a REAL ``mcp.Client`` over Streamable HTTP against a SUBPROCESS of ``mcp-doc-parser`` (ephemeral port,
``AMBER_BLOB_DIR`` under tmp_path). Asserts advertised schemas == the frozen contract defs and that EVERY response
(OK, PARTIAL and ERROR) passes ``validate_boundary`` with ``unexpected_nulls == []``."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.proc import kill_tree, terminate_tree
from amber_connectors_sdk.tools import contract_input_schema, contract_output_schema
from amber_schemas.testing import unexpected_nulls
from amber_schemas.validate import registry, validate_boundary
from mcp import Client

RENDERED = Path(__file__).resolve().parents[3] / "fixtures" / "rendered"
SERVER = "mcp-doc-parser"
pytestmark = [pytest.mark.e2e, pytest.mark.anyio]


class Proc:
    def __init__(self, tmp: Path, path_env: str | None = None):
        self.tmp = tmp
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.blob_dir = tmp / "blobs"
        env = {**os.environ, "AMBER_BLOB_DIR": str(self.blob_dir)}
        if path_env is not None:
            env["PATH"] = path_env
        self.log = open(tmp / "server.log", "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "mcp_doc_parser", "--port", str(self.port)],
                                     stdout=self.log, stderr=self.log, env=env)
        deadline = time.time() + 30
        while time.time() < deadline:
            assert self.proc.poll() is None, (tmp / "server.log").read_text()[-3000:]
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise TimeoutError("mcp-doc-parser did not come up")

    def blobs(self) -> BlobStore:
        return BlobStore(self.blob_dir)

    def stop(self) -> None:
        if self.proc.poll() is None:
            terminate_tree(self.proc)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(self.proc)
        self.log.close()


@pytest.fixture
def server(tmp_path):
    p = Proc(tmp_path)
    yield p
    p.stop()


async def call(c: Client, tool: str, args: dict, *, expect_error: str | None = None, timeout: float = 120) -> dict:
    r = await c.call_tool(tool, args, read_timeout_seconds=timeout)
    sc = r.structured_content
    assert sc is not None, (tool, r.content)
    validate_boundary(SERVER, tool, sc)
    assert unexpected_nulls(sc) == [], (tool, unexpected_nulls(sc))
    assert json.loads(r.content[0].text) == sc
    assert r.is_error == (sc["status"] == "ERROR")
    if expect_error:
        assert sc["status"] == "ERROR" and sc["error"]["code"] == expect_error, sc
    else:
        assert sc["status"] != "ERROR", sc
    return sc


def aid(p: Proc, name: str) -> str:
    return p.blobs().put_bytes((RENDERED / name).read_bytes())[0]


async def test_discovery_advertises_exact_contract_schemas(server):
    async with Client(server.url) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert set(tools) == set(registry()[SERVER]) == {"parse_document", "parse_email", "parse_xlsx", "get_block"}
        for name, t in tools.items():
            assert t.input_schema == contract_input_schema(SERVER, name), name
            assert t.output_schema == contract_output_schema(SERVER, name), name


async def test_all_four_tools_over_http_on_real_documents(server):
    va, vb_x, vb_e, vb_dup, spec = (aid(server, n) for n in ("quote_VA_northline.pdf", "VB_pricing.xlsx", "email_VB_quote.eml",
                                                              "email_VB_quote_redelivery.eml", "spec_26_23_00.pdf"))
    async with Client(server.url) as c:
        doc = (await call(c, "parse_document", {"artifact_id": va}))
        r = doc["result"]
        assert doc["status"] == "OK" and doc["confidence"]["components"]["extraction"] >= 0.9 and "warnings" not in doc
        assert r["artifact_id"] == va and r["page_count"] == 16 and r["extraction"]["method"] == "native_text"
        (t,) = r["tables"]
        assert t["stitched"] and t["pages"] == [2, 3] and t["columns"] == ["Line", "Description", "Amount"] and len(t["rows"]) == 6
        # get_block over HTTP: a sample across kinds + every table row/cell, exact text and page/bbox
        sample = [b for k in ("heading", "paragraph", "footnote", "list_item", "header", "footer")
                  for b in [x for x in r["blocks"] if x["kind"] == k][:4]]
        for b in sample:
            g = (await call(c, "get_block", {"artifact_id": va, "block_id": b["block_id"]}))["result"]
            assert g["anchor_type"] == "PDF_SPAN" and g["text"] == b["text"] and g["page"] == b["page"] and g["bbox"] == b["bbox"]
        for row in t["rows"]:
            g = (await call(c, "get_block", {"artifact_id": va, "block_id": f"t1.r{row['row_index']}"}))["result"]
            assert g["anchor_type"] == "PDF_TABLE_CELL" and g["page"] == row["page"] and g["bbox"] == row["bbox"]
            assert g["text"] == " ".join(row["cells"][col] for col in t["columns"])
            g3 = (await call(c, "get_block", {"artifact_id": va, "block_id": f"t1.r{row['row_index']}.c3"}))["result"]
            assert g3["text"] == row["cells"]["Amount"] and g3["bbox"] == row["cell_bboxes"]["Amount"]

        x = (await call(c, "parse_xlsx", {"artifact_id": vb_x}))["result"]
        cells = {s["name"]: s["cells"] for s in x["sheets"]}
        assert cells["Clarifications"]["B4"] == "65kAIC @ 480V frames" and cells["Pricing"]["D8"] == "$0 - included"
        g = (await call(c, "get_block", {"artifact_id": vb_x, "block_id": "Clarifications!B4"}))["result"]
        assert g["anchor_type"] == "XLSX_CELL" and g["sheet_cell"] == "Clarifications!B4" and g["text"] == "65kAIC @ 480V frames"

        e = (await call(c, "parse_email", {"artifact_id": vb_e}))["result"]
        d = (await call(c, "parse_email", {"artifact_id": vb_dup}))["result"]
        assert e["message_id"] == d["message_id"] == "<vb-quote-a-0001@tarnhollow-power-systems.invalid>"
        assert e["in_reply_to"] == "<amber-rfq-V-B-001@amber.invalid>"
        (att,) = e["attachments"]
        assert att["artifact_id"] == vb_x and server.blobs().get(att["artifact_id"]) == (RENDERED / "VB_pricing.xlsx").read_bytes()
        eb = (await call(c, "get_block", {"artifact_id": vb_e, "block_id": e["body_blocks"][0]["block_id"]}))["result"]
        assert eb["anchor_type"] == "EMAIL_SPAN" and eb["text"] == e["body_blocks"][0]["text"]
        assert (eb["char_start"], eb["char_end"]) == (e["body_blocks"][0]["char_start"], e["body_blocks"][0]["char_end"])

        s = (await call(c, "parse_document", {"artifact_id": spec, "hints": {"expect_tables": False, "ocr": "off"}}))["result"]
        assert s["page_count"] == 22 and any(b["text"].startswith("2.2.B ") for b in s["blocks"])
    # the second request for the same bytes is served from the (sha256, parser_version) cache blob
    assert [p for p in (server.blob_dir / "_idx" / "doc_parser").rglob("*") if p.is_file()]


async def test_errors_are_typed_envelopes_that_pass_the_boundary(server):
    va, xl = aid(server, "quote_VA_northline.pdf"), aid(server, "VB_pricing.xlsx")
    async with Client(server.url) as c:
        await call(c, "parse_document", {"artifact_id": "sha256:" + "ab" * 32}, expect_error="NOT_FOUND")
        await call(c, "parse_document", {"artifact_id": xl}, expect_error="INVALID_INPUT")
        await call(c, "parse_xlsx", {"artifact_id": va}, expect_error="INVALID_INPUT")
        await call(c, "parse_email", {"artifact_id": va}, expect_error="INVALID_INPUT")
        await call(c, "get_block", {"artifact_id": va, "block_id": "b999999"}, expect_error="NOT_FOUND")
        await call(c, "get_block", {"artifact_id": va, "block_id": "t9.r9"}, expect_error="NOT_FOUND")
        await call(c, "parse_document", {"artifact_id": "not-a-sha"}, expect_error="INVALID_INPUT")


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
async def test_scan_over_http_runs_ocr_off_the_event_loop(server):
    scan = aid(server, "quote_VC_cobalt_scan.pdf")
    async with Client(server.url) as c:
        # a concurrent cheap call must be answered while OCR is running (event loop not blocked)
        import asyncio
        t0 = time.time()
        ocr = asyncio.create_task(call(c, "parse_document", {"artifact_id": scan}, timeout=180))
        await asyncio.sleep(0.5)
        spec = await call(c, "parse_document", {"artifact_id": aid(server, "drawing_equipment_schedule.pdf")})
        assert spec["result"]["page_count"] == 1
        assert not ocr.done(), "a cheap request had to be answered while OCR was still running"
        env = await ocr
        r = env["result"]
        assert r["extraction"]["method"] == "ocr" and r["extraction"]["mean_ocr_conf"] >= 0.80 and env["status"] == "OK"
        assert env["confidence"]["components"]["extraction"] >= 0.80 and time.time() - t0 < 120
        assert any(b["text"].endswith("$1,329,000") and b["text"].startswith("1 Main Switchgear 2A") for b in r["blocks"])
        assert all(0 <= b["ocr_conf"] <= 1 for b in r["blocks"])


async def test_scan_without_tesseract_returns_partial_with_warning_never_silent_empty(tmp_path):
    empty = tmp_path / "no-tools-on-path"
    empty.mkdir()
    (tmp_path / "srv").mkdir()
    p = Proc(tmp_path / "srv", path_env=str(empty))
    try:
        scan = aid(p, "quote_VC_cobalt_scan.pdf")
        async with Client(p.url) as c:
            env = await call(c, "parse_document", {"artifact_id": scan})
            assert env["status"] == "PARTIAL"
            assert env["confidence"]["components"]["extraction"] < 0.80 and env["confidence"]["band"] == "LOW"
            assert env["warnings"] and env["warnings"][0]["code"] == "OCR_UNAVAILABLE"
            assert env["result"]["extraction"]["warnings"] and env["result"]["blocks"] == []
            again = await call(c, "parse_document", {"artifact_id": scan})
            assert again["status"] == "PARTIAL"                      # not cached, so the answer stays honest
        assert not (p.blob_dir / "_idx").exists()
    finally:
        p.stop()
