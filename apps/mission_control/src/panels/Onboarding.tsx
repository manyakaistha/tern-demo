import { useState } from "react";
import { ws } from "../api";
import { EmptyState, Resource, SourceBadge, useAsync } from "../resilience";
import { Panel } from "../ui";

const SAMPLE_GOAL = "Procure the Alpha DC-02 switchgear package: collect quotes from qualified vendors and recommend an award";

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

export function Onboarding({ onJobCreated, project, setProject }: { onJobCreated: (jobId: string) => void; project: string; setProject: (p: string) => void }) {
  const projects = useAsync(() => ws.projects(), []);
  const [busy, setBusy] = useState(false);
  const [sampleMsg, setSampleMsg] = useState<string | null>(null);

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

      <Panel title="2. Connect your apps">
        <p className="muted">Gmail, Slack, Jira and other apps are connected in <a href="?view=settings&section=connectors">Settings → Connectors</a>.</p>
      </Panel>

      <Panel title="3. Try a sample project">
        <p className="muted">Creates one real job through the same intake as any other job, so you can see plan review and decisions without connecting anything. The project, vendors, prices and quotes in it are fictional (synthetic demo data).</p>
        <div className="row"><button className="btn" disabled={busy} onClick={() => void sample()}>Create sample project</button>{sampleMsg && <span role="status">{sampleMsg}</span>}</div>
      </Panel>
    </div>
  );
}
