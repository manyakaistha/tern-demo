// Shapes served by GET /api/activity and /api/activity/stream (apps/amberd/src/amberd/activity.py).
export type StepKind = "node" | "tool_call" | "effect" | "approval" | "plan" | "system";
export type StepStatus = "running" | "done" | "waiting" | "failed" | "cancelled" | "pending";

export interface Step {
  id: string;
  kind: StepKind;
  label: string;
  status: StepStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  detail: string | null;
  meta: Record<string, unknown>;
  children: Step[];
}

export interface CurrentStep {
  step_id: string;
  kind: StepKind;
  label: string;
  status: StepStatus;
  started_at: string | null;
  detail: string | null;
  path: string[];
  running: number;
  waiting: number;
}

export interface Cancellation {
  killed_by: string | null;
  reason: string | null;
  at: string;
  interrupted: { node_id: string; label: string }[];
}

// The plain-English view of a job (apps/amberd/src/amberd/activity_story.py): one headline, phases, outcomes.
export type PhaseStatus = "done" | "current" | "upcoming" | "stopped" | "failed";
export interface Outcome {
  text: string;
  detail: string | null;
  at: string | null;
  status: "done" | "failed" | "stopped";
  took_ms: number | null;
}
export interface Phase {
  id: string;
  label: string;
  status: PhaseStatus;
  needs_you: boolean;
  focus: boolean;
  done: number;
  total: number;
  outcomes: Outcome[];
}
export interface Headline {
  kind: "running" | "needs_you" | "waiting" | "done" | "stopped" | "failed" | "paused";
  text: string;
  at: string | null;
  reason?: string | null;
}
export interface Story {
  headline: Headline;
  needs_you: { text: string; hitl_id: string | null; node: string } | null;
  phases: Phase[];
  summary: string;
}

export interface ActivityJob {
  story?: Story;
  job_id: string;
  title: string;
  job_type: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
  updated_at: string;
  last_event_seq: number;
  spent_usd: number;
  open_hitl: number;
  current: CurrentStep | null;
  killable: boolean;
  counts: Record<"done" | "running" | "waiting" | "failed" | "cancelled" | "pending" | "calls", number>;
  cancellation: Cancellation | null;
  steps: Step[];
}

export interface ActivitySnapshot { now: string; jobs: ActivityJob[] }

export interface KillResult {
  job_id: string;
  status: "CANCELLED";
  killed_by: "user";
  reason: string | null;
  cancelled_at: string;
  interrupted: { node_id: string; label: string }[];
  warnings: { code: string; message: string }[];
}
