import { useState } from "react";
import { PRODUCT_NAME } from "../brand";
import { ws } from "../api";
import { QUARANTINE_FIXTURE } from "../fixtures";
import { EmptyState, Resource, useAsync } from "../resilience";
import { humanize, Json, Panel, workspaceCopy, workspaceTime } from "../ui";

const mailReasons: Record<string, string> = {
  UNMATCHED_THREAD: "No matching job",
  PARSE_FAILED: "Message could not be read",
};

function serviceReason(reason: string) {
  const cleaned = workspaceCopy(reason).replace(/\bamberd\b/gi, `${PRODUCT_NAME} service`);
  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
}

export function ConnectionsPanel() {
  const health = useAsync(() => ws.health(), []);
  const recon = useAsync(() => ws.reconciliation(), []);
  const quarantine = useAsync(() => ws.quarantine(), []);
  const [jobFor, setJobFor] = useState<Record<number, string>>({});
  const [actionErr, setActionErr] = useState<string | null>(null);

  async function act(id: number, action: "assign" | "dismiss") {
    setActionErr(null);
    try {
      await ws.resolveQuarantine(id, action, { job_id: jobFor[id]?.trim() || undefined });
      quarantine.reload();
    } catch (error) {
      setActionErr(error instanceof Error ? error.message : String(error));
    }
  }

  return (
    <div className="stack connection-panels">
      <Panel title="Connection health">
        <Resource res={health} rows={2}>{(value) => (
          !Object.keys(value.specialists).length ? (
            <>
              <EmptyState title="No connected services yet" hint="Connection status will appear here when services connect." />
              {value.reason && <details className="inspect"><summary>Details</summary><p>{serviceReason(value.reason)}</p></details>}
            </>
          ) : (
            <ul className="tickets">{Object.entries(value.specialists).map(([name, service]) => (
              <li key={name} className="ticket">
                <header><h3>{humanize(name.replace(/^mcp_/, ""))}</h3><span className="pill">{service.live && service.ready ? "Ready" : service.live ? "Connected, waiting" : "Unavailable"}</span></header>
                <details className="inspect"><summary>Details</summary><Json value={service} collapsed /></details>
              </li>
            ))}</ul>
          )
        )}</Resource>
      </Panel>
      <Panel title="Outgoing messages">
        <Resource res={recon} rows={2}>{(value) => (
          value.items.length === 0 ? (
            <EmptyState title="No sends to reconcile" hint="Sends with an uncertain outcome appear here." />
          ) : (
            <ul className="tickets">{value.items.map((item) => (
              <li key={item.idem_key} className="ticket">
                <header><h3>{humanize(item.action)}</h3><span className="pill st-STALE">Outcome unknown</span></header>
                <p>Provider evidence {item.provider_evidence ? "attached" : "pending"}</p>
                <details className="inspect"><summary>Details</summary><Json value={item} collapsed /></details>
              </li>
            ))}</ul>
          )
        )}</Resource>
      </Panel>
      <Panel title="Messages awaiting assignment">
        <Resource res={quarantine} rows={2}>{(value) => {
          const live = value.source === "live";
          const rows = live ? value.items : QUARANTINE_FIXTURE;
          return (
            <>
              {!live && <p className="banner banner-stale" role="note">Sample messages. Work mail is not connected yet.</p>}
              {actionErr && <p className="error" role="alert">{actionErr}</p>}
              {rows.length === 0 ? (
                <EmptyState title="No messages awaiting assignment" hint="Unmatched messages appear here for review." />
              ) : (
                <ul className="tickets">{rows.map((message) => (
                  <li key={message.quarantine_id} className="ticket">
                    <header><h3>{message.subject}</h3><span className="pill st-STALE">{mailReasons[message.reason] ?? "Needs review"}</span></header>
                    <p className="connection-mail-meta">{live && <span>{message.from}</span>}<time dateTime={message.received_at}>{workspaceTime(message.received_at)}</time></p>
                    {live && <div className="row wrap">
                      <input className="glass-field" placeholder="Job ID" aria-label="Job ID" value={jobFor[message.quarantine_id] ?? ""}
                        onChange={(event) => setJobFor((old) => ({ ...old, [message.quarantine_id]: event.target.value }))} />
                      <button className="btn small" disabled={!jobFor[message.quarantine_id]?.trim()} onClick={() => void act(message.quarantine_id, "assign")}>Assign to job</button>
                      <button className="btn ghost small" onClick={() => void act(message.quarantine_id, "dismiss")}>Dismiss</button>
                    </div>}
                    <details className="inspect"><summary>Details</summary>{!live && <p>From {message.from}</p>}<Json value={message} collapsed /></details>
                  </li>
                ))}</ul>
              )}
            </>
          );
        }}</Resource>
      </Panel>
    </div>
  );
}
