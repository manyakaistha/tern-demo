"""mcp-bid-leveler: ``extract_quote``, ``level_bids``, ``diff_revisions`` (all via ``register_tool``)."""
from __future__ import annotations

import os
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolOutcome, register_tool
from amber_specialist_common.llm import Pricing
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_bid_leveler.drafts import Extractor
from mcp_bid_leveler.extract import extract_quote_impl
from mcp_bid_leveler.level import diff_revisions_impl, level_bids_impl
from mcp_bid_leveler.table_extractor import TableExtractor

SERVER = "mcp-bid-leveler"
VERSION = "0.1.0"
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
INSTRUCTIONS = ("Bid leveling specialist. extract_quote reads parsed documents (sha256 refs) into a cited QuoteExtraction; "
                "level_bids sums, adds cited allowances for excluded/missing scope and ranks in integer USD; "
                "diff_revisions lists cited changes between two revisions. Store the full extract_quote ENVELOPE as the "
                "quote blob (see amber_specialist_common.records).")


def select_extractor(name: str | None = None) -> Extractor:
    """``AMBER_QUOTE_EXTRACTOR``: ``table`` (default, deterministic, no LLM) or ``claude`` (Sonnet 5.5 + replay cache)."""
    name = (name or os.environ.get("AMBER_QUOTE_EXTRACTOR") or "table").lower()
    if name == "table":
        return TableExtractor()
    if name == "claude":
        from amber_specialist_common.llm import AnthropicStructuredLLM

        from mcp_bid_leveler.claude_extractor import ClaudeExtractor
        return ClaudeExtractor(AnthropicStructuredLLM())
    if name in {"groq", "openai"}:
        from amber_specialist_common.llm import OpenAICompatibleStructuredLLM
        from mcp_bid_leveler.claude_extractor import ClaudeExtractor
        return ClaudeExtractor(OpenAICompatibleStructuredLLM(provider=name))
    if name in {"claude_code", "codex_cli"}:  # subscription CLIs: opt-in, local testing only
        from amber_specialist_common.cli_providers import cli_llm
        from mcp_bid_leveler.claude_extractor import ClaudeExtractor
        return ClaudeExtractor(cli_llm(name))
    raise ValueError(f"unknown AMBER_QUOTE_EXTRACTOR {name!r} (table | claude | groq | openai | claude_code | codex_cli)")


def build_server(*, extractor: Extractor | None = None, store: BlobStore | None = None,
                 pricing: Pricing | None = None) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)
    ext = extractor or select_extractor()
    blobs = store or BlobStore()

    async def extract_quote(a: dict[str, Any]) -> ToolOutcome:
        return await extract_quote_impl(a, blobs, ext, pricing)

    async def level_bids(a: dict[str, Any]) -> ToolOutcome:
        return await level_bids_impl(a, blobs)

    async def diff_revisions(a: dict[str, Any]) -> ToolOutcome:
        return await diff_revisions_impl(a, blobs)

    register_tool(s, server_name=SERVER, tool="extract_quote", fn=extract_quote, tool_version=VERSION, annotations=RO,
                  description="Extract a cited QuoteExtraction (line items, printed total, scope status, lead time, "
                              "tech parameters) from parsed documents; deterministic exclusion sweep unioned with the extractor.")
    register_tool(s, server_name=SERVER, tool="level_bids", fn=level_bids, tool_version=VERSION, annotations=RO,
                  description="Pure-Python bid leveling in integer USD: line-item sums, printed-total reconciliation, adders "
                              "from cited Leveling Allowances only, ranking, excluded vendors.")
    register_tool(s, server_name=SERVER, tool="diff_revisions", fn=diff_revisions, tool_version=VERSION, annotations=RO,
                  description="Deterministic, cited diff between two revisions of one vendor's quote.")
    return s
