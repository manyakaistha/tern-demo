import { PRODUCT_NAME } from "../brand";
import { Background, Controls, Handle, MarkerType, Position, ReactFlow } from "@xyflow/react";
import type { Edge, Node, NodeProps } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { Citation, Dag, DagNode, NodeDetail, NodeStatus } from "../types";
import { Json, STEP_STATUS, stepLabel, WorkspaceText } from "../ui";

import { useDecisionContext } from "./useDecisionContext";

type FlowData = { node: DagNode; selected: boolean; title: string };
type StatusFlowNode = Node<FlowData, "status">;

const W = 196;
const H = 58;
const GAP_X = 70;
const GAP_Y = 26;

/** Layered left-to-right layout: column = longest path from a root, rows sorted by id. */
export function layout(dag: Dag): Map<string, { x: number; y: number }> {
  const parents = new Map<string, string[]>();
  for (const n of dag.nodes) parents.set(n.node_id, []);
  for (const e of dag.edges) parents.get(e.to)?.push(e.from);
  const depth = new Map<string, number>();
  const visit = (id: string, stack: Set<string>): number => {
    const known = depth.get(id);
    if (known !== undefined) return known;
    if (stack.has(id)) return 0;
    stack.add(id);
    const d = Math.max(-1, ...(parents.get(id) ?? []).map((p) => visit(p, stack))) + 1;
    stack.delete(id);
    depth.set(id, d);
    return d;
  };
  dag.nodes.forEach((n) => visit(n.node_id, new Set()));
  const cols = new Map<number, string[]>();
  for (const n of dag.nodes) {
    const d = depth.get(n.node_id) ?? 0;
    cols.set(d, [...(cols.get(d) ?? []), n.node_id]);
  }
  const tallest = Math.max(1, ...[...cols.values()].map((c) => c.length));
  const pos = new Map<string, { x: number; y: number }>();
  for (const [d, ids] of cols) {
    ids.sort();
    const offset = ((tallest - ids.length) * (H + GAP_Y)) / 2;
    ids.forEach((id, i) => pos.set(id, { x: d * (W + GAP_X), y: offset + i * (H + GAP_Y) }));
  }
  return pos;
}

function StatusNodeView({ data }: NodeProps<StatusFlowNode>) {
  const { node, selected } = data;
  return (
    <div className={`dag-node st-${node.status}${selected ? " is-selected" : ""}`} style={{ width: W, height: H }}>
      <Handle type="target" position={Position.Left} isConnectable={false} />
      <div className="dag-node-id"><WorkspaceText text={data.title} /></div>
      <div className="dag-node-meta">
        <span className="dag-node-status">{STEP_STATUS[node.status]}</span>
      </div>
      <Handle type="source" position={Position.Right} isConnectable={false} />
    </div>
  );
}

const nodeTypes = { status: StatusNodeView };

export const STATUS_ORDER: NodeStatus[] = ["RUNNING", "READY", "WAITING", "PENDING", "STALE", "FAILED", "SUCCEEDED", "SATISFIED", "SKIPPED", "CANCELLED"];

