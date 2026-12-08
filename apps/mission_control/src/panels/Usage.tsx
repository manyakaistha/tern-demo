import { PRODUCT_NAME } from "../brand";
import { useCallback, useEffect, useMemo, useRef, useState, type Ref } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { ApiError, usage, type UsageBucket, type UsageModelRow, type UsagePrices, type UsageReport, type UsageTotals } from "../api";
import { Panel } from "../ui";
import {
  activeProviders, BASIS_HELP, BASIS_LABEL, chartRows, fullNumber, money, newRow, parsePrice, PERIODS, percent, planPrices, PRICE_FIELDS,
  providerColor, providerLabel, rowsFromPrices, tokens, windowFor, type PriceRow, type UsageMetric,
} from "./usageModel";
import "./usage.css";

const AXIS = { stroke: "#8a8e95", fontSize: 11, tickLine: false, axisLine: false } as const;
const cssVar = (v: string) => {
  const name = v.replace(/^var\((--[\w-]+)\)$/, "$1");
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#242728";
};
const color = (provider: string) => providerColor(provider, cssVar);

function explain(reason: unknown, what: string): string {
  if (reason instanceof ApiError) {
    if (reason.status === 401 || reason.status === 403) return `This credential cannot read ${what}. Workspace usage needs the usage:read scope.`;
    if (reason.status === 404) return `This server does not provide ${what} yet.`;
    return `Could not load ${what}: ${reason.message}`;
  }
  return `Could not load ${what}. Check the connection and refresh.`;
}

export function UsageIcon() {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden="true">
    <path d="M4 20h16 M7 16v-5 M12 16V6 M17 16v-8" />
  </svg>;
}

/** Cost with its basis: usage that is entirely unpriced is labelled, never shown as $0. */
const onlyUnpriced = (t: UsageTotals) => t.cost_usd === 0 && t.unpriced_calls > 0 && t.unpriced_calls + t.replay_calls >= t.calls;
const costText = (t: UsageTotals) => (onlyUnpriced(t) ? "Unpriced" : money(t.cost_usd));

