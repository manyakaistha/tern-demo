import { PRODUCT_NAME } from "../brand";
import { useState } from "react";
import { ws } from "../api";
import { EmptyState, Resource, SourceBadge, useAsync } from "../resilience";
import { Panel } from "../ui";
import type { McpConnection, McpPreset } from "../workspaceTypes";

const SAMPLE_GOAL = "Procure the Alpha DC-02 switchgear package: collect quotes from qualified vendors and recommend an award";

const HEALTH_CLASS: Record<string, string> = { CONNECTED: "SUCCEEDED", DISCONNECTED: "PENDING", PAUSED: "PENDING" };

export function ProjectSelect({ projects, project, onChange }: { projects: { project_id: string; name: string }[]; project: string; onChange: (p: string) => void }) {
  if (!projects.length) return null;
  return (
    <label className="field inline"><span>Project</span>
      <select className="glass-field" value={project} onChange={(e) => onChange(e.target.value)} aria-label="Project">
        <option value="">Choose a project</option>
        {projects.map((p) => <option key={p.project_id} value={p.project_id}>{p.name}</option>)}
      </select></label>
  );
}

function ConnectedList({ connections, onChecked }: { connections: McpConnection[]; onChecked: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const check = async (id: string) => {
    setBusy(id); setErr(null);
    try { await ws.checkMcp(id); onChecked(); } catch (e) { setErr(e instanceof Error ? e.message : String(e)); } finally { setBusy(null); }
  };
  if (!connections.length) return <EmptyState title="No remote MCP servers connected" hint="Pick a preset or paste an endpoint URL above." />;
  return (
    <>
      {err && <p className="error" role="alert">{err}</p>}
      <ul className="cards">
        {connections.map((c) => (
          <li key={c.connection_id} className="card">
            <header><h3 className="clip">{c.url}</h3>
              <span className={`pill st-${HEALTH_CLASS[c.health.state] ?? "FAILED"}`}>{c.health.state === "DISCONNECTED" ? "Not checked" : c.health.state}</span></header>
            <p className="muted">{c.health.detail}</p>
            <div className="row wrap">
              <span className="muted small-text">{c.credential_present ? "Credential sealed in the vault (never shown)" : "No credential"}</span>
              <button className="btn small" disabled={busy === c.connection_id} onClick={() => void check(c.connection_id)}>Check connection</button>
            </div>
            <h4>Discovered toolsets</h4>
            {c.toolsets.length
              ? <ul>{c.toolsets.map((t) => <li key={t.name}>{t.tools.join(", ")}</li>)}</ul>
              : <p className="muted">None discovered yet. Run a check to list the server&apos;s tools.</p>}
            {c.toolsets.length > 0 && <p className="muted small-text">Tool names and any read-only hints come from the remote server and are not verified by {PRODUCT_NAME}.</p>}
          </li>
        ))}
      </ul>
    </>
  );
}

export function Onboarding({ onJobCreated, project, setProject }: { onJobCreated: (jobId: string) => void; project: string; setProject: (p: string) => void }) {
  const projects = useAsync(() => ws.projects(), []);
  const presets = useAsync(() => ws.mcpPresets(), [], 0);
  const conns = useAsync(() => ws.mcpConnections(), []);
  const [preset, setPreset] = useState<McpPreset | null>(null);
  const [url, setUrl] = useState("");
  const [credential, setCredential] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [sampleMsg, setSampleMsg] = useState<string | null>(null);

  const choose = (p: McpPreset) => { setPreset(p); setUrl(p.url ?? ""); setErr(null); };
  const connect = async () => {
    setBusy(true); setErr(null);
    try {
      await ws.connectMcp({ preset_id: preset?.preset_id ?? "custom", url: url.trim(), ...(credential ? { credential } : {}) }, project || undefined);
      conns.reload();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); } finally {
      setCredential(""); // never kept in the UI after a submit attempt; the server seals it and never returns it
      setBusy(false);
    }
  };
  const sample = async () => {
    setBusy(true); setSampleMsg(null);
    try {
      const env = await ws.createJob({ goal_text: SAMPLE_GOAL, client_request_id: "sample-project-alpha-dc02", project_ref: "alpha-dc02" }, project || undefined);
      if (env.result) { setSampleMsg(env.result.created ? "Sample project created." : "Sample project already exists."); onJobCreated(env.result.job_id); }
      else setSampleMsg(env.error?.message ?? "The sample job was not created.");
    } catch (e) { setSampleMsg(e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  };

  return (
    <div className="stack">
      <Panel title="1. Project" aside={projects.data && <SourceBadge kind={projects.data.source === "identity_store" ? "live" : "unavailable"} note={projects.data.note} />}>
        <Resource res={projects} rows={2}>{(p) => (
          p.projects.length
            ? <>
              <ProjectSelect projects={p.projects} project={project} onChange={setProject} />
              <ul className="cards">{p.projects.map((x) => <li key={x.project_id} className="card"><h3>{x.name}</h3><span className="muted mono">{x.project_id}</span></li>)}</ul>
            </>
            : <EmptyState title="No managed projects" hint={p.note ?? "Create a project in the identity store to scope jobs and roles."} />
        )}</Resource>
        <h4>Roles</h4>
        <Resource res={projects} rows={1}>{(p) => (
          <table className="grid"><thead><tr><th>Role</th><th>Can</th></tr></thead>
            <tbody>{Object.entries(p.roles).map(([r, perms]) => <tr key={r}><td>{r}</td><td>{perms.join(", ")}</td></tr>)}</tbody></table>
        )}</Resource>
      </Panel>

      <Panel title="2. Connect an official remote MCP server" aside={<SourceBadge kind="live" note="Endpoint stored; credential sealed in the vault; discovery via the remote MCP client" />}>
        <p className="muted small-text">Credentials are write-only: they are sealed in the vault and never shown again. A credential needs a project and a configured vault.</p>
        <Resource res={presets} rows={1}>{(d) => (
          <div className="row wrap" role="group" aria-label="MCP presets">
            {d.presets.map((p) => <button key={p.preset_id} className={`btn small${preset?.preset_id === p.preset_id ? " on" : ""}`} aria-pressed={preset?.preset_id === p.preset_id} onClick={() => choose(p)}>{p.label}</button>)}
          </div>
        )}</Resource>
        <div className="form-grid">
          <label className="field"><span>MCP endpoint URL</span>
            <input className="glass-field" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://" aria-label="MCP endpoint URL" /></label>
          <label className="field"><span>Credential (write-only)</span>
            <input className="glass-field" type="password" autoComplete="off" value={credential} onChange={(e) => setCredential(e.target.value)} placeholder="Token or key; never shown again" aria-label="MCP credential" /></label>
        </div>
        <div className="row"><button className="btn primary" disabled={busy || !url.trim()} onClick={() => void connect()}>Connect</button>
          {err && <span className="error" role="alert">{err}</span>}</div>
        <h4>Connected servers</h4>
        <Resource res={conns} rows={2}>{(c) => <ConnectedList connections={c} onChecked={conns.reload} />}</Resource>
      </Panel>

      <Panel title="3. Try a sample project">
        <p className="muted">Creates one real job through the same intake as any other job, so you can see plan review and decisions without connecting anything.</p>
        <div className="row"><button className="btn" disabled={busy} onClick={() => void sample()}>Create sample project</button>{sampleMsg && <span role="status">{sampleMsg}</span>}</div>
      </Panel>
    </div>
  );
}
