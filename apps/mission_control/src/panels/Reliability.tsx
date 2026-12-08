import { useEffect, useState } from "react";
import { ws, type JobReliability } from "../api";
import { humanize, Panel } from "../ui";

export function ReliabilityPanel({ jobId }: { jobId: string }) {
  const [data, setData] = useState<JobReliability | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    const load = () => ws.reliability(jobId).then(value => { if (active) { setData(value); setError(""); } })
      .catch((reason: Error) => { if (active) setError(reason.message); });
    setData(null);
    void load();
    const timer = window.setInterval(() => { void load(); }, 15_000);
    return () => { active = false; window.clearInterval(timer); };
  }, [jobId]);

  const acknowledge = async (incident: string) => {
    setBusy(incident); setError("");
    try { await ws.acknowledgeIncident(jobId, incident, "Reviewed in Mission Control"); setData(await ws.reliability(jobId)); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "Could not acknowledge this incident."); }
    finally { setBusy(null); }
  };
  return <Panel title="Reliability and open commitments">
    {error && <p className="error" role="alert">{error}</p>}
    {!data && !error && <p role="status">Checking persisted job state…</p>}
    {data && !data.incidents.length && <p className="muted">No active incidents were found in the recorded job state.</p>}
    {data && data.incidents.length > 0 && <>
      <p className="muted small-text">Acknowledging records that you have seen an incident. It leaves its underlying decision or recovery work open.</p>
      <ul className="cards">{data.incidents.map(incident => <li className="card" key={incident.incident_id}>
        <header><h3>{humanize(incident.kind)}</h3><span className={`pill st-${incident.severity === "CRITICAL" ? "FAILED" : "WAITING"}`}>{humanize(incident.severity)}</span></header>
        <p>{incident.summary}</p><p className="muted">{incident.next_action}</p>
        <p className="small-text muted">Source {incident.source_id} · {incident.clock_basis === "engine" ? "Job clock" : "Recorded time"}</p>
        {incident.acknowledged_by ? <p className="small-text">Acknowledged by {incident.acknowledged_by}</p>
          : data.can_acknowledge && <button className="btn small" type="button" disabled={busy === incident.incident_id}
            onClick={() => { void acknowledge(incident.incident_id); }}>{busy === incident.incident_id ? "Saving…" : "Acknowledge"}</button>}
      </li>)}</ul>
    </>}
  </Panel>;
}
