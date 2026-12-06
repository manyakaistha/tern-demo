"""mcp-spec-compliance: ``extract_requirements`` and ``check_compliance`` (both via ``register_tool``)."""
from __future__ import annotations

import os
from typing import Any

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.tools import ToolOutcome, register_tool
from amber_specialist_common.llm import Pricing
from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from mcp_spec_compliance.check import ParamMapper, RegexParamMapper, check_compliance_impl
from mcp_spec_compliance.requirements import ClauseRequirementsExtractor, RequirementsExtractor, extract_requirements_impl

SERVER = "mcp-spec-compliance"
VERSION = "0.1.0"
RO = ToolAnnotations(readOnlyHint=True, idempotentHint=True, destructiveHint=False, openWorldHint=False)
INSTRUCTIONS = ("Spec compliance specialist. extract_requirements turns a spec ParsedDocument into typed, cited requirements "
                "(cached per spec revision). check_compliance compares a cited QuoteExtraction (plus optional submittal "
                "documents) to them in Python; conflicting evidence is flagged, never resolved, and the stricter reading wins.")


def select_requirements_extractor(name: str | None = None) -> RequirementsExtractor:
    """``AMBER_SPEC_EXTRACTOR``: ``clause`` (default, deterministic) or ``claude`` (Sonnet 5.5 + replay cache)."""
    name = (name or os.environ.get("AMBER_SPEC_EXTRACTOR") or "clause").lower()
    if name == "clause":
        return ClauseRequirementsExtractor()
    if name == "claude":
        from amber_specialist_common.llm import AnthropicStructuredLLM

        from mcp_spec_compliance.claude_impl import ClaudeRequirementsExtractor
        return ClaudeRequirementsExtractor(AnthropicStructuredLLM())
    if name in {"groq", "openai"}:
        from amber_specialist_common.llm import OpenAICompatibleStructuredLLM
        from mcp_spec_compliance.claude_impl import ClaudeRequirementsExtractor
        llm = OpenAICompatibleStructuredLLM(provider=name)
        extractor = ClaudeRequirementsExtractor(llm)
        extractor.cache_id = f"{name}:{llm.model}:v1"
        return extractor
    if name in {"claude_code", "codex_cli"}:  # subscription CLIs: opt-in, local testing only
        from amber_specialist_common.cli_providers import cli_llm
        from mcp_spec_compliance.claude_impl import ClaudeRequirementsExtractor
        llm = cli_llm(name)
        extractor = ClaudeRequirementsExtractor(llm)
        extractor.cache_id = f"{name}:{llm.model}:v1"
        return extractor
    raise ValueError(f"unknown AMBER_SPEC_EXTRACTOR {name!r} (clause | claude | groq | openai | claude_code | codex_cli)")


def select_param_mapper(name: str | None = None) -> ParamMapper:
    """``AMBER_PARAM_MAPPER``: ``regex`` (default, deterministic) or ``claude``."""
    name = (name or os.environ.get("AMBER_PARAM_MAPPER") or "regex").lower()
    if name == "regex":
        return RegexParamMapper()
    if name == "claude":
        from amber_specialist_common.llm import AnthropicStructuredLLM

        from mcp_spec_compliance.claude_impl import ClaudeParamMapper
        return ClaudeParamMapper(AnthropicStructuredLLM())
    if name in {"groq", "openai"}:
        from amber_specialist_common.llm import OpenAICompatibleStructuredLLM
        from mcp_spec_compliance.claude_impl import ClaudeParamMapper
        return ClaudeParamMapper(OpenAICompatibleStructuredLLM(provider=name))
    if name in {"claude_code", "codex_cli"}:
        from amber_specialist_common.cli_providers import cli_llm
        from mcp_spec_compliance.claude_impl import ClaudeParamMapper
        return ClaudeParamMapper(cli_llm(name))
    raise ValueError(f"unknown AMBER_PARAM_MAPPER {name!r} (regex | claude | groq | openai | claude_code | codex_cli)")


def build_server(*, requirements_extractor: RequirementsExtractor | None = None, mapper: ParamMapper | None = None,
                 store: BlobStore | None = None, pricing: Pricing | None = None) -> MCPServer:
    s = MCPServer(name=SERVER, version=VERSION, instructions=INSTRUCTIONS)
    ex = requirements_extractor or select_requirements_extractor()
    mp = mapper or select_param_mapper()
    blobs = store or BlobStore()

    async def extract_requirements(a: dict[str, Any]) -> ToolOutcome:
        return await extract_requirements_impl(a, blobs, ex, pricing)

    async def check_compliance(a: dict[str, Any]) -> ToolOutcome:
        return await check_compliance_impl(a, blobs, ex, mp, pricing)

    register_tool(s, server_name=SERVER, tool="extract_requirements", fn=extract_requirements, tool_version=VERSION,
                  annotations=RO, description="Extract typed, cited spec requirements (param, op, value, critical) from a "
                                              "spec ParsedDocument; cached per spec revision; diffed against a previous result.")
    register_tool(s, server_name=SERVER, tool="check_compliance", fn=check_compliance, tool_version=VERSION, annotations=RO,
                  description="Deterministic typed comparison of a cited quote (and submittals) against the spec requirements; "
                              "dual-cited findings, EVIDENCE_CONFLICT on conflicting values, stricter reading wins.")
    return s
