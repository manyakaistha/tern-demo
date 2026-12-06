import { PRODUCT_NAME } from "../brand";
import { useState } from "react";
import { ws } from "../api";
import { EmptyState, Resource, useAsync } from "../resilience";
import { Panel, StatusPill, stepLabel } from "../ui";
import type { PlanReview } from "../workspaceTypes";

export function PlanReviewView({ jobId }: { jobId: string }) {
  const res = useAsync(() => ws.planReview(jobId), [jobId], 5000);
  return (
    <Resource res={res} rows={4}>
      {(p: PlanReview) => (
        <div className="stack">
          <p>{p.goal_text}</p>
          <div className="row wrap facts">
            <span>Plan</span>
            <span>{PRODUCT_NAME} execution budget ${p.max_usd.toFixed(2)}</span>
            <span>Order by {p.deadlines.order_by_date ?? "not set"}</span>
            <span>
              On site {p.deadlines.required_on_site_date ?? "not set"}
            </span>
            <span>
              Approvers:{" "}
              {p.approvers.length ? p.approvers.join(", ") : "not named"}
            </span>
            <StatusPill status={p.status} />
          </div>
          {p.missing_info.length > 0 ? (
            <div className="banner banner-stale" role="alert">
              <div>
                <b>Missing information ({p.missing_info.length})</b>
                <ul>
                  {p.missing_info.map((m) => (
                    <li key={m.hitl_id}>
                      {m.title}: {m.question}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          ) : (
            <p className="ok">No missing information.</p>
          )}
          <h4>Approval gates ({p.approval_gates.length})</h4>
          {p.approval_gates.length ? (
            <ul>
              {p.approval_gates.map((g) => (
                <li key={g.node_id}>
                  {stepLabel(g.node_id)}{" "}
                  <span className="muted">
                    (
                    {g.kind === "side_effect"
                      ? "outside action"
                      : "human approval"}
                    , {g.status.toLowerCase()})
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">No step needs approval.</p>
          )}
          <h4>Proposed steps ({p.steps.length})</h4>
          {p.steps.length ? (
            <ol className="steps">
              {p.steps.map((s) => (
                <li key={s.node_id}>
                  {stepLabel(s.node_id)} <StatusPill status={s.status} />
                  {s.needs_approval && (
                    <span className="badge amber">approval</span>
                  )}
                </li>
              ))}
            </ol>
          ) : (
            <EmptyState
              title="No plan yet"
              hint={`${PRODUCT_NAME} has not compiled a plan. Answer the missing-information questions in Decisions first.`}
            />
          )}
          <p className={p.ready_to_execute ? "ok" : "warn"}>
            {p.ready_to_execute
              ? `Ready: steps that act outside ${PRODUCT_NAME} still wait for your approval.`
              : "Not ready to run: resolve the items above."}
          </p>
        </div>
      )}
    </Resource>
  );
}

export function Composer({
  onCreated,
  project,
}: {
  onCreated: (jobId: string) => void;
  project: string;
}) {
  const [goal, setGoal] = useState("");
  const [deadline, setDeadline] = useState("");
  const [budget, setBudget] = useState("");
  const [approver, setApprover] = useState("");
  const requestId = useState(() => `composer-${crypto.randomUUID()}`)[0];
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [created, setCreated] = useState<string | null>(null);
  const valid = goal.trim().length >= 10;

  const submit = async () => {
    setBusy(true);
    setErr(null);
    const overrides: Record<string, unknown> = {};
    if (deadline) overrides.order_by_date = deadline;
    if (approver.trim())
      overrides.approval_policy = { approvers: [approver.trim()] };
    try {
      const env = await ws.createJob(
        {
          goal_text: goal.trim(),
          client_request_id: requestId,
          ...(budget ? { max_usd: Number(budget) } : {}),
          ...(Object.keys(overrides).length
            ? { goal_overrides: overrides }
            : {}),
        },
        project || undefined,
      );
      if (env.result) {
        setCreated(env.result.job_id);
        onCreated(env.result.job_id);
      } else setErr(env.error?.message ?? "The job was not created.");
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="stack">
      <Panel title="New job">
        <label className="field">
          <span>What should {PRODUCT_NAME} do? (plain language)</span>
          <textarea
            className="glass-field"
            rows={4}
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            aria-label="Job goal"
            placeholder="Get three quotes for the Level 2 fire-rated doors and recommend an award"
          />
        </label>
        <div className="form-grid">
          <label className="field">
            <span>Order-by date</span>
            <input
              className="glass-field"
              type="date"
              value={deadline}
              onChange={(e) => setDeadline(e.target.value)}
              aria-label="Deadline"
            />
          </label>
          <label className="field">
            <span>Budget cap (USD, model spend)</span>
            <input
              className="glass-field"
              type="number"
              min="0"
              step="0.5"
              value={budget}
              onChange={(e) => setBudget(e.target.value)}
              aria-label="Budget"
            />
          </label>
          <label className="field">
            <span>Designated approver</span>
            <input
              className="glass-field"
              value={approver}
              onChange={(e) => setApprover(e.target.value)}
              aria-label="Approver"
            />
          </label>
        </div>
        <p className="muted small-text">
          Supported jobs may start immediately. External actions still require
          their configured approval gates. Attach files from the job's Evidence
          view after creation.
        </p>
        <div className="row">
          <button
            className="btn primary"
            disabled={busy || !valid}
            onClick={() => void submit()}
          >
            Create job
          </button>
          {!valid && (
            <span className="muted small-text">
              Describe the goal in at least 10 characters.
            </span>
          )}
          {err && (
            <span className="error" role="alert">
              {err}
            </span>
          )}
        </div>
      </Panel>
      {created && (
        <Panel title="Plan review">
          <PlanReviewView jobId={created} />
        </Panel>
      )}
    </div>
  );
}
