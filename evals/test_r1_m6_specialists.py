"""R1 #31: report amount support is signed and cents-exact (credits are not read as charges)."""
from __future__ import annotations

import pytest
from amber_harness.reports import _supports_amount


def cit(text: str) -> dict:
    return {"quoted_text": text}


@pytest.mark.parametrize("text,amount", [
    ("Early-pay credit ($12,000)", -12000), ("Freight credit -$12,000", -12000), ("Freight credit $-12,000", -12000),
    ("Switchgear $4,500.25", 4500), ("Total $286,400", 286400), ("Item - $5,000", 5000), ("Section 26-23 amount $100", 100)])
def test_signed_and_cents_citations_are_supported(text, amount):
    assert _supports_amount(cit(text), amount)


@pytest.mark.parametrize("text,amount", [
    ("Early-pay credit ($12,000)", 12000),      # sign mismatch: a credit is not a charge
    ("Freight credit -$12,000", 12000), ("Charge $12,000", -12000), ("Switchgear $4,500.25", 4501),
    ("Item - $5,000", -5000), ("Range 100-200", -200), ("no figure here", 5), ("$100", True)])
def test_sign_mismatch_and_unsupported_amounts_are_not_supported(text, amount):
    assert not _supports_amount(cit(text), amount)


def test_missing_citation_is_unsupported():
    assert not _supports_amount(None, 1)
