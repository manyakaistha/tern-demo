import { PRODUCT_NAME } from "../brand";
import { ws } from "../api";
import type { Job } from "../types";
import type { JobData } from "../useJob";
import { Resource, useAsync } from "../resilience";
import { decisionNeeded, humanize, workspaceTime, stepLabel, WorkspaceText } from "../ui";
import { useDecisionContext } from "./useDecisionContext";
import { Icon } from "../shell/Icon";

export function WorkMilestones({ data }: { data: JobData }) {
  const stages = [
    { label: "Plan approved", test: (id: string) => id === "hitl_plan" },
    {
      label: "Quotes requested",
      test: (id: string) => id.startsWith("rfq_send:"),
    },
    { label: "Quotes reviewed", test: (id: string) => id === "recommend" },
    { label: "Your decision", test: (id: string) => id === "hitl_award" },
    { label: "Draft prepared", test: (id: string) => id === "po_draft" },
  ];
  return (
    <ol className="work-milestones" aria-label="Purchase request progress">
      {stages.map((stage) => {
        const nodes =
          data.dag?.nodes.filter((n) => stage.test(n.node_id)) ?? [];
        const done =
          nodes.length > 0 &&
          nodes.every((n) => ["SUCCEEDED", "SATISFIED"].includes(n.status));
        const active = nodes.some((n) =>
          ["WAITING", "RUNNING", "READY", "STALE", "FAILED"].includes(n.status),
        );
        return (
          <li
            key={stage.label}
            className={
              done ? "milestone-done" : active ? "milestone-current" : ""
            }
          >
            <span>
              {done ? (
                <Icon name="check" />
              ) : (
                <span className="milestone-point" />
              )}
            </span>
            <div>
              {stage.label}
              <small>
                {done
                  ? "Complete"
                  : nodes.some((n) => n.status === "STALE")
                    ? "Rechecking"
                    : nodes.some((n) => n.status === "FAILED")
                      ? "Stopped"
                      : active
                        ? "Current step"
                        : "Not reached"}
              </small>
            </div>
          </li>
        );
      })}
    </ol>
  );
}

export function WorkActivity({
  data,
  jobId,
  onAll,
}: {
  data: JobData;
  jobId: string;
  onAll: () => void;
}) {
  const { names } = useDecisionContext(jobId, data.dag);
  const decisions = data.tickets.map((t) => ({
    key: t.hitl_id,
    at: t.resolved_at ?? t.created_at,
    title: t.superseded
      ? "A newer request replaced this decision"
      : !t.actionable
        ? `${PRODUCT_NAME} flagged an issue for review`
        : t.status === "OPEN"
          ? decisionNeeded
          : t.status === "APPROVED" && t.options.some((option) => (option.option_id ?? option.id) === "ack")
            ? "Issue acknowledged"
            : `Request ${humanize(t.status).toLowerCase()}`,
    detail: t.trigger_type === "EVIDENCE_CONFLICT"
      ? "Sources disagree on a fact this job needs."
      : t.trigger_type === "VENDOR_ARITHMETIC_DISCREPANCY"
        ? "Supplier quote figures differ from the stated total."
        : t.title,
    technical: t.trigger_type === "EVIDENCE_CONFLICT" || t.trigger_type === "VENDOR_ARITHMETIC_DISCREPANCY"
      ? t.title
      : undefined,
  }));
  const effects = data.ledger.map((e) => ({
    key: e.idem_key,
    at: e.committed_at ?? e.prepared_at,
    title:
      e.action === "create_po_draft"
        ? e.status === "COMMITTED"
          ? "Purchase order draft prepared"
          : "Purchase order draft pending"
        : `${stepLabel(e.node_id, names)} · ${humanize(e.status).toLowerCase()}`,
    detail:
      e.status === "UNKNOWN_OUTCOME"
        ? "Outcome is uncertain. Reconcile before trying again."
        : e.external_ref ? "Provider receipt recorded." : "Provider receipt pending.",
    technical: e.external_ref,
  }));
  const revisions = data.events
    .filter((e) => e.event_type === "ARTIFACT_SUPERSEDED")
    .map((e) => ({
      key: `revision-${e.seq}`,
      at: e.created_at,
      title: "Updated evidence received",
      detail: `${PRODUCT_NAME} rechecks the affected recommendation and approval.`,
      technical: undefined,
    }));
  const rows = [...decisions, ...effects, ...revisions]
    .sort((a, b) => b.at.localeCompare(a.at))
    .slice(0, 8);
  return (
    <section className="work-activity">
      <div className="section-heading">
        <h2>What {PRODUCT_NAME} did</h2>
        <button className="btn ghost small" onClick={onAll}>
          Details
          <Icon name="arrow" />
        </button>
      </div>
      <ol>
        {rows.map((row) => (
          <li key={row.key}>
            <span className="story-marker">
              <Icon name="check" />
            </span>
            <div>
              <strong><WorkspaceText text={row.title} /></strong>
              <p><WorkspaceText text={row.detail} suppliers={names} /></p>
              {row.technical && <details className="work-record"><summary>Details</summary><p>{row.technical}</p></details>}
            </div>
            <time dateTime={row.at}>{workspaceTime(row.at)}</time>
          </li>
        ))}
      </ol>
      {!rows.length && (
        <p className="muted">
          Milestones will appear as {PRODUCT_NAME} records work on this job.
        </p>
      )}
    </section>
  );
}

/** Uses per-order domain evidence, never the generic COMMIT count (which includes sent emails). */
export function WorkResult({
  job,
  onHistory,
}: {
  job: Job;
  onHistory?: () => void;
}) {
  const result = useAsync(
    () => ws.completion(job.job_id),
    [job.job_id, job.updated_at],
    5000,
  );
  return (
    <section className="work-result" aria-label="Recorded business outcome">
      <Resource res={result} rows={2}>
        {(value) => {
          const orders = value.purchase_orders ?? [];
          return (
            <>
              <div className="section-heading">
                <h2>
                  {orders.length
                    ? "Purchase order record"
                    : "What has been completed"}
                </h2>
                {onHistory && (
                  <button className="btn ghost small" onClick={onHistory}>
                    Full record
                    <Icon name="arrow" />
                  </button>
                )}
              </div>
              {orders.length ? (
                <ul className="order-receipts">
                  {orders.map((order) => (
                    <li key={order.po_number}>
                      <span className="receipt-icon">
                        <Icon name="file" />
                      </span>
                      <div>
                        <strong>{order.po_number}</strong>
                        <p>{humanize(order.state)}</p>
                        {order.reached === "DRAFTED" && (
                          <small>
                            Unissued · Supplier not notified · Issuance handed
                            off.
                          </small>
                        )}
                      </div>
                      <span className="assessment eligible">
                        {humanize(order.reached)}
                      </span>
                    </li>
                  ))}
                </ul>
              ) : (
                <p>
                  {job.job_type === "procure_package"
                    ? "No purchase order has been recorded for this job yet."
                    : job.status === "SUCCEEDED"
                      ? "Recorded actions and full audit details are listed below."
                      : "Work in progress."}
                </p>
              )}
              {value.handed_off.length > 0 && (
                <details className="handoff-note">
                  <summary>Handoff record ({value.handed_off.length})</summary>
                  <ul>
                    {value.handed_off.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </details>
              )}
            </>
          );
        }}
      </Resource>
    </section>
  );
}
