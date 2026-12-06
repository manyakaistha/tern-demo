import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { PRODUCT_NAME } from "../brand";
import { Icon } from "../shell/Icon";
import { Segmented, WorkspaceText } from "../ui";
import { label, reducedMotion } from "./format";
import { headlineText, headlineTone, pastLine, whenText } from "./plain";
import { StatusIcon, StepTree, rowKey, type TreeContext } from "./StepTree";
import { PhaseOutcomes, PhaseStepper } from "./StoryView";
import { StopDialog } from "./StopDialog";
import { Timeline } from "./Timeline";
import type { ActivityJob, KillResult, Step } from "./types";
import { useActivity, useServerClock } from "./useActivity";

type View = "steps" | "timeline";
interface Notice { job: ActivityJob; result: KillResult }

const TECH_KEY = "tern.activity.technical";
const readTechnical = () => {
  try {
    return window.localStorage.getItem(TECH_KEY) === "1";
  } catch {
    return false;
  }
};

function walk(steps: Step[], visit: (s: Step) => void) {
  for (const s of steps) {
    visit(s);
    walk(s.children, visit);
  }
}

/** Outside actions (emails to vendors and the like) the engine recorded as carried out, from the job's own step tree. */
function sentCount(job: ActivityJob): number {
  let n = 0;
  walk(job.steps, (s) => {
    if (s.kind === "effect" && s.status === "done" && s.meta.mode === "COMMIT") n += 1;
  });
  return n;
}

