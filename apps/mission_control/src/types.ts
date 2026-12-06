export type NodeStatus =
  | "PENDING" | "READY" | "RUNNING" | "WAITING" | "SUCCEEDED" | "FAILED"
  | "STALE" | "SATISFIED" | "SKIPPED" | "CANCELLED";

export interface Job {
  job_id: string;
  goal_text: string;
  job_type: string | null;
  status: string;
  plan_version: number;
  last_event_seq: number;
  max_usd: number;
  spent_usd: number;
  llm_calls: number;
  created_at: string;
  updated_at: string;
  node_counts: Record<string, number>;
  open_hitl: number;
  goal_spec?: { package_id?: string; objective?: string; budget_cap_usd?: number; [key: string]: unknown };
}

export interface JobFile { artifact_id: string; logical_name: string; revision: string; supersedes: string | null; mime_type: string; byte_size: number; blob_url: string; created_at: string }

export interface DagNode {
  node_id: string;
  node_type: string;
  status: NodeStatus;
  params: Record<string, unknown>;
  side_effecting: boolean;
  attempt: number;
  max_attempts: number;
  output_ref: string | null;
  input_fingerprint: string | null;
  last_error: string | null;
  updated_at: string;
}

export interface DagEdge { from: string; to: string; kind: string }
export interface Dag { job_id: string; nodes: DagNode[]; edges: DagEdge[]; last_event_seq: number }

export interface EventRow {
  seq: number;
  event_type: string;
  node_id: string | null;
  actor: string;
  plan_version: number;
  created_at: string;
  payload: Record<string, unknown>;
}

export interface HitlOption { option_id?: string; id?: string; label?: string; effect?: string }
export interface Ticket {
  hitl_id: string;
  node_id: string;
  trigger_type: string;
  severity: string;
  status: "OPEN" | "APPROVED" | "REJECTED" | "EDITED" | "EXPIRED" | "CANCELLED" | "SUPERSEDED";
  superseded: boolean;
  actionable: boolean;
  title: string;
  question: string;
  options: HitlOption[];
  proposed_diff: unknown;
  citation_ids: string[];
  decision_nonce: string;
  resolution: Record<string, unknown> | null;
  resolved_by: string | null;
  resolved_at: string | null;
  created_at: string;
}

export interface LedgerEntry {
  idem_key: string;
  node_id: string;
  connector: string;
  action: string;
  mode: string;
  status: "PREPARED" | "COMMITTED" | "FAILED" | "COMPENSATED" | "UNKNOWN_OUTCOME";
  external_ref: string | null;
  prepared_at: string;
  committed_at: string | null;
}

export interface Citation {
  citation_id: string;
  artifact_id: string;
  anchor_type: string;
  page?: number;
  bbox?: [number, number, number, number];
  coordinate_space: string | null;
  quoted_text: string;
  verified: boolean;
  verifier?: string;
  sheet_cell?: string;
  email_id?: string;
  node_ids?: string[];
  source_label?: string;
  bbox_source?: string;
  blob_url?: string | null;
  artifact?: { logical_name: string; revision: string; mime_type: string; kind: string } | null;
}

export interface Span {
  span_id: string;
  node_id: string | null;
  span_kind: string;
  name: string;
  model: string | null;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  duration_ms: number | null;
  status: string;
  started_at: string;
  attrs: Record<string, unknown>;
}

export interface Summary { n: number; p50: number | null; p95: number | null; min: number | null; max: number | null; mean: number | null }
export interface Economics {
  basis: string;
  percentile_method: string;
  latency_ms_by_node_type: Record<string, Summary & { outcomes: Record<string, number> }>;
  tokens_by_model: Record<string, {
    calls: number; input_tokens: number; output_tokens: number; cache_read_tokens: number; cost_usd: number; source: string[];
  }>;
  cost_per_run: {
    runs: { job_id: string; llm_calls: number; total_cost_usd: number; amberd_cost_usd: number; specialist_cost_usd: number }[];
    mean_usd: number | null;
    total_usd: number;
  };
  span_count: number;
}

export interface EconomicsReport {
  present: boolean;
  path?: string;
  run_dir?: string;
  report?: { verdict: string; mode?: string; provider?: string; verdict_reasons?: string[]; non_production_warning?: string | null;
    started_at?: string; cost?: Record<string, unknown>; latency?: { by_node_type?: Record<string, Summary> } };
}

export interface NodeDetail {
  node: DagNode;
  spans: Span[];
  reads: { read_kind: string; read_key: string; version_ref: string }[];
  events: EventRow[];
  output: unknown;
  result_envelope: unknown;
  citations: Citation[];
}

export interface Envelope<T = Record<string, unknown>> {
  status: string;
  result?: T;
  citations?: Citation[];
  ui_citations?: Record<string, Partial<Citation>>;
  error?: { code: string; message: string };
  warnings?: { code: string; message: string }[];
}
