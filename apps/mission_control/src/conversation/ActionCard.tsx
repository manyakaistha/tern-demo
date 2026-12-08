import { useRef, useState } from "react";
import { ConnectorLogo } from "../settings/ConnectorLogo";
import { Icon } from "../shell/Icon";
import { decisionNeeded, draftApprovalConsequence, workspaceCopy, WorkspaceText, workspaceTime } from "../ui";
import { AssistantError, isReview, post, type ChatAction, type Outcome, type Receipt, type Review } from "./assistant";

type ActionProgress = {
  state?: ChatAction["state"];
  review?: Review;
  receipt?: Receipt;
  outcome?: Outcome;
};

function connectorNote(receipt: Receipt) {
  if (receipt.kind === "connector_call") {
    const app = String(receipt.connector ?? "the app"), tool = String(receipt.tool ?? "tool");
    if (receipt.outcome_unknown) return `Sent to ${app} (${tool}), but the result is unknown. Check ${app} before retrying.`;
    return receipt.ok === false || receipt.is_error ? `${app} reported an error for ${tool}.` : `Done in ${app} (${tool}).`;
  }
  return receipt.status === "APPROVED" ? "Approval recorded." : "Completed.";
}

export function ReceiptView({ receipt, summary, suppliers }: {
  receipt: Receipt;
  summary?: string;
  suppliers?: Record<string, string>;
}) {
  const entries = Object.entries(receipt).filter(([key, value]) =>
    value != null && key !== "job_status" && key !== "purchase_order_draft" && key !== "recorded_at");
  const draft = receipt.purchase_order_draft as { recorded_at?: string } | undefined;
  const timestamp = draft?.recorded_at ?? receipt.recorded_at;
  return (
    <section className="chat-receipt" aria-label="Action receipt">
      {summary && <p className="receipt-summary"><WorkspaceText text={summary} suppliers={suppliers} /></p>}
      {typeof timestamp === "string" && <p className="receipt-time">Recorded <time dateTime={timestamp}>{workspaceTime(timestamp)}</time></p>}
      <details className="chat-disclosure">
        <summary>Technical details</summary>
        <dl>{entries.map(([key, value]) => (
          <div key={key}>
            <dt>{key.replaceAll("_", " ")}</dt>
            <dd>{typeof value === "object" ? JSON.stringify(value, null, 2) : String(value)}</dd>
          </div>
        ))}</dl>
      </details>
    </section>
  );
}