export function UsagePage({ headingRef, embedded = false }: { headingRef?: Ref<HTMLHeadingElement>; embedded?: boolean }) {
  const [bucket, setBucket] = useState<UsageBucket>("day");
  const [metric, setMetric] = useState<UsageMetric>("cost");
  const [report, setReport] = useState<UsageReport | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [prices, setPrices] = useState<UsagePrices | null>(null);
  const [pricesError, setPricesError] = useState("");
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const [pendingModel, setPendingModel] = useState<string | null>(null);
  const seq = useRef(0);

  const load = useCallback(async (b: UsageBucket) => {
    const mine = ++seq.current;
    setLoading(true);
    try {
      const next = await usage.report({ ...windowFor(b), bucket: b });
      if (mine === seq.current) { setReport(next); setError(""); }
    } catch (reason) {
      if (mine === seq.current) setError(explain(reason, "usage"));
    } finally {
      if (mine === seq.current) setLoading(false);
    }
  }, []);
  const loadPrices = useCallback(async () => {
    try { setPrices(await usage.prices()); setPricesError(""); }
    catch (reason) { setPricesError(explain(reason, "model prices")); }
  }, []);
  useEffect(() => { void load(bucket); }, [bucket, load]);
  useEffect(() => { void loadPrices(); }, [loadPrices]);
  const refresh = () => { void load(bucket); void loadPrices(); };

  const current = report;
  const providers = useMemo(() => current ? activeProviders(current.series, current.by_provider, metric) : [], [current, metric]);
  const empty = Boolean(current && current.totals.calls === 0 && current.series.length === 0 && current.by_model.length === 0);

  return <div className="usage-page" aria-busy={loading}>
    <div className="page-heading usage-heading">
      <div>
        {!embedded && <div className="overline">Workspace</div>}
        {embedded
          ? <h2 id="settings-usage" className="settings-title" ref={headingRef} tabIndex={-1}>Usage &amp; spend</h2>
          : <h1 ref={headingRef} tabIndex={-1}>Usage</h1>}
        <p>Model spend and tokens across {PRODUCT_NAME}'s jobs, with the basis of every figure.</p>
      </div>
      <div className="usage-controls">
        <div className="usage-seg" role="radiogroup" aria-label="Usage period">
          {PERIODS.map((p) => <button key={p.bucket} type="button" role="radio" aria-checked={bucket === p.bucket} title={p.title}
            className={bucket === p.bucket ? "on" : ""} onClick={() => setBucket(p.bucket)}>{p.label}</button>)}
        </div>
        <div className="usage-seg" role="radiogroup" aria-label="Usage metric">
          {(["cost", "tokens"] as const).map((m) => <button key={m} type="button" role="radio" aria-checked={metric === m}
            className={metric === m ? "on" : ""} onClick={() => setMetric(m)}>{m === "cost" ? "Cost" : "Tokens"}</button>)}
        </div>
        <button className="btn small" type="button" onClick={refresh} disabled={loading} aria-busy={loading} aria-label="Refresh usage">
          <RefreshGlyph spinning={loading} />{loading ? "Refreshing…" : "Refresh"}
        </button>
      </div>
    </div>
    {error && <div className="banner banner-err" role="alert">{error}<button className="btn small" type="button" onClick={refresh}>Retry</button></div>}
    {!current && !error && <p className="muted" role="status">Loading usage…</p>}
    {current && <>
      <ChartPanel report={current} metric={metric} providers={providers} hidden={hidden} empty={empty}
        onToggle={(p) => setHidden((h) => { const n = new Set(h); if (n.has(p)) n.delete(p); else n.add(p); return n; })} />
      <TotalsPanel totals={current.totals} metric={metric} />
      <BreakdownPanel rows={current.by_model} metric={metric} />
      {current.unpriced.length > 0 && <UnpricedPanel report={current} onSetPrice={(m) => setPendingModel(m)} />}
      <p className="usage-foot muted">
        Window {new Date(current.window.from).toLocaleString()} – {new Date(current.window.to).toLocaleString()} · pricing <span className="mono">{current.pricing_version}</span>
      </p>
    </>}
    <PricesPanel prices={prices} error={pricesError} pendingModel={pendingModel} onPendingTaken={() => setPendingModel(null)}
      onSaved={() => { void loadPrices(); void load(bucket); }} />
  </div>;
}

function RefreshGlyph({ spinning }: { spinning: boolean }) {
  return <svg className={spinning ? "usage-spin" : undefined} width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
    <path d="M20 11a8 8 0 1 0-2.3 5.7 M20 4v7h-7" />
  </svg>;
}

function BasisLine({ totals, metric }: { totals: UsageTotals; metric: UsageMetric }) {
  if (totals.calls === 0) return <p className="usage-basis">No model calls in this window</p>;
  if (metric === "tokens") return <p className="usage-basis">{fullNumber(totals.total_tokens)} processed tokens · {fullNumber(totals.calls)} calls</p>;
  const parts: string[] = [];
  if (totals.billed_usd > 0) parts.push(`Billed ${money(totals.billed_usd)}`);
  if (totals.imputed_usd > 0) parts.push(`API estimate ${money(totals.imputed_usd)}`);
  if (!parts.length) parts.push(onlyUnpriced(totals) ? "No priced usage" : totals.replay_calls > 0 && totals.cost_usd === 0 ? "Replay" : "Billed");
  return <p className="usage-basis">
    <span>{parts.join(" + ")}</span>
    {totals.reported_usd > 0 && <span title={BASIS_HELP.reported}> · Provider reported {money(totals.reported_usd)} (not added)</span>}
    {totals.replay_calls > 0 && <span title={BASIS_HELP.replay}> · {fullNumber(totals.replay_calls)} replay {totals.replay_calls === 1 ? "call" : "calls"} at $0</span>}
    {totals.unpriced_calls > 0 && <span className="usage-warn" title={BASIS_HELP.unpriced}> · API estimate excludes {fullNumber(totals.unpriced_calls)} unpriced {totals.unpriced_calls === 1 ? "call" : "calls"}</span>}
  </p>;
}