export function DagPanel({ jobId, dag, onOpenCitation }: { jobId: string; dag: Dag | null; onOpenCitation: (c: Citation) => void }) {
  const { names } = useDecisionContext(jobId, dag);
  const [graphOpen, setGraphOpen] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  useEffect(() => setSelected(null), [jobId]);

  const { nodes, edges } = useMemo(() => {
    if (!dag) return { nodes: [] as StatusFlowNode[], edges: [] as Edge[] };
    const pos = layout(dag);
    const status = new Map(dag.nodes.map((n) => [n.node_id, n.status]));
    return {
      nodes: dag.nodes.map<StatusFlowNode>((n) => ({
        id: n.node_id, type: "status", position: pos.get(n.node_id) ?? { x: 0, y: 0 },
        data: { node: n, selected: n.node_id === selected, title: stepLabel(n.node_id, names) }, draggable: false,
      })),
      edges: dag.edges.map<Edge>((e) => ({
        id: `${e.from}->${e.to}`, source: e.from, target: e.to, type: "smoothstep",
        markerEnd: { type: MarkerType.ArrowClosed, width: 14, height: 14 },
        className: status.get(e.to) === "STALE" || status.get(e.from) === "STALE" ? "edge-stale" : "",
      })),
    };
  }, [dag, names, selected]);

  const counts = useMemo(() => {
    const c = new Map<string, number>();
    dag?.nodes.forEach((n) => c.set(n.status, (c.get(n.status) ?? 0) + 1));
    return STATUS_ORDER.filter((s) => c.has(s)).map((s) => [s, c.get(s)!] as const);
  }, [dag]);

  const phases = [
    { title: "Prepare", ids: /^(await_context|directory|need_date|allowances|spec|project_context|hitl_plan|window|late|parties)$/ },
    { title: "Gather quotes", ids: /^(rfq_send|await_quote)$/ },
    { title: "Compare bids", ids: /^(quote|schedule_risk|level_bids|recommend)$/ },
    { title: "Decide and act", ids: /./ },
  ];
  const groups = phases.map((phase, index) => ({
    ...phase,
    steps: dag?.nodes.filter((node) => phases.findIndex((group) => group.ids.test(node.node_id.split(":")[0])) === index) ?? [],
  })).filter((group) => group.steps.length);

  return (
    <div className={`dag-wrap${selected ? " has-drawer" : ""}`}>
      <section className="workflow glass-surface">
        <header className="workflow-head">
          <div><h2>Live workflow</h2><p className="muted">Expand a phase to see its steps and inspect their evidence.</p></div>
          <span className="pill st-SUCCEEDED">{(dag?.nodes ?? []).filter((n) => ["SUCCEEDED", "SATISFIED"].includes(n.status)).length} of {dag?.nodes.length ?? 0} done</span>
        </header>
        {!groups.length && <p className="muted">{dag ? `${PRODUCT_NAME} has not created a plan yet.` : "Loading workflow…"}</p>}
        <div className="phase-grid">
          {groups.map(({ title, steps }) => (
            <details className="phase" key={title}>
              <summary>
                <strong>{title}</strong>
                <span className="muted">{steps.length} steps</span>
                <span className="phase-state">{steps.some((n) => n.status === "STALE") ? "Needs recheck" :
                  steps.some((n) => n.status === "FAILED") ? "Failed" :
                  steps.every((n) => ["SUCCEEDED", "SATISFIED", "SKIPPED"].includes(n.status)) ? "Done" :
                  steps.some((n) => n.status === "RUNNING") ? "Running" :
                  steps.some((n) => n.status === "WAITING") ? "Waiting" : "Upcoming"}</span>
              </summary>
              <ul className="plain">
                {steps.map((n) => <li key={n.node_id}><button className={`step-btn st-${n.status}`} aria-pressed={selected === n.node_id} onClick={() => setSelected(n.node_id)}>
                  <WorkspaceText text={stepLabel(n.node_id, names)} /> <span>{STEP_STATUS[n.status]}</span>
                </button></li>)}
              </ul>
            </details>
          ))}
        </div>
        <details className="graph-details" onToggle={(event) => setGraphOpen(event.currentTarget.open)}>
          <summary>Dependency graph</summary>
          {graphOpen && <div className="dag-canvas">
        <div className="dag-legend" role="list" aria-label="Node status counts">
          {counts.map(([s, n]) => <span role="listitem" key={s} className={`legend st-${s}`}>{STEP_STATUS[s]} <b className="num">{n}</b></span>)}
        </div>
        {dag && dag.nodes.length === 0 && <p className="empty">This job has no plan yet.</p>}
        <ReactFlow
          nodes={nodes} edges={edges} nodeTypes={nodeTypes} fitView fitViewOptions={{ padding: 0.12 }} minZoom={0.15}
          nodesConnectable={false} nodesDraggable={false} proOptions={{ hideAttribution: true }}
          onNodeClick={(_, n) => setSelected(n.id)} onPaneClick={() => setSelected(null)}
        >
          <Background gap={28} color="rgba(255,255,255,0.05)" />
          <Controls showInteractive={false} />
        </ReactFlow>
          </div>}
        </details>
      </section>
      {selected && <NodeDrawer jobId={jobId} nodeId={selected} title={stepLabel(selected, names)} status={dag?.nodes.find((n) => n.node_id === selected)?.status} onClose={() => setSelected(null)} onOpenCitation={onOpenCitation} />}
    </div>
  );
}

function NodeDrawer({ jobId, nodeId, title, status, onClose, onOpenCitation }: {
  jobId: string; nodeId: string; title: string; status?: NodeStatus; onClose: () => void; onOpenCitation: (c: Citation) => void;
}) {
  const [detail, setDetail] = useState<NodeDetail | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setDetail(null);
    setErr(null);
    api.node(jobId, nodeId).then((d) => live && setDetail(d)).catch((e: Error) => live && setErr(e.message));
    return () => { live = false; };
  }, [jobId, nodeId, status]);

  return (
    <aside className="drawer" aria-label="Workflow step">
      <header className="drawer-head">
        <div>
          <h3><WorkspaceText text={title} /></h3>
        </div>
        <div className="row">{status && <span className={`pill st-${status}`}>{STEP_STATUS[status]}</span>}<button className="btn ghost" onClick={onClose} aria-label="Close node drawer">Close</button></div>
      </header>
      <div className="drawer-body">
        {err && <p className="error">{err}</p>}
        {!detail && !err && <p className="muted">Loading step details…</p>}
        {detail && (
          <>
            {detail.node.last_error && <p className="error mono">{detail.node.last_error}</p>}
            <h4>Citations <span className="num muted">{detail.citations.length}</span></h4>
            {detail.citations.length === 0 && <p className="muted">No citations on this node.</p>}
            <ul className="cite-list">
              {detail.citations.map((c) => (
                <li key={c.citation_id}>
                  <button className="cite-btn" onClick={() => onOpenCitation(c)}>
                    <span className="mono">{c.page ? `p. ${c.page} · ` : ""}Open source ↗</span>
                    <span className="cite-quote">{c.quoted_text}</span>
                    <span className={c.verified ? "ok" : "warn"}>{c.verified ? "verified" : "unverified"}</span>
                  </button>
                </li>
              ))}
            </ul>
            <details className="inspect"><summary>Details</summary>
            <p className="mono">{nodeId}</p>
            <dl className="kv">
              <dt>attempt</dt><dd className="num">{detail.node.attempt} / {detail.node.max_attempts}</dd>
              <dt>fingerprint</dt><dd className="mono">{detail.node.input_fingerprint?.slice(0, 16) ?? "-"}</dd>
              <dt>output</dt><dd className="mono">{detail.node.output_ref?.slice(0, 23) ?? "none yet"}</dd>
            </dl>
              <Json value={{ node: detail.node, spans: detail.spans, reads: detail.reads, envelope: detail.result_envelope ?? detail.output }} collapsed />
            </details>
          </>
        )}
      </div>
    </aside>
  );
}
