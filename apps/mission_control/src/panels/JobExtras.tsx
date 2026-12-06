import { PRODUCT_NAME } from "../brand";
import { useState } from "react";
import { ws } from "../api";
import { EmptyState, Resource, useAsync } from "../resilience";
import type { Citation } from "../types";
import { humanize, Panel, shortTime } from "../ui";
import type { ApprovalPacket, EffectPacket, EvidenceHit } from "../workspaceTypes";

/** Exact rendered effect(s) an approval would authorise: recipients, subject, body, attachments, amounts/terms. */
export function EffectPackets({ packet }: { packet: ApprovalPacket | undefined }) {
  if (!packet) return null;
  if (packet.source === "elicitation") return <p className="muted small-text">Information request from a connected tool; your answer is returned to it.</p>;
  if (!packet.effects.length) return <p className="muted small-text">This decision does not send anything outside {PRODUCT_NAME}.</p>;
  return (
    <div className="packets" aria-label="Exact effect">
      {packet.effects.map((e: EffectPacket, i) => {
        const args = (e.args ?? {}) as Record<string, unknown>;
        const to = e.to_addrs ?? (Array.isArray(args.to_addrs) ? (args.to_addrs as string[]) : undefined);
        const vendor = e.vendor_id ?? (typeof args.vendor_id === "string" ? args.vendor_id : undefined);
        return (
        <dl key={`${e.request_hash ?? e.node_id ?? i}`} className="packet">
          <dt>Action</dt><dd>{e.connector}/{e.action}{e.mode ? ` (${e.mode === "DRAFT" ? "draft only" : e.mode.toLowerCase()})` : ""}</dd>
          {vendor && <><dt>Vendor</dt><dd>{vendor}</dd></>}
          {typeof args.erp_item_id === "string" && <><dt>ERP item</dt><dd>{args.erp_item_id}</dd></>}
          {typeof args.budget_code === "string" && <><dt>Budget code</dt><dd>{args.budget_code}</dd></>}
          {to && <><dt>To</dt><dd>{to.join(", ")}</dd></>}
          {e.subject !== undefined && <><dt>Subject</dt><dd>{e.subject}</dd></>}
          {typeof e.body === "string" && <><dt>Body</dt><dd><pre className="mono">{e.body}</pre></dd></>}
          {typeof e.leveled_total_usd === "number" && <><dt>Leveled total</dt><dd>${(e.leveled_total_usd as number).toLocaleString("en-US")}</dd></>}
          {e.terms !== undefined && e.terms !== null && <><dt>Terms</dt><dd><pre className="mono">{JSON.stringify(e.terms, null, 1)}</pre></dd></>}
          {Array.isArray(e.attachments) && e.attachments.length > 0 && <><dt>Attachments</dt><dd>{e.attachments.map((a) => typeof a === "string" ? a : JSON.stringify(a)).join(", ")}</dd></>}
          {typeof e.amount_usd === "number" && <><dt>Amount</dt><dd>${(e.amount_usd as number).toLocaleString("en-US", { minimumFractionDigits: 2 })}</dd></>}
          {e.request_hash && <><dt>Request hash</dt><dd className="mono clip">{e.request_hash}</dd></>}
        </dl>
        );
      })}
    </div>
  );
}

const CATEGORY_CLASS: Record<string, string> = { decision: "st-WAITING", problem: "st-FAILED", delay: "st-STALE", revision: "st-STALE", action: "st-SUCCEEDED" };

export function TimelinePanel({ jobId }: { jobId: string }) {
  const res = useAsync(() => ws.timeline(jobId), [jobId], 6000);
  return (
    <Panel title="What happened">
      <Resource res={res} rows={5}>{(entries) => (
        entries.length === 0 ? <EmptyState title="No activity yet" /> : (
          <ol className="timeline">{entries.map((e) => (
            <li key={e.seq}><span className={`pill ${CATEGORY_CLASS[e.category]}`}>{humanize(e.category)}</span>
              <span>{e.text}{e.reason ? ` (${humanize(e.reason)})` : ""}</span>
              <span className="muted small-text">{e.actor} · {shortTime(e.at)}</span></li>))}</ol>)
      )}</Resource>
    </Panel>
  );
}