function ChartPanel({ report, metric, providers, hidden, empty, onToggle }: {
  report: UsageReport; metric: UsageMetric; providers: string[]; hidden: Set<string>; empty: boolean; onToggle: (p: string) => void;
}) {
  const hourly = report.window.bucket === "hour";
  const title = hourly
    ? metric === "tokens" ? "Hourly processed tokens by provider" : "Hourly cost by provider"
    : metric === "tokens" ? "Daily processed tokens by provider" : "Daily cost by provider";
  const shown = providers.filter((p) => !hidden.has(p));
  const rows = useMemo(() => chartRows(report, providers, metric), [report, providers, metric]);
  const fmt = (v: number) => (metric === "cost" ? money(v) : tokens(v));
  const byProvider = (p: string) => report.by_provider.find((r) => r.provider === p);
  return <Panel title={title} aside={<span className="usage-kicker">{hourly ? "Last 24 hours" : "Last 30 days"}</span>}>
    <div className="usage-headline">
      <b className="num" data-testid="usage-total">{metric === "cost" ? costText(report.totals) : fmt(report.totals.total_tokens)}</b>
      <BasisLine totals={report.totals} metric={metric} />
    </div>
    {empty ? <div className="usage-empty" role="status"><strong>No activity in this window.</strong><span>Model calls made by {PRODUCT_NAME}'s jobs will appear here.</span></div>
      : metric === "cost" && onlyUnpriced(report.totals) ? <div className="usage-empty" role="status"><strong>No priced usage in this window.</strong>
        <span>{tokens(report.totals.total_tokens)} tokens were used by models without a price. Switch to Tokens to see them, or set a price below.</span></div> : <>
      <figure className="usage-chart" aria-label={title}>
        <ResponsiveContainer width="100%" height={230}>
          <BarChart data={rows} margin={{ top: 8, right: 4, left: 0, bottom: 0 }} barCategoryGap={hourly ? "18%" : "22%"}>
            <CartesianGrid stroke="#eceef0" vertical={false} />
            <XAxis dataKey="label" {...AXIS} interval="preserveStartEnd" minTickGap={18} />
            <YAxis {...AXIS} width={56} tickFormatter={(v: number) => (metric === "cost" ? `$${v < 1 && v > 0 ? v.toFixed(2) : Math.round(v)}` : tokens(v))} />
            <Tooltip cursor={{ fill: "rgba(36,39,40,.05)" }} content={({ active, payload }) => {
              if (!active || !payload?.length) return null;
              const row = payload[0].payload as Record<string, number | string>;
              const sum = shown.reduce((s, p) => s + Number(row[p] ?? 0), 0);
              return <div className="usage-tip"><b>{String(row.full)}</b>
                {shown.filter((p) => Number(row[p]) > 0).map((p) => <div key={p}><i style={{ background: color(p) }} />{providerLabel(p)}<span>{fmt(Number(row[p]))}</span></div>)}
                <div className="usage-tip-total">Total<span>{fmt(sum)}</span></div></div>;
            }} />
            {shown.map((p, i) => <Bar key={p} dataKey={p} stackId="usage" fill={color(p)} isAnimationActive={false}
              radius={i === shown.length - 1 ? [2, 2, 0, 0] : 0} name={providerLabel(p)} />)}
          </BarChart>
        </ResponsiveContainer>
      </figure>
      <ul className="usage-legend" aria-label="Providers">
        {providers.map((p) => {
          const r = byProvider(p);
          return <li key={p}><button type="button" aria-pressed={!hidden.has(p)} onClick={() => onToggle(p)} title={hidden.has(p) ? "Show in chart" : "Hide from chart"}>
            <i style={{ background: color(p) }} />{providerLabel(p)}
            {PROVIDERS_SUB.has(p) && metric === "cost" && <em>API estimate</em>}
            <span className="num">{!r ? "—" : metric === "tokens" ? fmt(r.total_tokens)
              : r.unpriced_calls > 0 && r.cost_usd === 0 ? "Unpriced"
              : r.unpriced_calls > 0 ? `${fmt(r.cost_usd)} + unpriced` : fmt(r.cost_usd)}</span>
          </button></li>;
        })}
      </ul>
    </>}
  </Panel>;
}
const PROVIDERS_SUB = new Set(["claude_code", "codex_cli"]);