export function ActionCard({ action, threadId, disabled, progress, review, suppliers, onProgress, onOpen, onReopen }: {
  action: ChatAction;
  threadId?: string;
  disabled: boolean;
  progress?: ActionProgress;
  review?: Review;
  suppliers?: Record<string, string>;
  onProgress(value: ActionProgress): void;
  onOpen(action: ChatAction): void;
  onReopen(action: ChatAction): void;
}) {
  const [waiting, setWaiting] = useState(false);
  const active = useRef(false);
  const [error, setError] = useState("");
  const receipt = progress?.receipt ?? action.receipt;
  const state = receipt ? "done" : progress?.state ?? action.state ?? "available";
  const navigation = isReview(action) || action.kind === "open_job" || action.kind === "reject";
  const reviewed = progress?.review ?? review;
  const stage = Boolean(action.money && (state !== "staged" || !reviewed));
  const facts = reviewed?.facts?.filter((fact) =>
    fact && fact !== action.label && fact !== "The approval releases a purchase order draft.",
  ) ?? [];
  const serverConsequence = reviewed?.consequence || action.consequence;
  const navigationInstruction = /^(?:open|view) (?:the )?(?:current |full )?(?:review or job details|review|job details|job|request)[.!]?$/i;
  const legacyDraft = action.money && reviewed?.facts?.includes("The approval releases a purchase order draft.") &&
    (!serverConsequence || serverConsequence === "Approve this request and release the steps listed in the review.");
  const consequence = legacyDraft ? draftApprovalConsequence
    : serverConsequence && !navigationInstruction.test(serverConsequence.trim()) ? serverConsequence : undefined;
  async function act() {
    if (active.current || disabled) return;
    if (navigation && (!threadId || action.kind === "reject")) {
      onOpen(action);
      return;
    }
    active.current = true;
    setWaiting(true);
    setError("");
    try {
      const path = `actions/${encodeURIComponent(action.id)}`;
      if (stage) {
        const result = await post<{ action: ChatAction; review: Review }>(`${path}/stage`, { thread_id: threadId });
        onProgress({ state: result.action.state, review: result.review });
      } else {
        const result = await post<{ receipt?: Receipt; outcome?: Outcome }>(`${path}/execute`, { thread_id: threadId, confirm: true, input_mode: "text" });
        if (navigation) onOpen(action);
        else onProgress({ ...progress, state: "done", review: reviewed, receipt: result.receipt, outcome: result.outcome });
      }
    } catch (e) {
      if (e instanceof AssistantError && e.status === 409 && (e.code === "STALE" || e.code === "STALE_NONCE")) onProgress({ state: "stale" });
      else setError((e as Error).message);
    } finally {
      active.current = false;
      setWaiting(false);
    }
  }

  const cardTitle = action.title ?? (action.money && action.kind !== "connector_call" ? "Approve purchase order draft" : action.label);
  const openJob = action.job_id
    ? `?view=detail&${new URLSearchParams({ job: action.job_id })}`
    : undefined;
  return (
    <section className={`assistant-card${action.money ? " money-card" : ""}`} aria-label={workspaceCopy(cardTitle, suppliers).replace(/\(SYNTHETIC\)/gi, "Synthetic")}>
      <div className="assistant-card-heading">
        {action.kind === "connector_call" && action.connector
          ? <ConnectorLogo id={action.connector} label={action.label} />
          : <span className="assistant-card-icon"><Icon name={action.kind === "connector_call" ? "plug" : action.money ? "lock" : isReview(action) ? "inbox" : "jobs"} /></span>}
        <strong><WorkspaceText text={cardTitle} suppliers={suppliers} /></strong>
        {action.money && state === "staged" && <span className="review-badge">Type or tap to confirm</span>}
      </div>
      {action.money && (state === "staged" || state === "available") && <p className="attention-text">{decisionNeeded}</p>}
      {!!facts.length && (
        <ul>{facts.map((fact, index) => {
          if (typeof fact !== "string") return <li key={index}>
            <strong><WorkspaceText text={fact.label} suppliers={suppliers} /></strong>{" · "}
            <WorkspaceText text={String(fact.value)} suppliers={suppliers} />
          </li>;
          const [description, flags] = fact.split(" Flags: ", 2);
          return <li key={index}><WorkspaceText text={description} suppliers={suppliers} />
            {flags && <details className="review-flags"><summary>Details</summary>{flags}</details>}
          </li>;
        })}</ul>
      )}
      {Array.isArray(reviewed?.details) && reviewed.details.length > 0 && (
        <details className="chat-disclosure">
          <summary>Details</summary>
          <ul>{reviewed.details.map((detail, index) => <li key={index}>{detail}</li>)}</ul>
        </details>
      )}
      {consequence && <p><WorkspaceText text={consequence} suppliers={suppliers} /></p>}
      {state === "done" ? (
        receipt ? <p className="action-done-note">{connectorNote(receipt)}{receipt.auto_approved === true && <> Approved automatically (Unrestricted mode).</>}</p> : <p className="action-done-note">
          Completed — receipt unavailable{openJob && <>, <a className="action-job-link" href={openJob}>open job</a></>}
        </p>
      ) : state === "stale" || state === "expired" ? (
        <div className="assistant-card-footer">
          <span role="status">{state === "expired" ? "This review expired." : "Superseded by a newer review."}</span>
          {action.job_id && <button type="button" className="btn small" onClick={() => onReopen(action)}>{state === "expired" ? "Review again" : "Open current review"}</button>}
        </div>
      ) : (
        <div className="assistant-card-footer">
          <button type="button" className={`btn small ${navigation ? "assistant-action" : "primary"}`} disabled={waiting || disabled || (!threadId && !navigation) || (navigation && !action.job_id)} onClick={() => void act()}>
            {waiting ? (stage ? "Preparing review…" : "Working…") : action.money ? (stage ? "Review" : "Confirm") : action.kind === "reject" ? "Open full review" : navigation ? <><WorkspaceText text={action.label} suppliers={suppliers} /><Icon name="arrow" /></> : action.kind === "start_job" ? "Start" : "Do it"}
          </button>
          {action.money && action.job_id && (
            <button type="button" className="btn ghost small" onClick={() => onOpen(action)}>Open full review <Icon name="arrow" /></button>
          )}
        </div>
      )}
      {error && <p role="alert" className="chat-error">{error}</p>}
    </section>
  );
}
