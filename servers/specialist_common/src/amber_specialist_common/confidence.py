"""Blueprint 4.5 rule-composite confidence for deterministic nodes.

    score = min(extraction, citation_coverage, arithmetic) x (0.5 + 0.5 x cross_source_agreement)
    band: HIGH >= 0.85, MEDIUM 0.60-0.85, LOW < 0.60
"""
from __future__ import annotations

from typing import Any

HIGH, MEDIUM = 0.85, 0.60
NATIVE_TEXT_QUALITY = 0.98
# Vendor printed total != line-item sum and not yet resolved by the vendor: the extraction itself is right but
# the vendor figure is unreliable, so the node proceeds flagged (MEDIUM), it does not block as LOW.
ARITHMETIC_VENDOR_MISMATCH = 0.70


def band(score: float) -> str:
    return "HIGH" if score >= HIGH else "MEDIUM" if score >= MEDIUM else "LOW"


def composite(*, extraction: float, citation_coverage: float, arithmetic: float, cross_source_agreement: float,
              method: str = "rule_composite", rationale: str | None = None) -> dict[str, Any]:
    comps = {"extraction": extraction, "citation_coverage": citation_coverage, "arithmetic": arithmetic,
             "cross_source_agreement": cross_source_agreement}
    comps = {k: round(min(1.0, max(0.0, v)), 4) for k, v in comps.items()}
    score = round(min(comps["extraction"], comps["citation_coverage"], comps["arithmetic"])
                  * (0.5 + 0.5 * comps["cross_source_agreement"]), 4)
    out: dict[str, Any] = {"score": score, "band": band(score), "method": method, "components": comps}
    if rationale:
        out["rationale"] = rationale[:400]
    return out


def extraction_quality(docs: list[dict[str, Any]]) -> float:
    """Parser quality: native text 0.98, xlsx/email 0.98, OCR = mean OCR confidence (lowest across documents)."""
    q = 1.0
    for d in docs:
        ex = d["extraction"]
        if ex["method"] == "ocr":
            confs = [b["ocr_conf"] for b in d.get("blocks", []) if "ocr_conf" in b]
            mean = ex.get("mean_ocr_conf") if ex.get("mean_ocr_conf") is not None else (
                sum(confs) / len(confs) if confs else 0.0)
            q = min(q, float(mean))
        else:
            q = min(q, NATIVE_TEXT_QUALITY)
    return q
