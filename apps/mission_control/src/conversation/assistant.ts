import { PRODUCT_NAME } from "../brand";
import { authHeaders } from "../api";

export type Context = {
  job_id: string | null;
  view: string;
  request_id?: string | null;
};
export type ChatAction = {
  id: string;
  kind: "open_review" | "start_job" | "answer_request" | "approve" | "reject" | "run_routine" | "review_request" | "open_job" | "connector_call";
  connector?: string;
  tool?: string;
  arguments?: Record<string, unknown>;
  label: string;
  title?: string;
  consequence?: string;
  money?: boolean;
  state?: "available" | "staged" | "done" | "stale" | "expired";
  job_id?: string;
  request_id?: string;
  receipt?: Receipt;
};
export type InputMode = "text" | "voice";
export type Receipt = Record<string, unknown>;
export type Review = { facts?: (string | { label: string; value: unknown })[]; details?: string[]; consequence?: string; citation_ids?: string[] };
type Section = { title?: string; heading?: string; body?: string; bullets?: string[] };
export type Suggestion = { label: string; prompt: string };
export type Outcome = { kind: string; text: string; receipt_ids: string[] };
export type Reply = {
  thread_id?: string;
  message_id?: string;
  summary?: string;
  text?: string;
  sections?: Section[];
  spoken_summary?: string;
  actions?: ChatAction[];
  suggestions?: Suggestion[];
  follow_ups?: string[];
  as_of?: string;
  page_context?: Context;
  executed?: Receipt[];
  review?: Review;
  routine_id?: string;
  outcome?: Outcome;
  unrestricted?: boolean;
  connectors_used?: { connector: string; tool: string; read_only: boolean; ok: boolean }[];
};
type BriefRequest = {
  hitl_id: string;
  job_id: string;
  title: string;
  display_title?: string;
  proposed_diff?: { recommended_vendor?: string };
};
export type Brief = {
  jobs: { job_id: string; goal_text: string }[];
  requests: BriefRequest[];
  actions: ChatAction[];
  total_requests: number;
  total_jobs: number;
  status?: { chat: { available: boolean }; voice: { available: boolean }; unrestricted?: boolean };
};

export function supplierNamesFor(requests: BriefRequest[], jobId?: string | null) {
  const names: Record<string, string> = {};
  const ambiguous = new Set<string>();
  for (const request of requests) {
    if (jobId && request.job_id !== jobId) continue;
    const code = request.proposed_diff?.recommended_vendor;
    // The brief exposes this display title alongside the recommendation code.
    const name = /^Review (.+) quote$/.exec(request.display_title ?? "")?.[1];
    if (!code || !name || ambiguous.has(code)) continue;
    if (names[code] && names[code] !== name) {
      delete names[code];
      ambiguous.add(code);
    } else names[code] = name;
  }
  return names;
}
export type Thread = { id: string; title: string; preview?: string };
export type Routine = { id: string; title: string; prompt: string };
export type StoredMessage = Reply & {
  id?: string;
  role: "user" | "assistant";
  content?: string | Reply;
  reply?: Reply;
  message?: string;
  input_mode?: InputMode;
};

export class AssistantError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string) {
    super(message);
  }
}

/** The 503 text: shown with a link to Settings → Model connections. */
export const UNAVAILABLE = `${PRODUCT_NAME} can’t answer right now.`;

export async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api/assistant/${path}`, {
    ...init,
    headers: authHeaders({ ...(init?.headers as Record<string, string>) }),
  });
  const body = await response.json().catch(() => null);
  if (!response.ok || body === null) {
    const message = response.status === 503
      ? UNAVAILABLE
      : body?.error?.message || `${PRODUCT_NAME} couldn’t connect. Try again.`;
    throw new AssistantError(message, response.status, body?.error?.code);
  }
  return body;
}

export function post<T>(path: string, data: unknown, signal?: AbortSignal) {
  return call<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
    signal,
  });
}

export async function transcribe(blob: Blob) {
  const body = new FormData();
  body.append("file", blob, "recording");
  return (await call<{ text: string }>("transcribe", { method: "POST", body })).text;
}

export const isReview = (action: ChatAction) => action.kind === "open_review" || action.kind === "review_request";
export const summaryOf = (answer: Reply) =>
  answer.outcome?.kind && answer.outcome.kind !== "none"
    ? answer.outcome.text
    : answer.summary ?? answer.text ?? "";
