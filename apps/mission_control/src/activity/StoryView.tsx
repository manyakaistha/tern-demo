import { useId } from "react";
import { Icon } from "../shell/Icon";
import { WorkspaceText } from "../ui";
import { StatusIcon } from "./StepTree";
import { phaseIconStatus, tookText, whenText } from "./plain";
import type { ActivityJob, Phase } from "./types";

const PHASE_STATE: Record<Phase["status"], string> = {
  done: "done", current: "in progress", upcoming: "not started", stopped: "stopped here", failed: "needs attention",
};

/** The job's journey as a row of phases: done, where it is now, what is still ahead. Vertical on a phone. */
export function PhaseStepper({ phases }: { phases: Phase[] }) {
  if (phases.length < 2) return null;
  const at = Math.max(phases.findIndex((p) => p.focus), 0);
  const finished = phases.every((p) => p.status === "done");
  return (
    <ol className="act-stepper" aria-label={finished ? `Progress: all ${phases.length} stages done` : `Progress: stage ${at + 1} of ${phases.length}`}>
      {phases.map((p) => {
        const state = p.needs_you ? "waiting on you" : PHASE_STATE[p.status];
        return (
          <li key={p.id} className={`act-stage is-${p.status}${p.needs_you ? " needs-you" : ""}`} aria-current={p.focus && !finished ? "step" : undefined}>
            <span className="act-stage-mark" aria-hidden="true"><StatusIcon status={phaseIconStatus(p.status, p.needs_you)} /></span>
            <span className="act-stage-text">
              <span className="act-stage-label">{p.label}</span>
              <span className="act-stage-state">{p.needs_you ? "Needs you" : p.status === "current" ? "In progress" : p.status === "done" ? "Done" : p.status === "upcoming" ? "Up next" : p.status === "stopped" ? "Stopped here" : "Needs attention"}</span>
              <span className="act-sr"> ({state})</span>
            </span>
          </li>
        );
      })}
    </ol>
  );
}

/** "What's been done": outcomes grouped by phase. Only the phase we are in is open; the rest are one tap away. */
export function PhaseOutcomes({
  job, now, overrides, toggle,
}: {
  job: ActivityJob; now: number; overrides: Record<string, boolean>; toggle: (key: string, next: boolean) => void;
}) {
  const phases = (job.story?.phases ?? []).filter((p) => p.status !== "upcoming" || p.outcomes.length > 0);
  const prefix = useId();
  if (phases.length === 0) return <p className="act-muted">Nothing has finished yet. It will appear here as it happens.</p>;
  return (
    <ul className="act-phases">
      {phases.map((p) => {
        const key = `${job.job_id}:${p.id}`;
        const open = overrides[key] ?? p.focus;
        const panel = `${prefix}-${p.id}`;
        const count = p.outcomes.filter((o) => o.status === "done").length;
        return (
          <li key={p.id} className={`act-phase is-${p.status}`}>
            <button type="button" className="act-phase-head" aria-expanded={open} aria-controls={panel} onClick={() => toggle(key, !open)}>
              <span className="act-chev"><Icon name="chevron" /></span>
              <span className="act-phase-name">{p.label}</span>
              <span className="act-phase-note">
                {[
                  p.needs_you ? "Waiting on you" : p.status === "current" ? "In progress" : p.status === "stopped" ? "Stopped here" : p.status === "failed" ? "Needs attention" : "",
                  count ? `${count} ${count === 1 ? "thing" : "things"} done` : "",
                ].filter(Boolean).join(" · ")}
              </span>
            </button>
            {open && (
              <ul className="act-outcomes" id={panel}>
                {p.outcomes.length === 0 && <li className="act-outcome is-empty">{p.needs_you ? "Waiting for your decision." : "Nothing in this stage has finished yet."}</li>}
                {p.outcomes.map((o, i) => {
                  const took = tookText(o.took_ms);
                  return (
                    <li key={i} className={`act-outcome is-${o.status}`}>
                      <StatusIcon status={o.status === "done" ? "done" : o.status === "failed" ? "failed" : "cancelled"} />
                      <span className="act-outcome-text">
                        <span><WorkspaceText text={o.text} /></span>
                        {o.detail && <small><WorkspaceText text={o.detail} /></small>}
                      </span>
                      <span className="act-outcome-when">{[whenText(o.at, now), took].filter(Boolean).join(" · ")}</span>
                    </li>
                  );
                })}
              </ul>
            )}
          </li>
        );
      })}
    </ul>
  );
}
