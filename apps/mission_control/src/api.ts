import type { ActivitySnapshot, KillResult } from "./activity/types";
import type {
  Citation, Dag, Economics, EconomicsReport, Envelope, EventRow, Job, JobFile, LedgerEntry, NodeDetail, Span, Ticket,
} from "./types";
import type {
  ApprovalPacket, Autonomy, CapabilityManifest, ConnectorsResponse, Completion, ConnectionHealth, EvidenceSearch, JobCreateRequest, JobCreateResponse,
  McpConnectRequest, McpConnection, McpPreset, NextActions, PlanReview, Quarantine, Reconciliation, TimelineEntry,
  WorkspaceProjects, WorkspaceSources,
} from "./workspaceTypes";

// Same-origin requests; vite proxies /api and /demo (see vite.config.ts and README).
// Production credentials are entered at runtime and live only in this tab's memory.
// The public hosted demo (scripts/demo.py --public sets VITE_PUBLIC_DEMO=1) compiles its per-boot token into the
// bundle so visitors skip sign-in; it only guards synthetic data (docs/hosting.md, Known limits).
let sessionToken = import.meta.env.DEV || import.meta.env.VITE_PUBLIC_DEMO === "1"
  ? ((import.meta.env.VITE_AMBER_TOKEN as string | undefined) ?? "") : "";
let runtimeMode: "development" | "identity" = "development";

export function setRuntimeMode(mode: "development" | "identity"): void {
  runtimeMode = mode;
}

export function setSessionToken(token: string): void {
  sessionToken = token.trim();
}

export function clearSessionToken(): void {
  sessionToken = "";
}

export function authHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return sessionToken ? { Authorization: `Bearer ${sessionToken}`, ...extra } : extra;
}

export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { ...init, headers: authHeaders({ Accept: "application/json", ...(init?.headers as Record<string, string>) }) });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const err = body?.error as { code?: string; message?: string } | undefined;
    throw new ApiError(res.status, err?.code ?? `HTTP_${res.status}`, err?.message ?? res.statusText);
  }
  return body as T;
}

export const api = {
  jobs: () => request<{ jobs: Job[] }>("/api/jobs").then((r) => r.jobs),
  dag: (id: string) => request<Dag>(`/api/jobs/${id}/dag`),
  node: (id: string, node: string) => request<NodeDetail>(`/api/jobs/${id}/nodes/${encodeURIComponent(node)}`),
  events: async (id: string): Promise<EventRow[]> => {
    const out: EventRow[] = [];
    let after = 0;
    for (let i = 0; i < 50; i++) {
      const page = await request<{ events: EventRow[]; next_seq: number | null }>(`/api/jobs/${id}/events?after_seq=${after}&limit=500`);
      out.push(...page.events);
      if (page.next_seq === null) break;
      after = page.next_seq;
    }
    return out;
  },
  files: (id: string) => request<{ artifacts: JobFile[] }>(`/api/jobs/${id}/artifacts`).then(r => r.artifacts),
  hitl: (id: string) => request<{ tickets: Ticket[] }>(`/api/jobs/${id}/hitl`).then((r) => r.tickets),
  ledger: (id: string) => request<{ entries: LedgerEntry[] }>(`/api/jobs/${id}/ledger`).then((r) => r.entries),
  citations: (id: string) => request<{ citations: Citation[] }>(`/api/jobs/${id}/citations`).then((r) => r.citations),
  telemetry: (id: string) => request<{ spans: Span[]; economics: Economics }>(`/api/jobs/${id}/telemetry`),
  economics: (jobId?: string) => request<{ scope: string; economics: Economics }>(`/api/economics${jobId ? `?job_id=${jobId}` : ""}`),
  report: () => request<EconomicsReport>("/api/economics/report"),
  verifiedReport: (id: string, kind: string) => request<Envelope>(`/api/jobs/${id}/reports/${kind}`),
  blob: async (url: string): Promise<ArrayBuffer> => {
    const res = await fetch(url, { headers: authHeaders() });
    if (!res.ok) throw new ApiError(res.status, `HTTP_${res.status}`, `blob request failed (${res.status})`);
    return res.arrayBuffer();
  },
  // Writes are the inbound MCP tools; the body is the unchanged AmberEnvelope even on STALE_NONCE (HTTP 409).
  resolve: (hitlId: string, body: { decision_nonce: string; decision: "approve" | "reject" | "edit"; resolved_by: string; comment?: string; option_id?: string; constraint_patch?: Record<string, unknown> }) =>
    envelopePost(`/api/hitl/${hitlId}/resolve`, body),
  steer: (id: string, body: { instruction: string; confirm?: boolean; requested_by: string }) =>
    envelopePost(`/api/jobs/${id}/steer`, body),
  activity: () => request<ActivitySnapshot>("/api/activity"),
  // Stop a running job. 200 -> KillResult; 404 unknown job; 409 {error:"already_terminal", status}. Failures throw ApiError.
  killJob,
};

