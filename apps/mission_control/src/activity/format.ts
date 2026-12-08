import { decisionNeeded, workspaceCopy } from "../ui";
import type { ActivityJob, Step, StepStatus } from "./types";

export const STATUS_TEXT: Record<StepStatus, string> = {
  running: "Running",
  done: "Done",
  waiting: "Waiting",
  failed: "Failed",
  cancelled: "Stopped",
  pending: "Upcoming",
};

export function fmtDuration(ms: number): string {
  if (ms < 950) return `${Math.max(Math.round(ms), 0)} ms`;
  const s = ms / 1000;
  if (s < 10) return `${s.toFixed(1)} s`;
  if (s < 60) return `${Math.round(s)} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(Math.round(s % 60)).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

/** Elapsed ms for a step: the recorded duration, else live time since its recorded start (running or waiting). */
export function elapsedOf(step: Pick<Step, "status" | "duration_ms" | "started_at" | "ended_at">, now: number): number | null {
  if (step.duration_ms != null) return step.duration_ms;
  const start = step.started_at ? Date.parse(step.started_at) : NaN;
  if (Number.isNaN(start)) return null;
  if (step.ended_at) return Math.max(Date.parse(step.ended_at) - start, 0);
  if (step.status === "running" || step.status === "waiting") return Math.max(now - start, 0);
  return null;
}

/** Plain-text label for aria/SVG: supplier and sample markers handled like the rest of the app. */
export const label = (text: string) => workspaceCopy(text).replace(/\s*\(SYNTHETIC\)/gi, " (synthetic)");

/** Visible-text variant: the name without markers plus whether a synthetic marker must be drawn after it. */
export function labelParts(text: string): { name: string; synthetic: boolean } {
  const full = workspaceCopy(text);
  const synthetic = /\(SYNTHETIC\)/i.test(full);
  return { name: full.replace(/\s*\(SYNTHETIC\)/gi, ""), synthetic };
}

export function jobStatusText(job: ActivityJob): string {
  if (job.status === "CANCELLED") return job.cancellation?.killed_by === "user" ? "Stopped by you" : "Cancelled";
  if (job.counts.running === 0 && job.open_hitl > 0 && job.status === "RUNNING") return decisionNeeded;
  if (job.counts.running === 0 && job.counts.waiting > 0 && job.status === "RUNNING") return "Waiting for a reply";
  return (
    {
      PLANNING: "Planning",
      RUNNING: "Working",
      WAITING_HUMAN: decisionNeeded,
      WAITING_EXTERNAL: "Waiting for replies",
      SUCCEEDED: "Finished",
      FAILED: "Failed",
      BUDGET_EXCEEDED: "Paused: budget reached",
    }[job.status] ?? job.status.toLowerCase()
  );
}

/** The one-line headline state of a job, for icons and colour: running, waiting, done, failed or stopped. */
export function jobTone(job: ActivityJob): StepStatus {
  if (job.status === "SUCCEEDED") return "done";
  if (job.status === "FAILED") return "failed";
  if (job.status === "CANCELLED") return "cancelled";
  if (job.counts.running > 0) return "running";
  // The job row can say RUNNING while every live step is waiting on a person or a reply; the steps are the truth.
  if (job.counts.waiting > 0 || job.open_hitl > 0 || ["WAITING_HUMAN", "WAITING_EXTERNAL", "BUDGET_EXCEEDED"].includes(job.status)) return "waiting";
  return "running";
}

export function countsLine(job: ActivityJob): string {
  const c = job.counts;
  const parts = [
    c.done && `${c.done} done`,
    c.running && `${c.running} running`,
    c.waiting && `${c.waiting} waiting`,
    c.failed && `${c.failed} failed`,
    c.cancelled && `${c.cancelled} stopped`,
    c.pending && `${c.pending} upcoming`,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "No steps yet";
}

export const reducedMotion = () => typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
