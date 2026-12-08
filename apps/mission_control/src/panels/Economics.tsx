import { useEffect, useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api";
import { PRODUCT_NAME } from "../brand";
import type { Economics, EconomicsReport } from "../types";
import { humanize, Panel, Segmented, usd } from "../ui";

const REPLAY_COST_NOTE = "This is a deterministic replay with 0 paid model calls, so $0.00 is not a live cost. Live cost per run is INCONCLUSIVE (no production-key run has been recorded). Planning ESTIMATE: about $1.09 per flagship run at list prices (not measured). See README, Models and cost per run.";
const LIVE_MODELS_NOTE = "A live run would use Claude Sonnet 5.5 for extraction, compliance and drafts, Claude Haiku 5.5 for tickets and entity leftovers, and Claude Opus 5.5 for the recommendation memo and award packet.";
const AXIS = { stroke: "#919199", fontSize: 11 } as const;
const tip = { contentStyle: { background: "#141414", border: "1px solid rgba(255,255,255,.14)", borderRadius: 10, color: "#ececee" }, cursor: { fill: "rgba(255,255,255,.04)" } };

export function EconomicsPanel({ jobId, jobEconomics }: { jobId: string; jobEconomics: Economics | null }) {
  const [scope, setScope] = useState<"job" | "all">("job");
  const [all, setAll] = useState<Economics | null>(null);
  const [report, setReport] = useState<EconomicsReport | null>(null);
  useEffect(() => { api.report().then(setReport).catch(() => setReport({ present: false })); }, []);
  useEffect(() => { if (scope === "all") api.economics().then((r) => setAll(r.economics)).catch(() => setAll(null)); }, [scope, jobEconomics]);

  const econ = scope === "job" ? jobEconomics : all;
  const verdict = report?.present ? report.report?.verdict : undefined;
  const measured = verdict === "MEASURED";

  const latency = useMemo(() => Object.entries(econ?.latency_ms_by_node_type ?? {}).map(([type, s]) => ({ type: humanize(type), p50: s.p50, p95: s.p95, n: s.n })), [econ]);
  const tokens = useMemo(() => Object.entries(econ?.tokens_by_model ?? {}).map(([model, m]) => ({ model, input: m.input_tokens, output: m.output_tokens, cache: m.cache_read_tokens, usd: m.cost_usd })), [econ]);
  const runs = useMemo(() => (econ?.cost_per_run.runs ?? []).map((r) => ({ run: r.job_id.slice(-8), amberd: r.amberd_cost_usd, specialist: r.specialist_cost_usd, total: r.total_cost_usd })), [econ]);

  return (
    <Panel title="Economics" aside={
      <>
        <span className={measured ? "pill st-SUCCEEDED" : "pill st-STALE"} title={report?.report?.verdict_reasons?.join("\n")}>
          {measured ? "MEASURED" : "ESTIMATE"}
        </span>
        <Segmented
          label="Scope"
          value={scope}
          onChange={(id) => setScope(id as typeof scope)}
          options={[{ id: "job", label: "This job" }, { id: "all", label: "All jobs" }]}
        />
      </>}>
      <details className="note"><summary>How these figures were obtained</summary>
        <p>{report === null ? "Checking for a measurement report…" : measured ? "A measurement report is available." : "The figures are estimates based on the recorded runs."}</p>
        {report?.present && <p className="mono">{report.run_dir} · {verdict} · {report.report?.verdict_reasons?.join(" · ")}</p>}
      </details>
      {!econ ? <p className="muted">Loading telemetry…</p> : (
        <div className="charts">
          {(econ.cost_per_run.runs.length === 0 || econ.cost_per_run.runs.every((r) => r.total_cost_usd === 0)) && <p className="muted" role="note">{REPLAY_COST_NOTE}</p>}
          <div className="stat-row">
            <div className="stat"><span>Mean $/run</span><b className="num">{usd(econ.cost_per_run.mean_usd, 5)}</b></div>
            <div className="stat"><span>Total</span><b className="num">{usd(econ.cost_per_run.total_usd, 5)}</b></div>
            <div className="stat"><span>Runs</span><b className="num">{econ.cost_per_run.runs.length}</b></div>
            <div className="stat"><span>Spans</span><b className="num">{econ.span_count}</b></div>
          </div>
          <figure>
            <figcaption>$ per run ({PRODUCT_NAME} service LLM + specialist usage)</figcaption>
            {runs.length === 0 || runs.every((r) => r.total === 0)
              ? <p className="empty">{REPLAY_COST_NOTE}</p>
              : <ResponsiveContainer width="100%" height={200}><BarChart data={runs}><CartesianGrid stroke="rgba(255,255,255,.07)" vertical={false} /><XAxis dataKey="run" {...AXIS} /><YAxis {...AXIS} tickFormatter={(v: number) => `$${v}`} /><Tooltip {...tip} /><Legend /><Bar dataKey="amberd" stackId="a" fill="#7fd1e8" name={`${PRODUCT_NAME} service LLM`} /><Bar dataKey="specialist" stackId="a" fill="#d7b46a" name="specialists" /></BarChart></ResponsiveContainer>}
          </figure>
          <figure>
            <figcaption>Tokens by model</figcaption>
            {tokens.length === 0 ? <p className="empty">No model usage recorded: this deterministic replay makes 0 paid model calls. {LIVE_MODELS_NOTE}</p>
              : <ResponsiveContainer width="100%" height={200}><BarChart data={tokens}><CartesianGrid stroke="rgba(255,255,255,.07)" vertical={false} /><XAxis dataKey="model" {...AXIS} /><YAxis {...AXIS} /><Tooltip {...tip} /><Legend /><Bar dataKey="input" stackId="t" fill="#7fd1e8" name="input" /><Bar dataKey="output" stackId="t" fill="#8fd19e" name="output" /><Bar dataKey="cache" stackId="t" fill="#b9b9c4" name="cache read" /></BarChart></ResponsiveContainer>}
          </figure>
          <figure className="wide">
            <figcaption>Step duration in milliseconds · median and 95th percentile</figcaption>
            {latency.length === 0 ? <p className="empty">No completed node attempts yet.</p>
              : <ResponsiveContainer width="100%" height={Math.max(180, latency.length * 38)}><BarChart data={latency} layout="vertical" margin={{ left: 40 }}><CartesianGrid stroke="rgba(255,255,255,.07)" horizontal={false} /><XAxis type="number" {...AXIS} /><YAxis type="category" dataKey="type" width={150} {...AXIS} /><Tooltip {...tip} /><Legend /><Bar dataKey="p50" fill="#7fd1e8" name="p50" /><Bar dataKey="p95" fill="#d7b46a" name="p95" /></BarChart></ResponsiveContainer>}
            {latency.length > 0 && <table className="grid">
              <thead><tr><th>node type</th><th className="r">n</th><th className="r">p50 ms</th><th className="r">p95 ms</th></tr></thead>
              <tbody>{latency.map((l) => <tr key={l.type}><td className="mono">{l.type}</td><td className="r num">{l.n}</td><td className="r num">{l.p50}</td><td className="r num">{l.p95}</td></tr>)}</tbody>
            </table>}
          </figure>
        </div>
      )}
      <span hidden>{jobId}</span>
    </Panel>
  );
}