export function ActivityPage({
  onOpenJob, onOpenDecision,
}: {
  onOpenJob: (jobId: string) => void;
  onOpenDecision: (jobId: string, hitlId: string | null) => void;
}) {
  const { jobs, loaded, error, live, reload, serverOffset } = useActivity();
  const active = useMemo(() => jobs.filter((j) => j.killable), [jobs]);
  const history = useMemo(() => jobs.filter((j) => !j.killable), [jobs]);
  const now = useServerClock(serverOffset, jobs.length > 0);

  const [technical, setTechnical] = useState(readTechnical); // the engineering view: off unless someone turns it on, and remembered
  const [view, setView] = useState<View>("steps");
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [phaseOpen, setPhaseOpen] = useState<Record<string, boolean>>({}); // a person's choice wins over "open the phase we are in"
  const [openPast, setOpenPast] = useState<Set<string>>(new Set());
  const [showHistory, setShowHistory] = useState(false);
  const [stopTarget, setStopTarget] = useState<ActivityJob | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const seen = useRef<Set<string>>(new Set()); // step ids we have already decided whether to auto-open
  const initial = useRef<Set<string> | null>(null); // rows present on first paint do not animate in
  const root = useRef<HTMLDivElement>(null);
  const lastCurrent = useRef<string>("");

  const flipTechnical = () => setTechnical((on) => {
    try {
      window.localStorage.setItem(TECH_KEY, on ? "0" : "1");
    } catch {
      /* private mode: the choice just is not remembered */
    }
    return !on;
  });

  // Fresh rows animate in; the first snapshot does not (it is the page arriving, not new work).
  useEffect(() => {
    if (!loaded || initial.current) return;
    const ids = new Set<string>();
    jobs.forEach((j) => walk(j.steps, (s) => ids.add(`${j.job_id}:${s.id}`)));
    initial.current = ids;
  }, [loaded, jobs]);

  // Steps that are running, waiting or failed open themselves the first time they appear (a person can then close them).
  useEffect(() => {
    const add: string[] = [];
    for (const j of jobs) {
      walk(j.steps, (s) => {
        const k = rowKey(j.job_id, s.id);
        if (seen.current.has(k)) return;
        seen.current.add(k);
        if (j.killable && s.children.length && (s.status === "running" || s.status === "waiting" || s.status === "failed")) add.push(k);
      });
    }
    if (add.length) setOpen((o) => new Set([...o, ...add]));
  }, [jobs]);

  // Quietly keep the live step in view in the technical tree (not on every tick, never smoothly for reduced motion).
  useEffect(() => {
    if (!technical || view !== "steps") return;
    const target = active.map((j) => j.current?.step_id && `${j.job_id}:${j.current.step_id}`).find(Boolean) || "";
    if (!target || target === lastCurrent.current) return;
    lastCurrent.current = target;
    const [jobId, stepId] = [target.slice(0, target.indexOf(":")), target.slice(target.indexOf(":") + 1)];
    requestAnimationFrame(() => {
      const row = root.current?.querySelector<HTMLElement>(`[data-job="${CSS.escape(jobId)}"] [data-step-id="${CSS.escape(stepId)}"]`);
      row?.scrollIntoView({ block: "nearest", behavior: reducedMotion() ? "auto" : "smooth" });
    });
  }, [active, technical, view, open]);

  const toggleRow = useCallback((key: string) => setOpen((o) => {
    const next = new Set(o);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    return next;
  }), []);
  const togglePhase = useCallback((key: string, next: boolean) => setPhaseOpen((p) => ({ ...p, [key]: next })), []);
  const togglePast = (id: string) => setOpenPast((s) => {
    const next = new Set(s);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });
  const stopped = (job: ActivityJob, result: KillResult) => {
    setStopTarget(null);
    setNotice({ job, result });
    setShowHistory(true); // show the result: the job moves to "Finished and stopped" with its stop sentence
    setOpenPast((s) => new Set([...s, job.job_id]));
    reload();
  };

  const ctxFor = (job: ActivityJob): TreeContext => ({
    jobId: job.job_id,
    now,
    open,
    toggle: toggleRow,
    isFresh: (id) => initial.current !== null && !initial.current.has(`${job.job_id}:${id}`),
  });
  const card = (j: ActivityJob) => (
    <JobBody job={j} now={now} technical={technical} view={view} onView={setView} ctx={ctxFor(j)} phaseOpen={phaseOpen} onPhase={togglePhase} />
  );

  return (
    <div ref={root} className="act-page">
      <div className="page-heading">
        <div>
          <div className="overline">Live activity</div>
          <h1 tabIndex={-1}>What {PRODUCT_NAME} is doing</h1>
          <p>Where each job stands, what is done, and whether it needs you.</p>
        </div>
        <div className="act-heading-tools">
          <button type="button" role="switch" aria-checked={technical} className="act-switch" onClick={flipTechnical}>
            <span className="act-switch-track" aria-hidden="true"><i /></span>
            Show technical details
          </button>
          <span className={`act-live${live ? " is-live" : ""}`} role="status">
            <i aria-hidden="true" />
            {live ? "Live" : loaded ? "Reconnecting…" : "Connecting…"}
          </span>
        </div>
      </div>

      {error && (
        <div className="banner banner-err" role="alert">
          Couldn’t load activity: {error} <button type="button" className="btn small" onClick={reload}>Retry</button>
        </div>
      )}

      {notice && (
        <div className="banner act-notice" role="status">
          <div>
            <strong>Stopped “{notice.job.title}”.</strong> Nothing further will run.
            {sentCount(notice.job) > 0 && <> The {sentCount(notice.job)} {sentCount(notice.job) === 1 ? "message" : "messages"} already sent stay sent.</>}
            {technical && notice.result.interrupted.length > 0 && <p className="act-warning">Interrupted: {notice.result.interrupted.map((i) => label(i.label)).join(", ")}</p>}
            {technical && notice.result.warnings.map((w) => <p key={w.code} className="act-warning">{w.message}</p>)}
          </div>
          <button type="button" className="btn ghost small" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      <section aria-labelledby="act-now" className="act-now">
        <h2 id="act-now" className="act-section-title">Right now</h2>
        {!loaded ? (
          <div className="act-hero-empty" role="status">Loading…</div>
        ) : active.length === 0 ? (
          <div className="act-hero-empty">
            <span className="act-idle" aria-hidden="true"><Icon name="check" /></span>
            <div>
              <strong>Nothing is running right now</strong>
              <p>{PRODUCT_NAME} is idle. New work shows up here the moment it starts.</p>
            </div>
          </div>
        ) : (
          <ul className="act-jobs">
            {active.map((j) => (
              <li key={j.job_id} className={`act-card act-${headlineTone(j)}`} data-job={j.job_id}>
                <JobHead job={j} now={now} onOpenJob={() => onOpenJob(j.job_id)} />
                <Headline job={j} onStop={() => setStopTarget(j)} onDecide={() => onOpenDecision(j.job_id, j.story?.needs_you?.hitl_id ?? null)} />
                {card(j)}
              </li>
            ))}
          </ul>
        )}
      </section>

      {loaded && jobs.length === 0 && (
        <div className="empty-state">
          <h3>No activity yet</h3>
          <p>When you give {PRODUCT_NAME} a job, its progress will appear here.</p>
        </div>
      )}

      {history.length > 0 && (
        <section className="act-history" aria-labelledby="act-past">
          <h2 id="act-past" className="act-section-title">
            <button type="button" className="act-history-toggle" aria-expanded={showHistory} aria-controls="act-history-list" onClick={() => setShowHistory((v) => !v)}>
              <span className="act-chev"><Icon name="chevron" /></span>
              Finished and stopped
              <span className="act-count">{history.length}</span>
            </button>
          </h2>
          {showHistory && (
            <ul className="act-past-list" id="act-history-list">
              {history.map((j) => {
                const isOpen = openPast.has(j.job_id);
                const tone = headlineTone(j);
                return (
                  <li key={j.job_id} className={`act-past act-${tone}`} data-job={j.job_id}>
                    <button type="button" className="act-past-row" aria-expanded={isOpen} aria-controls={`past-${j.job_id}`} onClick={() => togglePast(j.job_id)}>
                      <span className="act-chev"><Icon name="chevron" /></span>
                      <StatusIcon status={tone} />
                      <span className="act-past-text">
                        <span className="act-label"><WorkspaceText text={j.title} /></span>
                        <span className="act-sub">{pastLine(j)}</span>
                      </span>
                    </button>
                    {isOpen && (
                      <div className="act-past-body" id={`past-${j.job_id}`}>
                        <Headline job={j} onStop={() => undefined} onDecide={() => undefined} />
                        {card(j)}
                        <button type="button" className="btn ghost small act-open" onClick={() => onOpenJob(j.job_id)}>Open job<Icon name="arrow" /></button>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      )}

      <StopDialog job={stopTarget} onClose={() => setStopTarget(null)} onStopped={stopped} onSettled={reload} />
    </div>
  );
}

function JobHead({ job, now, onOpenJob }: { job: ActivityJob; now: number; onOpenJob: () => void }) {
  return (
    <div className="act-card-head">
      <button type="button" className="act-link" onClick={onOpenJob}><WorkspaceText text={job.title} /></button>
      <span className="act-muted">Started {whenText(job.started_at, now)}</span>
    </div>
  );
}

/** The one sentence: what is happening, or how it ended. The only Stop button and the one primary action live here. */
function Headline({ job, onStop, onDecide }: { job: ActivityJob; onStop: () => void; onDecide: () => void }) {
  const tone = headlineTone(job);
  const story = job.story;
  const kind = story?.headline.kind;
  const also = kind === "running" ? story?.needs_you : null; // something else is already waiting on you while work continues
  return (
    <div className="act-headline">
      <div className="act-pulse" aria-hidden="true"><i /><StatusIcon status={tone} /></div>
      <div className="act-headline-main">
        <p className="act-sentence" aria-live="polite"><WorkspaceText text={headlineText(job)} /></p>
        {also && <p className="act-also">Also waiting on you: <WorkspaceText text={also.text} />.</p>}
      </div>
      <div className="act-headline-actions">
        {story?.needs_you && (kind === "needs_you" || also) && (
          <button type="button" className="btn primary" onClick={onDecide}>Review and decide<Icon name="arrow" /></button>
        )}
        {job.killable && (
          <button type="button" className="btn small danger" onClick={onStop} aria-label={`Stop ${job.title}`}>
            <Icon name="stop" />Stop
          </button>
        )}
      </div>
    </div>
  );
}

/** Progress bar, outcomes by phase, and (only when asked for) the engineer's view of the same job. */
function JobBody({
  job, now, technical, view, onView, ctx, phaseOpen, onPhase,
}: {
  job: ActivityJob; now: number; technical: boolean; view: View; onView: (v: View) => void; ctx: TreeContext;
  phaseOpen: Record<string, boolean>; onPhase: (key: string, next: boolean) => void;
}) {
  const doneHead = useId();
  const techHead = useId();
  const phases = job.story?.phases ?? [];
  return (
    <>
      <PhaseStepper phases={phases} />
      <section className="act-done" aria-labelledby={doneHead}>
        <h3 id={doneHead} className="act-subhead">What’s been done</h3>
        <PhaseOutcomes job={job} now={now} overrides={phaseOpen} toggle={onPhase} />
      </section>
      {technical && (
        <section className="act-tech" aria-labelledby={techHead}>
          <div className="act-tech-head">
            <h3 id={techHead} className="act-subhead">Technical details</h3>
            <Segmented label="Technical view" value={view} onChange={(v) => onView(v as View)} options={[{ id: "steps", label: "Steps" }, { id: "timeline", label: "Timeline" }]} />
          </div>
          {view === "steps"
            ? job.steps.length ? <StepTree steps={job.steps} ctx={ctx} label={`Steps for ${job.title}`} /> : <p className="act-muted">No steps recorded yet.</p>
            : <Timeline job={job} now={now} />}
        </section>
      )}
    </>
  );
}