export function EvidenceSearchPanel({ jobId, onOpen, citations }: { jobId: string; onOpen: (c: Citation) => void; citations: Citation[] }) {
  const [q, setQ] = useState("");
  const [applied, setApplied] = useState("");
  const res = useAsync(() => ws.evidence(jobId, applied), [jobId, applied], 0);
  const open = (h: EvidenceHit) => { const c = citations.find((x) => x.citation_id === h.citation_id); if (c) onOpen(c); };
  return (
    <Panel title="Search evidence">
      <form className="row" onSubmit={(e) => { e.preventDefault(); setApplied(q.trim()); }}>
        <input className="glass-field grow" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search quoted text, source, or citation id" aria-label="Search evidence" />
        <button className="btn" type="submit">Search</button>
      </form>
      <Resource res={res} rows={3}>{(d) => (
        d.hits.length === 0 ? <EmptyState title={applied ? `No evidence matches "${applied}"` : "No cited evidence yet"} hint={`${d.total} citation${d.total === 1 ? "" : "s"} on this job.`} /> : (
          <ul className="tickets">{d.hits.map((h) => (
            <li key={h.citation_id} className="ticket"><header><h3>{h.quoted_text ?? h.citation_id}</h3><span className="pill st-SUCCEEDED">{h.anchor_type === "EMAIL_SPAN" ? "Email" : h.page !== null ? `Page ${h.page}` : h.anchor_type}</span></header>
              <p className="muted small-text">{h.source_label ?? h.artifact_id} {h.verified === false ? " · unverified" : ""}</p>
              <div className="row"><button className="btn small" onClick={() => open(h)}>Open in source</button></div></li>))}</ul>)
      )}</Resource>
    </Panel>
  );
}

function download(name: string, text: string, type: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url; a.download = name; a.click();
  URL.revokeObjectURL(url);
}

export function CompletionPanel({ jobId }: { jobId: string }) {
  const res = useAsync(() => ws.completion(jobId), [jobId], 6000);
  const [err, setErr] = useState<string | null>(null);
  const exportAs = async (format: "json" | "markdown") => {
    setErr(null);
    try { download(`audit_${jobId}.${format === "json" ? "json" : "md"}`, await ws.auditExport(jobId, format), format === "json" ? "application/json" : "text/markdown"); }
    catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  };
  return (
    <Panel title="Completion and audit" aside={<div className="row"><button className="btn small" onClick={() => void exportAs("json")}>Export JSON</button><button className="btn small" onClick={() => void exportAs("markdown")}>Export Markdown</button></div>}>
      {err && <p className="error" role="alert">{err}</p>}
      <Resource res={res} rows={3}>{(c) => (
        <>
          <p>Outcome: <b>{c.outcome ? humanize(c.outcome) : "Still in progress"}</b></p>
          <table className="grid"><thead><tr><th>State</th><th>Count</th><th>Source</th></tr></thead>
            <tbody>{(Object.entries(c.states) as [string, { count: number | null; source: string; reason?: string }][]).map(([k, s]) => (
              <tr key={k}><td>{humanize(k)}</td><td className="num">{s.count ?? "unknown"}</td><td className="muted">{s.source === "unavailable" ? `not tracked yet (${s.reason ?? "pending"})` : s.source}</td></tr>))}</tbody></table>
          {c.handed_off.length > 0 && <><h4>Handed off to a person</h4><ul>{c.handed_off.map((h) => <li key={h}>{h}</li>)}</ul></>}
        </>
      )}</Resource>
    </Panel>
  );
}
