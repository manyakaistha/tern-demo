import type { ModelPrice, UsageBasis, UsageBucket, UsagePriceUpdate, UsagePrices, UsageReport, UsageSeriesPoint } from "../api";

export type UsageMetric = "cost" | "tokens";

// ---- Providers. Subscription CLIs first; colours follow the owner's preferred usage page.
export const PROVIDERS: Record<string, { label: string; color: string; subscription?: boolean }> = {
  codex_cli: { label: "Codex", color: "var(--text)", subscription: true },
  claude_code: { label: "Claude Code", color: "#d97757", subscription: true },
  anthropic: { label: "Anthropic API", color: "#8c7bd1" },
  openai: { label: "OpenAI API", color: "#4d9f8a" },
  groq: { label: "Groq", color: "#5b9bbd" },
  replay: { label: "Replay cache", color: "#a3a6ab" },
};
const FALLBACK_COLORS = ["#c08a3e", "#6f8fcf", "#b5649a", "#7a9a4a"];
export const providerLabel = (id: string) => PROVIDERS[id]?.label ?? id;
export function providerColor(id: string, resolveVar: (name: string) => string = (v) => v): string {
  const known = PROVIDERS[id]?.color;
  if (known) return known.startsWith("var(") ? resolveVar(known) : known;
  let h = 0;
  for (const ch of id) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return FALLBACK_COLORS[h % FALLBACK_COLORS.length];
}
/** Known providers in a fixed order, unknown ones after, restricted to those with activity. */
export function activeProviders(series: UsageSeriesPoint[], rows: { provider: string; cost_usd: number; total_tokens: number }[], metric: UsageMetric): string[] {
  const seen = new Set<string>();
  for (const r of [...series, ...rows]) if (r.total_tokens > 0 || r.cost_usd > 0) seen.add(r.provider);
  const value = (p: string) => rows.find((r) => r.provider === p)?.[metric === "cost" ? "cost_usd" : "total_tokens"] ?? 0;
  return [...seen].sort((a, b) => value(b) - value(a) || a.localeCompare(b));
}

// ---- Windows and buckets.
const HOUR = 3_600_000, DAY = 24 * HOUR;
export const PERIODS: { bucket: UsageBucket; label: string; title: string; buckets: number }[] = [
  { bucket: "hour", label: "Hourly", title: "Last 24 hours, one bar per hour", buckets: 24 },
  { bucket: "day", label: "Daily", title: "Last 30 days, one bar per day (UTC)", buckets: 30 },
];
export function windowFor(bucket: UsageBucket, now = Date.now()): { from: string; to: string } {
  const size = bucket === "hour" ? HOUR : DAY;
  const to = Math.ceil((now + 1) / size) * size;
  const count = PERIODS.find((p) => p.bucket === bucket)!.buckets;
  return { from: new Date(to - count * size).toISOString(), to: new Date(to).toISOString() };
}
export type ChartRow = { key: number; label: string; full: string; [provider: string]: number | string };
/** One row per bucket of the reported window (the series is sparse), one numeric column per provider. */
export function chartRows(report: UsageReport, providers: string[], metric: UsageMetric): ChartRow[] {
  const size = report.window.bucket === "hour" ? HOUR : DAY;
  const from = Date.parse(report.window.from), to = Date.parse(report.window.to);
  const rows = new Map<number, ChartRow>();
  for (let t = from; t < to && rows.size < 800; t += size) rows.set(t, blankRow(t, report.window.bucket, providers));
  for (const point of report.series) {
    const t = Math.floor(Date.parse(point.bucket_start) / size) * size;
    if (Number.isNaN(t)) continue;
    const row = rows.get(t) ?? blankRow(t, report.window.bucket, providers);
    rows.set(t, row);
    if (!providers.includes(point.provider)) continue;
    row[point.provider] = (row[point.provider] as number) + (metric === "cost" ? point.cost_usd : point.total_tokens);
  }
  return [...rows.values()].sort((a, b) => a.key - b.key);
}
function blankRow(t: number, bucket: UsageBucket, providers: string[]): ChartRow {
  const d = new Date(t);
  const label = bucket === "hour"
    ? d.toLocaleTimeString(undefined, { hour: "numeric", minute: d.getMinutes() ? "2-digit" : undefined })
    : d.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
  const full = bucket === "hour"
    ? d.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" })
    : d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
  return { key: t, label, full, ...Object.fromEntries(providers.map((p) => [p, 0])) };
}

// ---- Formatting. Cost figures always travel with a basis; unpriced usage is never rendered as $0.
const usdFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
export function money(v: number): string {
  if (v > 0 && v < 0.01) return "<$0.01";
  return usdFmt.format(v);
}
const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
const whole = new Intl.NumberFormat("en-US");
export const tokens = (v: number) => (v < 10_000 ? whole.format(v) : compact.format(v));
export const fullNumber = (v: number) => whole.format(v);
export const percent = (v: number) => `${(v * 100).toFixed(v > 0 && v < 0.1 ? 1 : 0)}%`;
export const BASIS_LABEL: Record<UsageBasis, string> = {
  billed: "Billed",
  imputed: "API estimate",
  reported: "Provider reported",
  replay: "Replay",
  unpriced: "Unpriced",
};
export const BASIS_HELP: Record<UsageBasis, string> = {
  billed: "Metered API call made with an API key, priced from the provider's usage.",
  imputed: "Subscription usage. Tokens come from the CLI's own report; cost is estimated at list API prices.",
  reported: "Dollar figure reported by the provider itself. Shown beside the computed cost, never added to it.",
  replay: "Served from the replay cache at no cost.",
  unpriced: "Tokens were measured but this model has no price. Excluded from cost, not counted as $0.",
};

