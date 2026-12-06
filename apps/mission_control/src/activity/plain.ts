// Plain-language formatting for the Activity page: relative times, the one-sentence status, the one-line history entry.
// Nothing here shows milliseconds, ids or tool names; those live only behind "Show technical details".
import { jobStatusText, jobTone } from "./format";
import type { ActivityJob, PhaseStatus, StepStatus } from "./types";

const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
const day = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

const parse = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isNaN(t) ? null : t;
};

/** "just now", "2 min ago", else a clock time ("5:15 PM"), "Yesterday 5:15 PM", or "Dec 5, 5:15 PM". */
export function whenText(iso: string | null | undefined, now: number): string {
  const t = parse(iso);
  if (t === null) return "";
  const diff = now - t;
  if (diff < 45_000) return "just now";
  if (diff < 3_600_000) return `${Math.max(Math.round(diff / 60_000), 1)} min ago`;
  const d = new Date(t);
  const today = new Date(now);
  const startOf = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((startOf(today) - startOf(d)) / 86_400_000);
  if (days === 0) return clock.format(d);
  if (days === 1) return `Yesterday ${clock.format(d)}`;
  return `${day.format(d)}, ${clock.format(d)}`;
}

export const clockOnly = (iso: string | null | undefined) => {
  const t = parse(iso);
  return t === null ? "" : clock.format(new Date(t));
};
export const dayOnly = (iso: string | null | undefined) => {
  const t = parse(iso);
  return t === null ? "" : day.format(new Date(t));
};

/** "took 4 min": only for work that took a minute or more; anything shorter is not worth a manager's attention. */
export function tookText(ms: number | null): string | null {
  if (ms == null || ms < 60_000) return null;
  const m = Math.round(ms / 60_000);
  if (m < 60) return `took ${m} min`;
  const h = Math.floor(m / 60);
  return h < 48 ? `took ${h} h${m % 60 ? ` ${m % 60} min` : ""}` : `took ${Math.floor(h / 24)} days`;
}

/** The sentence at the top of a job: what is happening, or how it ended. */
export function headlineText(job: ActivityJob): string {
  const h = job.story?.headline;
  if (!h) return jobStatusText(job);
  if (h.kind === "stopped") {
    const at = clockOnly(h.at);
    const reason = h.reason?.trim().replace(/[.!?]+$/, "");
    return `${h.text}${at ? ` at ${at}` : ""}${reason ? `: ${reason}.` : "."}`;
  }
  return h.text.replace(/(\(SYNTHETIC\))\.$/, "$1"); // the "Sample" tag ends the sentence; a full stop after it just floats
}

/** Colour/shape tone of the headline: running, waiting (on you or on others), done, failed or stopped. */
export function headlineTone(job: ActivityJob): StepStatus {
  const k = job.story?.headline.kind;
  if (!k) return jobTone(job);
  return ({ running: "running", needs_you: "waiting", waiting: "waiting", done: "done", stopped: "cancelled", failed: "failed", paused: "waiting" } as const)[k];
}

export const phaseIconStatus = (status: PhaseStatus, needsYou: boolean): StepStatus =>
  status === "current" ? (needsYou ? "waiting" : "running") : status === "upcoming" ? "pending" : status === "stopped" ? "cancelled" : status;

/** One compact line for a finished or stopped job: how it ended, what came of it, and the day. */
export function pastLine(job: ActivityJob): string {
  const h = job.story?.headline;
  const date = dayOnly(job.ended_at ?? job.updated_at);
  const how =
    h?.kind === "done" ? `Done, ${job.story?.summary ?? "finished"}`
    : h?.kind === "stopped" ? (job.cancellation?.killed_by === "user" ? "Stopped by you" : "Cancelled")
    : h?.kind === "failed" ? "Needs attention"
    : jobStatusText(job);
  return [how, date].filter(Boolean).join(" · ");
}
