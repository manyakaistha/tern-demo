#!/usr/bin/env python3
"""Compare Amber model prices across sources and optionally update config/pricing.yaml.

Sources compared (in precedence order):
  1. Owner overrides (optional ``--overrides`` JSON file)
  2. Local file (``config/pricing.yaml``)
  3. Automatic LiteLLM price list (fetched daily and cached to disk)

Usage:
    uv run --all-packages python scripts/sync_prices.py
    uv run --all-packages python scripts/sync_prices.py --write
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from amber_harness.price_sync import (
    FALLBACK_URL,
    KNOWN_MODELS,
    PRIMARY_URL,
    ModelPrice,
    SyncResult,
    default_cache_path,
    load_file_pricing,
    lookup_model_price,
    merge_prices,
    sync_price_catalog,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PRICING_FILE = ROOT / "config" / "pricing.yaml"

_PRICING_VERSION_RE = re.compile(r"^(\s*pricing_version\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
_MODELS_HEADER_RE = re.compile(r"^models\s*:\s*(?:#.*)?$")
_MODEL_FLOW_LINE_RE = re.compile(r"^(\s+)([^\s#:][^:]*?)(:\s*)(\{.*\})(\s*(?:#.*)?)$")


def _fmt_price(val: float | None) -> str:
    if val is None:
        return "-"
    d = Decimal(str(val)).normalize()
    s = format(d, "f")
    if "." not in s:
        return f"{s}.00"
    whole, frac = s.split(".", 1)
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"{whole}.{frac}"


def _format_flow_mapping(price: ModelPrice) -> str:
    cache_read = price.cache_read if price.cache_read is not None else price.input
    parts = [
        f"input: {_fmt_price(price.input)}",
        f"output: {_fmt_price(price.output)}",
        f"cache_read: {_fmt_price(cache_read)}",
    ]
    if price.cache_write is not None:
        parts.append(f"cache_write: {_fmt_price(price.cache_write)}")
    return "{" + ", ".join(parts) + "}"


def render_updated_pricing_yaml(
    original_text: str,
    *,
    pricing_version: str,
    updates: Mapping[str, ModelPrice],
    add_missing: bool = False,
) -> str:
    """Update ``config/pricing.yaml`` while preserving comments, order, and structure.

    Updates ``pricing_version`` and rewrites matching model flow-mapping lines in place,
    adding ``cache_write`` only where provided. Validates the resulting YAML before returning.
    """
    had_trailing_newline = original_text.endswith("\n")
    lines = original_text.splitlines()
    out_lines: list[str] = []

    version_updated = False
    in_models = False
    model_indent = "  "
    seen_models: set[str] = set()

    for line in lines:
        stripped = line.strip()
        if not in_models:
            vm = _PRICING_VERSION_RE.match(line)
            if vm and not version_updated:
                out_lines.append(f"{vm.group(1)}{pricing_version}{vm.group(3)}")
                version_updated = True
                continue
            if _MODELS_HEADER_RE.match(stripped):
                in_models = True
                out_lines.append(line)
                continue
            out_lines.append(line)
            continue

        # Inside models: section
        if stripped and not stripped.startswith("#") and not line[0].isspace():
            in_models = False
            out_lines.append(line)
            continue

        mm = _MODEL_FLOW_LINE_RE.match(line)
        if mm:
            indent, raw_key, sep, _mapping_str, trailing = mm.groups()
            model_indent = indent
            key = raw_key.strip().strip("'\"")
            seen_models.add(key)
            if key in updates:
                flow = _format_flow_mapping(updates[key])
                out_lines.append(f"{indent}{raw_key}{sep}{flow}{trailing}")
                continue

        out_lines.append(line)

    if not version_updated:
        insert_at = 0
        while insert_at < len(out_lines) and (
            not out_lines[insert_at].strip() or out_lines[insert_at].lstrip().startswith("#")
        ):
            insert_at += 1
        out_lines.insert(insert_at, f"pricing_version: {pricing_version}")

    if add_missing:
        missing = [mid for mid in updates if mid not in seen_models]
        if missing:
            if not any(_MODELS_HEADER_RE.match(ln.strip()) for ln in out_lines):
                out_lines.append("models:")
            for mid in missing:
                out_lines.append(f"{model_indent}{mid}: {_format_flow_mapping(updates[mid])}")

    rendered = "\n".join(out_lines) + ("\n" if had_trailing_newline else "")
    parsed = yaml.safe_load(rendered)
    if not isinstance(parsed, dict) or "pricing_version" not in parsed or not isinstance(parsed.get("models"), dict):
        raise ValueError("rendered pricing YAML failed structural validation")
    return rendered


def _fmt_tuple(p: ModelPrice | Mapping[str, Any] | None, *, include_1h: bool = False) -> str:
    if p is None:
        return "-"
    if isinstance(p, ModelPrice):
        inp, out, cr, cw, cw1h = p.input, p.output, p.cache_read, p.cache_write, p.cache_write_1h
    else:
        inp = p.get("input")
        out = p.get("output")
        cr = p.get("cache_read")
        cw = p.get("cache_write")
        cw1h = p.get("cache_write_1h")
    vals = [_fmt_price(inp), _fmt_price(out), _fmt_price(cr), _fmt_price(cw)]
    if include_1h:
        vals.append(_fmt_price(cw1h))
    return " / ".join(vals)


def _almost_equal(a: float | None, b: float | None) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= 1e-9


def _describe_diff(file_entry: Mapping[str, Any] | None, auto_price: ModelPrice | None) -> str:
    if file_entry is None and auto_price is None:
        return "UNPRICED"
    if file_entry is None:
        return "not in file (auto only)"
    if auto_price is None:
        return "unpriced in auto"

    diffs: list[str] = []
    for label, fval, aval in (
        ("in", file_entry.get("input"), auto_price.input),
        ("out", file_entry.get("output"), auto_price.output),
        ("cr", file_entry.get("cache_read"), auto_price.cache_read),
    ):
        if not _almost_equal(fval, aval):
            diffs.append(f"{label}: {_fmt_price(fval)}->{_fmt_price(aval)}")

    fcw = file_entry.get("cache_write")
    acw = auto_price.cache_write
    cw_note = None
    if not _almost_equal(fcw, acw):
        if fcw is None and acw is not None:
            cw_note = f"+cw {_fmt_price(acw)}"
        else:
            diffs.append(f"cw: {_fmt_price(fcw)}->{_fmt_price(acw)}")

    if not diffs and not cw_note:
        return "match"
    if not diffs and cw_note:
        return f"match ({cw_note})"
    if cw_note:
        diffs.append(cw_note)
    return ", ".join(diffs)


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    sep = "-+-".join("-" * w for w in widths)
    lines = [
        " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        sep,
    ]
    for row in rows:
        lines.append(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


def _load_overrides(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "models" in raw and isinstance(raw["models"], dict):
        return raw["models"]
    if not isinstance(raw, dict):
        raise ValueError("overrides JSON must be an object mapping model_id -> price dict")
    return raw


def _collect_models(
    file_models: Mapping[str, Any],
    overrides: Mapping[str, Any],
    explicit_models: Sequence[str] | None,
    file_only_models: bool,
) -> list[str]:
    if explicit_models:
        return list(dict.fromkeys(explicit_models))
    ordered: list[str] = list(file_models.keys())
    for mid in overrides:
        if mid not in ordered:
            ordered.append(mid)
    if not file_only_models:
        for mid in KNOWN_MODELS:
            if mid not in ordered:
                ordered.append(mid)
    return ordered


def _print_report(
    *,
    sync: SyncResult,
    pricing_file: Path,
    file_version: str,
    file_models: Mapping[str, Any],
    overrides: Mapping[str, Any],
    model_ids: Sequence[str],
) -> tuple[dict[str, ModelPrice], list[str]]:
    resolved = merge_prices(
        model_ids=model_ids,
        overrides=overrides,
        file_models=file_models,
        automatic_catalog=sync.catalog,
        fetched_at=sync.fetched_at,
        file_version=file_version,
    )

    status_label = sync.status
    if sync.status == "cached" and sync.stale:
        status_label = "cached (stale fallback)"

    print(f"Price sync status : {status_label}")
    print(f"Fetched at        : {sync.fetched_at or '-'}")
    print(f"Source URL        : {sync.source_url or '-'}")
    print(f"Cache path        : {sync.cache_path or '-'}")
    if sync.error:
        print(f"Sync warning      : {sync.error}")
    print(f"Pricing file      : {pricing_file} (version: {file_version})")
    print(f"Effective version : {resolved.pricing_version}")
    print()

    has_overrides = bool(overrides)
    headers = [
        "Model",
        "Effective",
        "File (in/out/cr/cw)",
        "Auto (in/out/cr/cw/cw1h)",
    ]
    if has_overrides:
        headers.append("Override (in/out/cr/cw)")
    headers.extend(["Auto key", "Diff (file vs auto)"])

    rows: list[list[str]] = []
    auto_updates: dict[str, ModelPrice] = {}
    mismatches: list[str] = []

    for mid in model_ids:
        f_entry = file_models.get(mid)
        a_price = lookup_model_price(sync.catalog, mid, fetched_at=sync.fetched_at) if sync.catalog else None
        if a_price is not None:
            auto_updates[mid] = a_price
        eff = resolved.sources.get(mid)
        eff_label = f"{eff.source}" if eff is not None else "unpriced"
        if eff is not None and eff.source == "automatic" and eff.fetched_date:
            eff_label = f"automatic ({eff.fetched_date})"
        diff = _describe_diff(f_entry, a_price)
        if f_entry is not None and not diff.startswith("match"):
            mismatches.append(f"{mid}: {diff}")
        auto_key = "-" if a_price is None else (a_price.matched_key or mid)
        row = [
            mid,
            eff_label,
            _fmt_tuple(f_entry),
            _fmt_tuple(a_price, include_1h=True),
        ]
        if has_overrides:
            row.append(_fmt_tuple(overrides.get(mid)))
        row.extend([auto_key, diff])
        rows.append(row)

    print(_render_table(headers, rows))
    print()
    print(
        f"Summary: {len(model_ids)} models | {len(resolved.models)} priced | "
        f"{len(resolved.unpriced)} unpriced | {len(mismatches)} file-vs-auto diffs"
    )
    if resolved.unpriced:
        print(f"Unpriced models: {', '.join(resolved.unpriced)}")
    return auto_updates, mismatches


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Compare and sync Amber model prices from the LiteLLM price list.")
    ap.add_argument("--pricing-file", type=Path, default=DEFAULT_PRICING_FILE, help="Path to config/pricing.yaml")
    ap.add_argument("--cache", type=Path, default=None, help="Path to on-disk LiteLLM catalog cache")
    ap.add_argument("--url", default=PRIMARY_URL, help="Primary LiteLLM price catalog URL")
    ap.add_argument("--fallback-url", default=FALLBACK_URL, help="Fallback GitHub contents API URL")
    ap.add_argument("--overrides", type=Path, default=None, help="Optional JSON file of owner price overrides")
    ap.add_argument("--models", nargs="+", default=None, help="Explicit model IDs to compare")
    ap.add_argument("--file-only-models", action="store_true", help="Only compare models present in config/pricing.yaml")
    ap.add_argument("--force", action="store_true", help="Force network refresh even if cache is fresh")
    ap.add_argument("--write", action="store_true", help="Update config/pricing.yaml in place")
    ap.add_argument(
        "--add-missing",
        action="store_true",
        help="With --write, also append automatic models not yet in config/pricing.yaml",
    )
    ap.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout in seconds")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pricing_file: Path = args.pricing_file
    file_version, file_models, _ = load_file_pricing(pricing_file)
    overrides = _load_overrides(args.overrides)
    model_ids = _collect_models(file_models, overrides, args.models, args.file_only_models)

    cache_path = args.cache if args.cache is not None else default_cache_path()
    sync = sync_price_catalog(
        cache_path=cache_path,
        primary_url=args.url,
        fallback_url=args.fallback_url or None,
        force=args.force,
        timeout=args.timeout,
    )

    auto_updates, _mismatches = _print_report(
        sync=sync,
        pricing_file=pricing_file,
        file_version=file_version,
        file_models=file_models,
        overrides=overrides,
        model_ids=model_ids,
    )

    if not args.write:
        return 0 if sync.ok else 1

    if not sync.ok:
        print(f"ERROR: refusing --write because automatic catalog sync failed: {sync.error}", file=sys.stderr)
        return 1

    version_date = sync.fetched_date or datetime.now(UTC).strftime("%Y-%m-%d")
    new_version = f"litellm-{version_date}"
    original_text = pricing_file.read_text(encoding="utf-8")
    updated_text = render_updated_pricing_yaml(
        original_text,
        pricing_version=new_version,
        updates=auto_updates,
        add_missing=args.add_missing,
    )
    tmp = pricing_file.with_name(f".{pricing_file.name}.tmp.{os.getpid()}")
    tmp.write_text(updated_text, encoding="utf-8")
    os.replace(tmp, pricing_file)
    print(f"Updated {pricing_file} (pricing_version: {new_version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