function SegmentBar({ label, segments, format }: { label: string; segments: { key: string; label: string; value: number; color: string }[]; format: (v: number) => string }) {
  const sum = segments.reduce((s, x) => s + x.value, 0);
  return <div className="usage-segments">
    <div className="usage-segments-head"><h3>{label}</h3><span className="num">{format(sum)}</span></div>
    <div className="usage-bar" aria-hidden="true">
      {sum > 0 ? segments.filter((s) => s.value > 0).map((s) => <span key={s.key} style={{ flexGrow: s.value, background: s.color }} />) : <span className="usage-bar-empty" />}
    </div>
    <dl>{segments.map((s) => <div key={s.key}><dt><i style={{ background: s.color }} />{s.label}</dt>
      <dd className="num">{format(s.value)}<small>{sum > 0 ? percent(s.value / sum) : "—"}</small></dd></div>)}</dl>
  </div>;
}
const TYPE_COLORS = { input: "#4966b1", cache_read: "#9fb2dc", cache_write: "#c08a3e", cache_write_1h: "#a56530", output: "#327158" };

function TotalsPanel({ totals, metric }: { totals: UsageTotals; metric: UsageMetric }) {
  const tokenSegments = [
    { key: "input", label: "Uncached input", value: totals.input_tokens, color: TYPE_COLORS.input },
    { key: "cache_read", label: "Cache read", value: totals.cache_read_tokens, color: TYPE_COLORS.cache_read },
    { key: "cache_write_1h", label: "Cache write (1h)", value: totals.cache_write_1h_tokens ?? 0, color: TYPE_COLORS.cache_write_1h },
    { key: "cache_write", label: "Cache write", value: totals.cache_write_tokens - (totals.cache_write_1h_tokens ?? 0), color: TYPE_COLORS.cache_write },
    { key: "output", label: "Output", value: totals.output_tokens, color: TYPE_COLORS.output },
  ];
  const costSegments = tokenSegments.map((s) => ({ ...s, label: s.key === "input" ? "Input" : s.label, value: totals.cost_by_type[s.key as keyof UsageTotals["cost_by_type"]] }));
  return <Panel title="Totals">
    <dl className="usage-stats">
      <Stat label="Cost" value={costText(totals)} note={totals.calls === 0 ? "No calls" : onlyUnpriced(totals) ? "Tokens have no known price" : totals.imputed_usd > 0 ? (totals.billed_usd > 0 ? "Billed + API estimate" : "API estimate") : "Billed"} />
      <Stat label="Processed tokens" value={tokens(totals.total_tokens)} title={fullNumber(totals.total_tokens)} />
      <Stat label="Cached input" value={tokens(totals.cache_read_tokens)} title={fullNumber(totals.cache_read_tokens)} />
      <Stat label="Uncached input" value={tokens(totals.input_tokens)} title={fullNumber(totals.input_tokens)} />
      <Stat label="Output" value={tokens(totals.output_tokens)} title={fullNumber(totals.output_tokens)}
        note={totals.reasoning_tokens > 0 ? `${tokens(totals.reasoning_tokens)} reasoning` : undefined} />
      <Stat label="Cache savings" value={money(totals.cache_savings_usd)} note="vs. uncached input price" />
      <Stat label="Cache hit rate" value={percent(totals.cache_hit_rate)} note="cache read ÷ all input" />
      <Stat label="Calls" value={fullNumber(totals.calls)} note={totals.error_calls > 0 ? `${fullNumber(totals.error_calls)} failed` : undefined} />
    </dl>
    <div className="usage-types">
      <SegmentBar label="Tokens by type" segments={tokenSegments} format={tokens} />
      {metric === "cost" && <SegmentBar label="Cost by type" segments={costSegments} format={money} />}
    </div>
  </Panel>;
}
function Stat({ label, value, note, title }: { label: string; value: string; note?: string; title?: string }) {
  return <div className="usage-stat"><dt>{label}</dt><dd className="num" title={title}>{value}</dd>{note && <dd className="usage-note">{note}</dd>}</div>;
}