// ---- Model price editor.
export const PRICE_FIELDS = [
  { key: "input", label: "Input", optional: false },
  { key: "output", label: "Output", optional: false },
  { key: "cache_read", label: "Cache read", optional: false },
  { key: "cache_write", label: "Cache write", optional: true },
  { key: "cache_write_1h", label: "Cache write (1h)", optional: true },
] as const;
export type PriceKey = (typeof PRICE_FIELDS)[number]["key"];
export type PriceRow = {
  id: string;
  model: string;
  values: Record<PriceKey, string>;
  alias: string;
  isNew: boolean;
  removed: boolean;
};
const str = (v: number | null | undefined) => (v === null || v === undefined ? "" : String(v));
export function rowsFromPrices(prices: UsagePrices): PriceRow[] {
  const ids = [...new Set([...Object.keys(prices.models), ...Object.keys(prices.mappings)])].sort();
  return ids.map((model) => {
    const p = prices.models[model];
    return {
      id: `m:${model}`,
      model,
      values: { input: str(p?.input), output: str(p?.output), cache_read: str(p?.cache_read), cache_write: str(p?.cache_write), cache_write_1h: str(p?.cache_write_1h) },
      alias: prices.mappings[model] ?? "",
      isNew: false,
      removed: false,
    };
  });
}
let nextId = 0;
export const newRow = (model = ""): PriceRow => ({
  id: `new:${++nextId}`, model, values: { input: "", output: "", cache_read: "", cache_write: "", cache_write_1h: "" }, alias: "", isNew: true, removed: false,
});
/** A price field is valid when it is a finite, non-negative decimal. Blank is valid only for optional fields. */
export function parsePrice(raw: string, optional: boolean): number | null | undefined {
  const t = raw.trim();
  if (t === "") return optional ? null : undefined;
  if (!/^\d*\.?\d+$|^\d+\.$/.test(t)) return undefined;
  const n = Number(t);
  return Number.isFinite(n) && n >= 0 ? n : undefined;
}
export type PricePlan = { update: UsagePriceUpdate; changed: Set<string>; errors: Map<string, string>; empty: boolean };
/** Validate the editor rows against the loaded prices and build the PUT body. Nothing is sent while errors exist. */
export function planPrices(prices: UsagePrices, rows: PriceRow[]): PricePlan {
  const models: Record<string, ModelPrice> = {}, mappings: Record<string, string> = {}, reset = new Set<string>();
  const errors = new Map<string, string>(), changed = new Set<string>();
  const counts = new Map<string, number>();
  for (const r of rows) if (!r.removed) counts.set(r.model.trim(), (counts.get(r.model.trim()) ?? 0) + 1);
  for (const r of rows) {
    const model = r.model.trim();
    const original = prices.models[model];
    const originalAlias = prices.mappings[model];
    if (r.removed) {
      if (!r.isNew) { reset.add(model); changed.add(r.id); }
      continue;
    }
    if (r.isNew) changed.add(r.id);
    if (model === "") { errors.set(r.id, "Enter a model ID."); continue; }
    if (r.isNew && (counts.get(model) ?? 0) > 1 || r.isNew && (original || originalAlias)) {
      errors.set(r.id, "This model already has a row. Edit its prices there."); continue;
    }
    const alias = r.alias.trim();
    if (alias !== "") {
      if (alias === model) { errors.set(r.id, "Map to a different model."); continue; }
      if (alias !== originalAlias) { mappings[model] = alias; changed.add(r.id); }
      continue;
    }
    if (originalAlias !== undefined) { reset.add(model); changed.add(r.id); }
    const parsed: Partial<Record<PriceKey, number | null>> = {};
    let bad: string | null = null;
    for (const f of PRICE_FIELDS) {
      const v = parsePrice(r.values[f.key], f.optional);
      if (v === undefined) {
        bad = r.values[f.key].trim() === "" ? `${f.label} is required.` : "Use non-negative numbers for prices.";
        break;
      }
      parsed[f.key] = v;
    }
    if (bad) {
      // A mapping-only row being cleared needs no price; anything else does.
      if (!(originalAlias !== undefined && !original && PRICE_FIELDS.every((f) => r.values[f.key].trim() === ""))) errors.set(r.id, bad);
      continue;
    }
    const next: ModelPrice = { input: parsed.input!, output: parsed.output!, cache_read: parsed.cache_read!, cache_write: parsed.cache_write ?? null, cache_write_1h: parsed.cache_write_1h ?? null };
    const same = original && PRICE_FIELDS.every((f) => (original[f.key] ?? null) === next[f.key]);
    if (!same) { models[model] = next; changed.add(r.id); }
  }
  // Mapping chains must terminate.
  const merged = new Map(Object.entries(prices.mappings));
  for (const m of reset) merged.delete(m);
  for (const [k, v] of Object.entries(mappings)) merged.set(k, v);
  for (const r of rows) {
    if (r.removed || errors.has(r.id)) continue;
    let cur = r.model.trim();
    const seen = new Set<string>();
    while (merged.has(cur)) {
      if (seen.has(cur)) { errors.set(r.id, "Model mappings cannot form a cycle."); break; }
      seen.add(cur);
      cur = merged.get(cur)!;
    }
  }
  const update: UsagePriceUpdate = {};
  if (Object.keys(models).length) update.models = models;
  if (Object.keys(mappings).length) update.mappings = mappings;
  if (reset.size) update.reset = [...reset].sort();
  return { update, changed, errors, empty: !update.models && !update.mappings && !update.reset };
}