export async function killJob(jobId: string, reason: string | null): Promise<KillResult> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/kill`, {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json", Accept: "application/json" }),
    body: JSON.stringify({ reason: reason?.trim() ? reason.trim() : null }),
  }).catch((e: unknown) => {
    throw new ApiError(0, "NETWORK", e instanceof Error ? e.message : "Could not reach the server");
  });
  const body = await res.json().catch(() => null);
  if (res.ok) return body as KillResult;
  if (res.status === 409 && body?.error === "already_terminal")
    throw new ApiError(409, "already_terminal", `This job already ended (${String(body.status ?? "finished").toLowerCase()}).`);
  if (res.status === 404 && body?.error)  // the endpoint answered: this job id is unknown
    throw new ApiError(404, "NOT_FOUND", "This job no longer exists.");
  if (res.status === 404 || res.status === 405)  // no JSON error body: the route itself is not deployed yet
    throw new ApiError(res.status, "KILL_UNAVAILABLE", "Stopping jobs is not available on this server yet.");
  const err = body?.error as { code?: string; message?: string } | string | undefined;
  throw new ApiError(res.status, typeof err === "object" ? (err?.code ?? `HTTP_${res.status}`) : `HTTP_${res.status}`,
    (typeof err === "object" ? err?.message : err) ?? res.statusText ?? "The stop request failed.");
}

// ---- E8 operator workspace. Credentials are write-only: connectMcp sends one and the response never contains it.
// `project` is sent as X-Amber-Project; under tenant auth amberd scopes create/connect to that project (404 if not yours).
const jsonPost = (body: unknown, project?: string): RequestInit => ({
  method: "POST", headers: { "Content-Type": "application/json", ...(project ? { "X-Amber-Project": project } : {}) }, body: JSON.stringify(body),
});
const jsonPut = (body: unknown): RequestInit => ({ method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
export const ws = {
  sources: () => request<WorkspaceSources>("/api/workspace/sources").then((r) => r.sources),
  nextActions: () => request<NextActions>("/api/workspace/next-actions"),
  projects: () => request<WorkspaceProjects>("/api/workspace/projects"),
  capabilities: () => request<CapabilityManifest>("/api/workspace/capabilities"),
  health: () => request<ConnectionHealth>("/api/workspace/connections/health"),
  reconciliation: () => request<Reconciliation>("/api/workspace/reconciliation"),
  quarantine: () => request<Quarantine>("/api/workspace/quarantine"),
  mcpPresets: () => request<{ presets: McpPreset[]; stub: boolean }>("/api/workspace/mcp/presets"),
  mcpConnections: () => request<{ connections: McpConnection[]; stub: boolean }>("/api/workspace/mcp/connections").then((r) => r.connections),
  connectMcp: (body: McpConnectRequest, project?: string) => request<McpConnection>("/api/workspace/mcp/connections", jsonPost(body, project)),
  checkMcp: (id: string) => request<McpConnection>(`/api/workspace/mcp/connections/${encodeURIComponent(id)}/check`, { method: "POST" }),
  connectors: () => request<ConnectorsResponse>("/api/workspace/connectors"),
  disconnectMcp: (id: string) => request<{ deleted: boolean; connection_id: string }>(`/api/workspace/mcp/connections/${encodeURIComponent(id)}`, { method: "DELETE" }),
  oauthStart: (presetId: string, redirectUri: string) =>
    request<{ url: string }>(`/api/workspace/connectors/${encodeURIComponent(presetId)}/oauth/start`, jsonPost({ redirect_uri: redirectUri })),
  autonomy: () => request<Autonomy>("/api/assistant/autonomy"),
  setAutonomy: (unrestricted: boolean, acknowledge = false) =>
    request<Autonomy>("/api/assistant/autonomy", { ...jsonPut({ unrestricted, ...(unrestricted ? { acknowledge } : {}) }) }),
  resolveQuarantine: (id: number, action: "assign" | "dismiss", body: { job_id?: string; reviewer?: string }) =>
    request<Envelope>(`/api/workspace/quarantine/${id}/${action}`, jsonPost(body)),
  createJob: (body: JobCreateRequest, project?: string) => request<JobCreateResponse>("/api/jobs", jsonPost(body, project)),
  planReview: (id: string) => request<PlanReview>(`/api/jobs/${id}/plan-review`),
  packets: (id: string) => request<{ packets: ApprovalPacket[] }>(`/api/jobs/${id}/approval-packets`).then((r) => r.packets),
  timeline: (id: string) => request<{ entries: TimelineEntry[] }>(`/api/jobs/${id}/timeline`).then((r) => r.entries),
  evidence: (id: string, q: string) => request<EvidenceSearch>(`/api/jobs/${id}/evidence/search?q=${encodeURIComponent(q)}`),
  completion: (id: string) => request<Completion>(`/api/jobs/${id}/completion`),
  reliability: (id: string) => request<JobReliability>(`/api/jobs/${id}/reliability`),
  story: (id: string) => request<JobStory>(`/api/jobs/${id}/story`),
  acknowledgeIncident: (id: string, incident: string, comment: string) => request<{ incident: ReliabilityIncident }>(
    `/api/jobs/${id}/incidents/${incident}/ack`, jsonPost({ comment })),
  auditExport: async (id: string, format: "json" | "markdown"): Promise<string> => {
    const res = await fetch(`/api/jobs/${id}/audit-export?format=${format}`, { headers: authHeaders() });
    if (!res.ok) throw new ApiError(res.status, `HTTP_${res.status}`, `audit export failed (${res.status})`);
    return res.text();
  },
};

export type ReliabilityIncident = {
  incident_id: string; kind: string; severity: string; summary: string; next_action: string;
  source_id: string; created_at: string; age_seconds: number; clock_basis: string;
  acknowledged_by?: string; acknowledged_at?: string;
};
export type JobReliability = {
  job_id: string; status: string; incidents: ReliabilityIncident[]; can_acknowledge: boolean;
};

// ---- Usage and spend (docs/production/USAGE_API.md). amberd mounts its HTTP API under /api, so the contract's
// /v1/usage is reached at /api/v1/usage through the same proxy, bearer header and error handling as every other read.
export const USAGE_BASE = "/api/v1/usage";
export type UsageBucket = "hour" | "day";
export type UsageBasis = "billed" | "imputed" | "reported" | "replay" | "unpriced";
export type UsageCostByType = { input: number; cache_read: number; cache_write: number; cache_write_1h: number; output: number };
export type UsageTotals = {
  calls: number; input_tokens: number; cache_read_tokens: number; cache_write_tokens: number; cache_write_1h_tokens: number;
  output_tokens: number; reasoning_tokens: number; total_tokens: number;
  cost_usd: number; billed_usd: number; imputed_usd: number; reported_usd: number;
  cost_by_type: UsageCostByType; cache_savings_usd: number; cache_hit_rate: number;
  replay_calls: number; unpriced_calls: number; error_calls: number;
};
export type UsageProviderRow = UsageTotals & { provider: string };
export type UsageModelRow = UsageTotals & { model: string; provider: string; basis: UsageBasis; priced: boolean };
export type UsageSeriesPoint = { bucket_start: string; provider: string; cost_usd: number; total_tokens: number; calls: number };
export type UsageJobRow = { job_id: string; title: string; project: string; cost_usd: number; total_tokens: number; calls: number };
export type UsageUnpricedRow = { model: string; provider: string; calls: number; total_tokens: number };
export type UsageReport = {
  window: { from: string; to: string; bucket: UsageBucket };
  pricing_version: string;
  totals: UsageTotals;
  by_provider: UsageProviderRow[];
  by_model: UsageModelRow[];
  series: UsageSeriesPoint[];
  by_job: UsageJobRow[];
  unpriced: UsageUnpricedRow[];
};
export type UsageQuery = { from: string; to: string; bucket: UsageBucket; provider?: string; model?: string; project?: string };
/** USD per million tokens. */
export type ModelPrice = { input: number; output: number; cache_read: number; cache_write: number | null; cache_write_1h?: number | null };
export type ModelPriceEntry = ModelPrice & {
  source?: "file" | "override" | "automatic";
  source_note?: string;
  fetched_date?: string;
  fetched_at?: string;
};
export type UsagePrices = { pricing_version: string; models: Record<string, ModelPriceEntry>; mappings: Record<string, string> };
export type UsagePriceUpdate = { models?: Record<string, ModelPrice>; mappings?: Record<string, string>; reset?: string[] };

export const usage = {
  report: (query: UsageQuery) => {
    const q = new URLSearchParams({ from: query.from, to: query.to, bucket: query.bucket });
    for (const key of ["provider", "model", "project"] as const) if (query[key]) q.set(key, query[key]!);
    return request<UsageReport>(`${USAGE_BASE}?${q}`);
  },
  prices: () => request<UsagePrices>(`${USAGE_BASE}/prices`),
  // Admin only; 422 for negative numbers. The response body is not specified by the contract, so callers re-read prices.
  savePrices: (body: UsagePriceUpdate) => request<unknown>(`${USAGE_BASE}/prices`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }),
};

// ---- Model connections (amberd: /api/settings/model-connection). The API key is write-only: GET returns last4 only.
export type ModelConnectionId = "claude_cli" | "anthropic_key" | "codex";
export type ModelConnectionOption = {
  id: ModelConnectionId; label: string; needs: string; models: string[]; default_model: string;
  installed?: boolean; key?: { configured: boolean; last4: string | null };
};
export type ModelConnectionState = {
  active: { provider: ModelConnectionId | null; model: string | null; source: "settings" | "environment" | null;
    updated_by: string | null; updated_at: number | null };
  available: boolean;
  connections: ModelConnectionOption[];
};
export type ModelConnectionTest = {
  ok: boolean; provider: string; model: string; latency_ms: number; error: string | null;
  usage: { input_tokens: number; output_tokens: number; cache_read_tokens: number; cache_write_tokens: number } | null;
  login: { checked: boolean; logged_in: boolean | null; detail: string };
};
export type ModelConnectionUpdate = { provider?: ModelConnectionId | null; model?: string; api_key?: string; remove_key?: true };
const MODEL_CONNECTION = "/api/settings/model-connection";
export const modelConnection = {
  get: () => request<ModelConnectionState>(MODEL_CONNECTION),
  save: (body: ModelConnectionUpdate) => request<ModelConnectionState>(MODEL_CONNECTION, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }),
  test: (provider: ModelConnectionId, model: string) => request<ModelConnectionTest>(`${MODEL_CONNECTION}/test`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ provider, model }),
  }),
};

// GET /api/jobs/{id}/story (amber_harness.story): typed timeline grouped by simulated day.
export type StoryEntry = {
  id: string; kind: string; seq: number | null; title: string; detail: string; badges: string[]; badge_labels: string[];
  evidence: Record<string, unknown>; sim_at: string | null; sim_day: number; clock_basis: "engine" | "derived" | "recorded";
  wall_at: string | null; engine_at: string | null; ref: string | null;
};
export type JobStory = {
  job_id: string; goal_text: string; status: string; kinds: string[]; badges: Record<string, string>;
  counts: Record<string, number>; days: { day: number; date: string; count: number }[]; entries: StoryEntry[];
  cost: { status: string; cost_usd: number | null; reason: string | null; runs: number };
  sources: Record<string, string>; clock_note: string;
};

async function envelopePost(path: string, body: unknown): Promise<Envelope> {
  const res = await fetch(path, {
    method: "POST", headers: authHeaders({ "Content-Type": "application/json", Accept: "application/json" }), body: JSON.stringify(body),
  });
  const json = await res.json().catch(() => null);
  if (json && typeof json === "object" && "status" in json) return json as Envelope;
  const err = (json as { error?: { code?: string; message?: string } } | null)?.error;
  return { status: "ERROR", error: { code: err?.code ?? `HTTP_${res.status}`, message: err?.message ?? res.statusText } };
}

// ---- demo-control service (issue #16): GET /demo/status, POST /demo/{inject-rev-b,crash,resume,reset,script/<step>}
/** One of Amber's predecided inputs (scripts/demo.py AMBER_SCRIPT, sent with --amber-script / --public). */
export interface DemoStep {
  id: string;
  title: string;
  message: string;
  outcome: string;
  tool: string;
  after: string[];
  state: "ready" | "running" | "done" | "blocked";
  last: { at: string; result: unknown } | null;
}
export interface DemoStatus {
  phase?: string;
  amberd?: "up" | "down";
  rev_b_injected?: boolean;
  mode?: "script" | "auto";
  public?: boolean;
  script?: DemoStep[] | null;
  [key: string]: unknown;
}
export type DemoAction = "inject-rev-b" | "crash" | "resume" | "reset" | `script/${string}`;
export const demo = {
  status: async (): Promise<DemoStatus | null> => {
    if (runtimeMode === "identity") return null;
    try {
      const res = await fetch("/demo/status", { headers: authHeaders({ Accept: "application/json" }) });
      if (!res.ok || !(res.headers.get("content-type") ?? "").includes("json")) return null;
      return (await res.json()) as DemoStatus;
    } catch {
      return null;
    }
  },
  act: async (action: DemoAction): Promise<{ ok: boolean; body: unknown }> => {
    if (runtimeMode === "identity") return { ok: false, body: { error: "Demo controls are unavailable in this workspace" } };
    try {
      const res = await fetch(`/demo/${action}`, { method: "POST", headers: authHeaders({ Accept: "application/json" }) });
      return { ok: res.ok, body: await res.json().catch(() => null) };
    } catch (e) {
      return { ok: false, body: { error: String(e) } };
    }
  },
};

// ---- SSE over fetch so the same Authorization header applies (EventSource cannot send headers).
export interface SseMessage { event: string; data: unknown; id?: string }

// A dead amberd does not always end the stream: the dev/preview proxy can hold the browser side open.
// So liveness also needs a health probe (fast) and a silence watchdog (amberd heartbeats every 15 s).
const HEALTH_PROBE_MS = 3000;
const SILENCE_LIMIT_MS = 20000;

export function openStream(jobId: string, onMessage: (m: SseMessage) => void, onState: (live: boolean) => void): () => void {
  return openSse(`/api/jobs/${jobId}/stream`, onMessage, onState);
}

/** The same fetch-based SSE client for any amberd stream (job stream, activity stream). */
export function openSse(path: string, onMessage: (m: SseMessage) => void, onState: (live: boolean) => void): () => void {
  const ctrl = new AbortController();
  let lastId: string | undefined;
  let attempt: AbortController | undefined;
  let lastByte = Date.now();
  const probe = setInterval(async () => {
    if (!attempt || attempt.signal.aborted) return;
    let ok = Date.now() - lastByte < SILENCE_LIMIT_MS;
    if (ok) {
      try {
        ok = (await fetch("/api/health", { headers: authHeaders({ Accept: "application/json" }), signal: AbortSignal.timeout(HEALTH_PROBE_MS) })).ok;
      } catch {
        ok = false;
      }
    }
    if (!ok) attempt?.abort();
  }, HEALTH_PROBE_MS);
  ctrl.signal.addEventListener("abort", () => { clearInterval(probe); attempt?.abort(); });
  (async () => {
    let backoff = 500;
    while (!ctrl.signal.aborted) {
      attempt = new AbortController();
      lastByte = Date.now();
      try {
        const res = await fetch(path, {
          headers: authHeaders({ Accept: "text/event-stream", ...(lastId ? { "Last-Event-ID": lastId } : {}) }),
          signal: attempt.signal,
        });
        if (!res.ok || !res.body) throw new Error(`stream ${res.status}`);
        onState(true);
        backoff = 500;
        const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          lastByte = Date.now();
          buf += value;
          let cut: number;
          while ((cut = buf.indexOf("\n\n")) >= 0) {
            const block = buf.slice(0, cut);
            buf = buf.slice(cut + 2);
            let event = "message", id: string | undefined;
            const data: string[] = [];
            for (const line of block.split("\n")) {
              if (line.startsWith("event: ")) event = line.slice(7);
              else if (line.startsWith("id: ")) id = line.slice(4);
              else if (line.startsWith("data: ")) data.push(line.slice(6));
            }
            if (!data.length) continue;
            if (id) lastId = id;
            onMessage({ event, id, data: JSON.parse(data.join("\n")) });
          }
        }
      } catch {
        if (ctrl.signal.aborted) return;
      }
      onState(false);
      await new Promise((r) => setTimeout(r, backoff));
      backoff = Math.min(backoff * 2, 8000);
    }
  })();
  return () => ctrl.abort();
}