function CostCell({ row }: { row: UsageModelRow }) {
  if (!row.priced || row.basis === "unpriced") return <span className="usage-tag unpriced" title={BASIS_HELP.unpriced}>Unpriced</span>;
  if (row.basis === "replay") return <span className="usage-tag replay" title={BASIS_HELP.replay}>Replay $0</span>;
  return <span title={row.reported_usd > 0 ? `Provider reported ${money(row.reported_usd)} (not added)` : undefined}>{money(row.cost_usd)}</span>;
}

function BreakdownPanel({ rows, metric }: { rows: UsageModelRow[]; metric: UsageMetric }) {
  const key = metric === "cost" ? "cost_usd" : "total_tokens";
  const sorted = [...rows].sort((a, b) => b[key] - a[key] || b.total_tokens - a.total_tokens);
  const denom = sorted.reduce((s, r) => s + (r.priced || metric === "tokens" ? r[key] : 0), 0);
  return <Panel title="Breakdown" aside={<span className="usage-kicker">By model · USD per figure basis</span>}>
    <div className="usage-table-wrap">
      <table className="grid usage-table" aria-label="Usage breakdown">
        <thead><tr>
          <th className="r">#</th><th>Model</th><th>Basis</th>
          <th className="r">Input</th><th className="r">Cache read</th><th className="r">Cache write</th><th className="r">Output</th>
          <th className="r">Total</th><th className="r">Cost</th><th className="r">Share</th>
        </tr></thead>
        <tbody>
          {sorted.length === 0 ? <tr><td colSpan={10} className="usage-empty-cell">No activity in this window.</td></tr>
            : sorted.map((r, i) => {
              const share = denom > 0 && (r.priced || metric === "tokens") ? r[key] / denom : null;
              return <tr key={`${r.provider}:${r.model}`} className={r.priced ? undefined : "usage-row-unpriced"}>
                <td className="r muted">{i + 1}</td>
                <td><span className="usage-model"><i style={{ background: color(r.provider) }} /><span><b className="mono">{r.model}</b><small>{providerLabel(r.provider)} · {fullNumber(r.calls)} calls</small></span></span></td>
                <td><span className={`usage-tag ${r.basis}`} title={BASIS_HELP[r.basis]}>{BASIS_LABEL[r.basis]}</span></td>
                <td className="r num" title={fullNumber(r.input_tokens)}>{tokens(r.input_tokens)}</td>
                <td className="r num" title={fullNumber(r.cache_read_tokens)}>{tokens(r.cache_read_tokens)}</td>
                <td className="r num" title={fullNumber(r.cache_write_tokens)}>{tokens(r.cache_write_tokens)}</td>
                <td className="r num" title={fullNumber(r.output_tokens)}>{tokens(r.output_tokens)}</td>
                <td className="r num" title={fullNumber(r.total_tokens)}>{tokens(r.total_tokens)}</td>
                <td className="r num"><CostCell row={r} /></td>
                <td className="r num">{share === null ? "—" : <span className="usage-share"><span style={{ width: `${Math.max(2, share * 100)}%` }} />{percent(share)}</span>}</td>
              </tr>;
            })}
        </tbody>
      </table>
    </div>
  </Panel>;
}

function UnpricedPanel({ report, onSetPrice }: { report: UsageReport; onSetPrice: (model: string) => void }) {
  const tokensTotal = report.unpriced.reduce((s, r) => s + r.total_tokens, 0);
  return <Panel title="Unpriced" aside={<span className="usage-tag unpriced">{tokens(tokensTotal)} tokens have no known price</span>}>
    <p className="muted small-text">These models have measured tokens but no price, so they are left out of cost totals rather than counted as $0. Set a price or map them to a priced model below.</p>
    <table className="grid usage-table" aria-label="Unpriced models">
      <thead><tr><th>Model</th><th>Provider</th><th className="r">Calls</th><th className="r">Tokens</th><th className="r">Cost</th><th /></tr></thead>
      <tbody>{report.unpriced.map((r) => <tr key={`${r.provider}:${r.model}`}>
        <td className="mono">{r.model}</td><td>{providerLabel(r.provider)}</td>
        <td className="r num">{fullNumber(r.calls)}</td><td className="r num" title={fullNumber(r.total_tokens)}>{tokens(r.total_tokens)}</td>
        <td className="r"><span className="usage-tag unpriced">Unpriced</span></td>
        <td className="r"><button className="btn small" type="button" onClick={() => onSetPrice(r.model)}>Set price</button></td>
      </tr>)}</tbody>
    </table>
  </Panel>;
}

