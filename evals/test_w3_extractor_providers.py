"""Exercise provider selection, strict structured output, and replay over real HTTP."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from amber_specialist_common.llm import LlmUnavailable, ReplayCacheMiss
from mcp_bid_leveler.server import select_extractor
from mcp_spec_compliance.server import select_requirements_extractor

pytestmark = pytest.mark.anyio


async def test_provider_selection_and_replay_are_scoped_to_provider_and_model(tmp_path, monkeypatch):
    request = {"system": "Return only a JSON object.", "messages": [{"role": "user", "content": "Return a label"}],
               "schema": {"type": "object", "properties": {"label": {"type": "string"}},
                          "required": ["label"], "additionalProperties": False}}
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            data = {"label": "checked"} if len(received) == 1 else {"label": 3}
            payload = json.dumps({
                "choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 2}},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(tmp_path))
    monkeypatch.setenv("AMBER_LLM_RECORD", "1")
    monkeypatch.setenv("GROQ_API_KEY", "local-test-only")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as provider:
        worker = threading.Thread(target=provider.serve_forever)
        worker.start()
        try:
            monkeypatch.setenv("AMBER_GROQ_BASE_URL", f"http://127.0.0.1:{provider.server_port}/openai/v1")
            monkeypatch.setenv("AMBER_QUOTE_EXTRACTOR", "groq")
            quote = select_extractor().llm
            live = await quote.complete(**request)
            assert live.data == {"label": "checked"}
            assert (live.usage.calls, live.usage.input_tokens, live.usage.cache_read_tokens) == (1, 9, 2)
            path, body = received[0]
            assert path == "/openai/v1/chat/completions"
            assert body["response_format"]["json_schema"] == {
                "name": "amber_extraction", "strict": True, "schema": request["schema"],
            }
            monkeypatch.setenv("AMBER_LLM_MODEL", "different-model")
            with pytest.raises(LlmUnavailable, match="did not match its schema"):
                await select_extractor().llm.complete(**request)
        finally:
            provider.shutdown()
            worker.join()

    monkeypatch.delenv("GROQ_API_KEY")
    monkeypatch.delenv("AMBER_LLM_MODEL")
    monkeypatch.setenv("AMBER_SPEC_EXTRACTOR", "groq")
    replay = await select_requirements_extractor().llm.complete(**request)
    assert replay.data == live.data and replay.usage.calls == 0
    assert len(list(tmp_path.glob("*.json"))) == 1 and len(received) == 2

    monkeypatch.setenv("AMBER_QUOTE_EXTRACTOR", "openai")
    monkeypatch.setenv("AMBER_LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ReplayCacheMiss):
        await select_extractor().llm.complete(**request)


@pytest.mark.live
async def test_groq_records_and_replays_rendered_alpha_quote(tmp_path, monkeypatch):
    import os
    import tempfile
    from pathlib import Path

    from amber_connectors_sdk.blobs import BlobStore
    from amber_schemas.testing import unexpected_nulls
    from amber_schemas.validate import validate_boundary
    from amber_specialist_common.blobio import put_json
    from mcp import Client
    from mcp_bid_leveler.server import build_server as bid_server
    from mcp_doc_parser.server import build_server as doc_server

    if not os.environ.get("GROQ_API_KEY"):
        pytest.skip("GROQ_API_KEY is absent")
    root = Path(__file__).resolve().parents[1]
    scenario = json.loads((root / "fixtures/scenario_alpha.json").read_text())
    store = BlobStore(tmp_path / "blobs")
    source, _ = store.put_bytes((root / "fixtures/rendered/VB_pricing.xlsx").read_bytes())
    monkeypatch.setenv("AMBER_QUOTE_EXTRACTOR", "groq")
    monkeypatch.setenv("AMBER_LLM_RECORD", "1")
    replay_root = Path(os.environ.get("AMBER_LLM_REPLAY_DIR", str(tmp_path / "replay")))
    replay_root.mkdir(parents=True, exist_ok=True)
    cache = Path(tempfile.mkdtemp(prefix="groq-alpha-", dir=replay_root))
    monkeypatch.setenv("AMBER_LLM_REPLAY_DIR", str(cache))
    async with Client(doc_server(str(store.root))) as parser:
        parsed = (await parser.call_tool("parse_xlsx", {"artifact_id": source})).structured_content
    validate_boundary("mcp-doc-parser", "parse_xlsx", parsed)
    assert parsed["status"] == "OK" and unexpected_nulls(parsed) == []
    args = {
        "parsed_doc_refs": [put_json(store, parsed["result"])], "vendor_id": "V-B",
        "package_id": scenario["project"]["package_id"], "scope_items": scenario["scope_items"],
    }
    async with Client(bid_server(store=store)) as bid:
        live = (await bid.call_tool("extract_quote", args)).structured_content
        validate_boundary("mcp-bid-leveler", "extract_quote", live)
        assert live["status"] != "ERROR", live.get("error")
        assert unexpected_nulls(live) == []
        warnings = live.get("warnings", [])
        assert any(w["code"] == "LLM_USAGE" for w in warnings)
        assert any(json.loads(p.read_text()).get("provider") == "groq" for p in cache.glob("*.json"))
        monkeypatch.delenv("GROQ_API_KEY")
        replay = (await bid.call_tool("extract_quote", args)).structured_content
        validate_boundary("mcp-bid-leveler", "extract_quote", replay)
        assert replay["status"] == live["status"] and replay["result"] == live["result"]
        replay_usage = [w for w in replay.get("warnings", []) if w["code"] == "LLM_USAGE"]
        assert replay_usage and "replay=True" in replay_usage[0]["message"] and "cost_usd=0.0" in replay_usage[0]["message"]
