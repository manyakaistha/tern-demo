import { useId, type KeyboardEvent } from "react";
import { Icon } from "../shell/Icon";
import { WorkspaceText } from "../ui";
import { elapsedOf, fmtDuration, label, STATUS_TEXT } from "./format";
import type { Step, StepStatus } from "./types";

const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", second: "2-digit" });
export const clockTime = (iso: string | null) => {
  const t = iso ? new Date(iso) : null;
  return t && !Number.isNaN(t.getTime()) ? clock.format(t) : "—";
};

/** Spinner, check, pause, cross, stop or hollow dot: the shape (not only the colour) says what state a step is in. */
export function StatusIcon({ status }: { status: StepStatus }) {
  return (
    <span className={`act-icon act-${status}`} role="img" aria-label={STATUS_TEXT[status]}>
      <svg viewBox="0 0 20 20" width="20" height="20" fill="none" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        {status === "running" && (
          <>
            <circle className="act-ring" cx="10" cy="10" r="7.2" />
            <path className="act-arc" d="M10 2.8a7.2 7.2 0 0 1 7.2 7.2" />
          </>
        )}
        {status === "done" && (
          <>
            <circle className="act-disc" cx="10" cy="10" r="8" />
            <path d="M6.4 10.3l2.5 2.5 4.8-5.2" />
          </>
        )}
        {status === "waiting" && (
          <>
            <circle className="act-disc" cx="10" cy="10" r="8" />
            <path d="M8.2 7.2v5.6M11.8 7.2v5.6" />
          </>
        )}
        {status === "failed" && (
          <>
            <circle className="act-disc" cx="10" cy="10" r="8" />
            <path d="M7.4 7.4l5.2 5.2M12.6 7.4l-5.2 5.2" />
          </>
        )}
        {status === "cancelled" && (
          <>
            <circle className="act-disc" cx="10" cy="10" r="8" />
            <path d="M7 10h6" />
          </>
        )}
        {status === "pending" && <circle className="act-hollow" cx="10" cy="10" r="5.2" />}
      </svg>
    </span>
  );
}

const META_LABELS: Record<string, string> = {
  server: "Specialist", tool: "Tool", attempt: "Attempt", node_id: "Step id", node_type: "Type", model: "Model",
  tokens: "Tokens", connector: "System", action: "Action", mode: "Mode", external_ref: "Receipt", hitl_id: "Request id",
  severity: "Severity", span_id: "Call id", cost_usd: "Cost",
};
const HIDDEN_META = new Set(["seq", "event_type", "side_effecting"]);

function metaRows(step: Step): [string, string][] {
  return Object.entries(step.meta)
    .filter(([k, v]) => !HIDDEN_META.has(k) && v != null && v !== "" && !(k === "attempt" && Number(v) <= 1))
    .map(([k, v]) => [META_LABELS[k] ?? k, k === "cost_usd" ? `$${Number(v).toFixed(4)}` : String(v)]);
}

function childSummary(step: Step): string | null {
  if (!step.children.length) return null;
  const n = (k: Step["kind"]) => step.children.filter((c) => c.kind === k).length;
  const parts = [
    n("tool_call") && `${n("tool_call")} ${n("tool_call") === 1 ? "tool call" : "tool calls"}`,
    n("effect") && `${n("effect")} outside ${n("effect") === 1 ? "action" : "actions"}`,
    n("approval") && `${n("approval")} ${n("approval") === 1 ? "decision" : "decisions"}`,
  ].filter(Boolean);
  return parts.join(" · ");
}

export interface TreeContext {
  jobId: string;
  now: number;
  open: Set<string>;
  toggle: (key: string) => void;
  isFresh: (stepId: string) => boolean;
}

export const rowKey = (jobId: string, stepId: string) => `${jobId}\u0000${stepId}`;
export const expandable = (s: Step) => s.children.length > 0 || Boolean(s.detail) || Object.keys(s.meta).length > 0;

function onTreeKey(e: KeyboardEvent<HTMLElement>) {
  const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
  if (!keys.includes(e.key) || !(e.target instanceof HTMLElement) || !e.target.matches(".act-row")) return;
  const rows = [...e.currentTarget.querySelectorAll<HTMLElement>(".act-row")];
  const at = rows.indexOf(e.target);
  const next = e.key === "Home" ? 0 : e.key === "End" ? rows.length - 1 : at + (e.key === "ArrowDown" ? 1 : -1);
  if (rows[next]) {
    e.preventDefault();
    rows[next].focus();
  }
}

export function StepTree({ steps, ctx, label: aria }: { steps: Step[]; ctx: TreeContext; label: string }) {
  return (
    <div onKeyDown={onTreeKey}>
      <StepList steps={steps} ctx={ctx} aria={aria} />
    </div>
  );
}

function StepList({ steps, ctx, aria }: { steps: Step[]; ctx: TreeContext; aria?: string }) {
  return (
    <ul className="act-steps" aria-label={aria}>
      {steps.map((s) => (
        <StepRow key={s.id} step={s} ctx={ctx} />
      ))}
    </ul>
  );
}

function StepRow({ step, ctx }: { step: Step; ctx: TreeContext }) {
  const panel = useId();
  const key = rowKey(ctx.jobId, step.id);
  const more = expandable(step);
  const open = more && ctx.open.has(key);
  const ms = elapsedOf(step, ctx.now);
  const live = step.status === "running" || step.status === "waiting";
  const sub = step.detail ?? childSummary(step);
  const meta = metaRows(step);
  return (
    <li className={`act-step act-${step.status} kind-${step.kind}`} data-step-id={step.id} data-fresh={ctx.isFresh(step.id) ? "true" : undefined}>
      <button
        type="button"
        className="act-row"
        aria-expanded={more ? open : undefined}
        aria-controls={more ? panel : undefined}
        onClick={() => more && ctx.toggle(key)}
        data-static={more ? undefined : "true"}
      >
        <StatusIcon status={step.status} />
        <span className="act-main">
          <span className="act-label"><WorkspaceText text={step.label} /></span>
          {sub && <span className="act-sub"><WorkspaceText text={sub} /></span>}
        </span>
        {ms != null && (
          <span className={`act-time num${live ? " is-live" : ""}`} title={live ? "Time so far" : "Time taken"}>
            {fmtDuration(ms)}
          </span>
        )}
        {more ? <span className="act-chev"><Icon name="chevron" /></span> : <span className="act-chev" aria-hidden="true" />}
      </button>
      {open && (
        <div className="act-panel" id={panel}>
          {(meta.length > 0 || step.started_at) && (
            <dl className="act-facts">
              {step.started_at && <div><dt>Started</dt><dd className="num">{clockTime(step.started_at)}</dd></div>}
              {step.ended_at && <div><dt>Ended</dt><dd className="num">{clockTime(step.ended_at)}</dd></div>}
              {meta.map(([k, v]) => (<div key={k}><dt>{k}</dt><dd>{v}</dd></div>))}
            </dl>
          )}
          {step.children.length > 0 && <StepList steps={step.children} ctx={ctx} aria={`${label(step.label)}: what happened inside`} />}
        </div>
      )}
    </li>
  );
}

/** Every step id that has something to reveal (for "Expand all"). */
export function allExpandable(jobId: string, steps: Step[], out: string[] = []): string[] {
  for (const s of steps) {
    if (expandable(s)) out.push(rowKey(jobId, s.id));
    allExpandable(jobId, s.children, out);
  }
  return out;
}