function PricesPanel({ prices, error, pendingModel, onPendingTaken, onSaved }: {
  prices: UsagePrices | null; error: string; pendingModel: string | null; onPendingTaken: () => void; onSaved: () => void;
}) {
  const [rows, setRows] = useState<PriceRow[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [saved, setSaved] = useState(false);
  const [readOnly, setReadOnly] = useState(false);
  const panel = useRef<HTMLDivElement>(null);
  // Rows follow the server's prices unless they hold a draft relative to the prices they were built from.
  const reseed = useRef(true);
  const basis = useRef<UsagePrices | null>(null);
  const rowsNow = useRef(rows);
  rowsNow.current = rows;
  useEffect(() => {
    if (!prices) return;
    const before = basis.current;
    const drafted = before !== null && (() => { const p = planPrices(before, rowsNow.current); return p.changed.size > 0 || p.errors.size > 0; })();
    if (reseed.current || !drafted) {
      setRows(rowsFromPrices(prices));
      if (!reseed.current && before?.pricing_version !== prices.pricing_version) setSaved(false);
      reseed.current = false;
    }
    basis.current = prices;
  }, [prices]);
  useEffect(() => {
    if (!pendingModel || !prices) return;
    setRows((rs) => rs.some((r) => r.model === pendingModel) ? rs : [...rs, newRow(pendingModel)]);
    onPendingTaken();
    requestAnimationFrame(() => {
      panel.current?.scrollIntoView({ behavior: "smooth", block: "start" });
      panel.current?.querySelector<HTMLInputElement>(`input[data-model="${CSS.escape(pendingModel)}"]`)?.focus();
    });
  }, [pendingModel, prices, onPendingTaken]);

  const plan = useMemo(() => prices ? planPrices(prices, rows) : null, [prices, rows]);
  const dirty = Boolean(plan && (plan.changed.size > 0 || plan.errors.size > 0));
  const update = (id: string, patch: Partial<PriceRow>) => { setSaved(false); setRows((rs) => rs.map((r) => (r.id === id ? { ...r, ...patch } : r))); };
  const save = async () => {
    if (!plan || plan.errors.size || plan.empty) return;
    setSaving(true); setSaveError("");
    try { await usage.savePrices(plan.update); reseed.current = true; setSaved(true); onSaved(); }
    catch (reason) {
      if (reason instanceof ApiError && (reason.status === 401 || reason.status === 403)) { setReadOnly(true); setSaveError("Only workspace administrators can change model prices."); }
      else if (reason instanceof ApiError && reason.status === 422) setSaveError(`The server refused these prices: ${reason.message}`);
      else setSaveError("Could not save. Try again.");
    } finally { setSaving(false); }
  };
  const discard = () => { if (prices) setRows(rowsFromPrices(prices)); setSaveError(""); setSaved(false); };
  const models = prices ? Object.keys(prices.models).sort() : [];

  return <div ref={panel} id="usage-prices"><Panel title="Model prices" aside={<>
    {prices && <span className="usage-kicker mono">{prices.pricing_version}</span>}
    <button className="btn small" type="button" disabled={!prices || readOnly} onClick={() => { setSaved(false); setRows((rs) => [...rs, newRow()]); }}>+ Add model price</button>
  </>}>
    {error && <p className="error" role="alert">{error}</p>}
    {!prices && !error && <p className="muted" role="status">Loading prices…</p>}
    {prices && <>
      <p className="muted small-text">USD per 1M tokens. Cache write prices may be left blank. The 1-hour price defaults to the cache write price. A mapped model is priced as the model it maps to. Saved prices apply to cost computed afterwards: recorded billed cost is not rewritten, and API estimates are recomputed from tokens at current prices.</p>
      <div className="usage-table-wrap">
        <table className="grid usage-prices" aria-label="Model prices">
          <thead><tr><th>Model ID</th>{PRICE_FIELDS.map((f) => <th key={f.key} className="r">{f.label}{f.optional && <small> optional</small>}</th>)}<th>Map to</th><th>Source</th><th /></tr></thead>
          <tbody>
            {rows.length === 0 && <tr><td colSpan={9} className="usage-empty-cell">No model prices yet. Add a row to set one.</td></tr>}
            {rows.map((r) => {
              const err = plan?.errors.get(r.id);
              const entry = prices.models[r.model];
              const mapped = r.alias.trim() !== "";
              const overridable = r.isNew || entry?.source === "override" || prices.mappings[r.model] !== undefined;
              const changed = plan?.changed.has(r.id);
              return <tr key={r.id} className={[r.removed && "usage-removed", changed && "usage-changed", err && "usage-invalid"].filter(Boolean).join(" ") || undefined}>
                <td>{r.isNew
                  ? <input className="glass-field usage-input mono" aria-label="New model ID" placeholder="New model ID" value={r.model} list="usage-models"
                      data-model={r.model} onChange={(e) => update(r.id, { model: e.target.value })} />
                  : <span className="mono">{r.model}</span>}
                  {err && <p className="usage-err" role="alert">{err}</p>}
                </td>
                {PRICE_FIELDS.map((f) => <td key={f.key} className="r">
                  <input className="glass-field usage-input num" inputMode="decimal" aria-label={`${f.label} price for ${r.model || "new model"}`}
                    placeholder={mapped ? "—" : f.optional ? "Optional" : "0.00"} disabled={mapped || r.removed || readOnly} data-model={f.key === "input" ? r.model : undefined}
                    aria-invalid={(Boolean(err) && !mapped && parsePrice(r.values[f.key], f.optional) === undefined) || undefined}
                    value={r.values[f.key]} onChange={(e) => update(r.id, { values: { ...r.values, [f.key]: e.target.value } })} />
                </td>)}
                <td><input className="glass-field usage-input mono" aria-label={`Map ${r.model || "new model"} to`} placeholder="—" list="usage-models"
                  disabled={r.removed || readOnly} value={r.alias} onChange={(e) => update(r.id, { alias: e.target.value })} /></td>
                <td className="small-text muted" title={entry?.source_note ?? (entry?.fetched_date ? `Automatic (${entry.fetched_date})` : undefined)}>{r.isNew ? "New" : r.removed ? "Automatic after saving" : mapped && !entry ? "Mapping" : entry?.source === "override" ? "Custom" : "Automatic"}</td>
                <td className="r">{r.isNew
                  ? <button className="btn ghost small" type="button" onClick={() => setRows((rs) => rs.filter((x) => x.id !== r.id))} aria-label="Remove new model">Remove row</button>
                  : r.removed
                    ? <button className="btn ghost small" type="button" onClick={() => update(r.id, { removed: false })} aria-label={`Undo reset for ${r.model}`}>Undo reset</button>
                    : overridable && <button className="btn ghost small" type="button" disabled={readOnly} onClick={() => update(r.id, { removed: true })}
                        aria-label={`Reset price for ${r.model} to automatic`}>Reset to automatic</button>}</td>
              </tr>;
            })}
          </tbody>
        </table>
      </div>
      <datalist id="usage-models">{models.map((m) => <option key={m} value={m} />)}</datalist>
      <div className="usage-savebar">
        <span className={dirty ? "usage-dirty" : "muted"} role="status">
          {saving ? "Saving…" : dirty ? `Not saved · ${plan!.changed.size} ${plan!.changed.size === 1 ? "change" : "changes"}${plan!.errors.size ? ` · ${plan!.errors.size} to fix` : ""}` : saved ? "Saved" : readOnly ? "Read-only access" : "All prices saved"}
        </span>
        {saveError && <span className="usage-err" role="alert">{saveError}</span>}
        <button className="btn small" type="button" disabled={!dirty || saving} onClick={discard}>Discard changes</button>
        <button className="btn primary small" type="button" disabled={!dirty || saving || readOnly || Boolean(plan?.errors.size) || Boolean(plan?.empty)} onClick={() => { void save(); }}>
          {saving ? "Saving…" : "Save changes"}</button>
      </div>
    </>}
  </Panel></div>;
}
