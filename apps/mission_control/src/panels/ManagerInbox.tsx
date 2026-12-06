import { useEffect, useState } from "react";
import { ws } from "../api";
import type { Job } from "../types";
import type { NextAction } from "../workspaceTypes";
import { Resource, useAsync } from "../resilience";
import { useJob } from "../useJob";
import { Icon } from "../shell/Icon";
import { decisionNeeded, workspaceCopy, WorkspaceText, workspaceTime } from "../ui";
import { HitlPanel } from "./Hitl";

const queueRequestTitle = (item: NextAction) =>
  item.node_id === "hitl_award" ? "Approve draft" : item.title;

const requestKind = (item: NextAction) =>
  item.kind === "failed_step"
    ? "Work interrupted"
    : item.kind === "missing_info"
      ? "Information needed"
      : item.kind === "conflict"
        ? "Conflicting evidence"
        : decisionNeeded;

export function ManagerInbox({
  jobs,
  selectedRef,
  onSelect,
  onOpenJob,
  onJobsChanged,
  onCompareQuotes,
}: {
  jobs: Job[];
  selectedRef: string | null;
  onSelect: (item: NextAction) => void;
  onOpenJob: (id: string, workflow?: boolean) => void;
  onJobsChanged: () => void;
  onCompareQuotes?: (jobId: string) => void;
}) {
  const requests = useAsync(() => ws.nextActions(), [], 5000);
  const [held, setHeld] = useState<NextAction | null>(null);
  const [query, setQuery] = useState("");
  const items = [...(requests.data?.items ?? [])].sort((a, b) => {
    const rank = (s: string) =>
      ({ CRITICAL: 0, HIGH: 1, MEDIUM: 2, LOW: 3 })[s] ?? 4;
    return (
      rank(a.severity) - rank(b.severity) ||
      a.created_at.localeCompare(b.created_at)
    );
  });
  useEffect(() => {
    const requested = items.find((i) => i.ref === selectedRef);
    if (requested && requested.ref !== held?.ref) setHeld(requested);
    else if (!held && items[0]) {
      setHeld(items[0]);
      onSelect(items[0]);
    }
    // Keep a resolved request open for its receipt instead of unexpectedly replacing the user's page.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedRef, requests.data]);
  const selected = held ?? items[0] ?? null;
  const settledEmpty = !requests.loading && !requests.error && !!requests.data && items.length === 0 && !held;
  const data = useJob(selected?.job_id ?? null, onJobsChanged);
  const job = jobs.find((j) => j.job_id === selected?.job_id);
  const selectedTicket = data.tickets.find((t) => t.hitl_id === selected?.ref);
  const requestState = selectedTicket?.superseded
    ? "Replaced by updated evidence"
    : selectedTicket && selectedTicket.status !== "OPEN"
      ? `Decision ${selectedTicket.status.toLowerCase()}`
      : selected?.kind === "missing_info" ? "Information needed" : decisionNeeded;
  const offline = Boolean(data.error || !data.live || requests.stale);
  const staleAward = Boolean(
    data.dag?.nodes.some(
      (n) =>
        n.node_type === "procurement.award_approval" && n.status === "STALE",
    ),
  );
  const filtered = items.filter((item) => {
    const label = workspaceCopy(queueRequestTitle(item));
    const goal = jobs.find((job) => job.job_id === item.job_id)?.goal_text ?? "";
    return `${label} ${item.title} ${goal}`.toLowerCase().includes(query.toLowerCase());
  });
  const changed = () => {
    data.refresh();
    requests.reload();
    onJobsChanged();
  };
  const choose = (item: NextAction) => {
    setHeld(item);
    onSelect(item);
    requestAnimationFrame(() => {
      const heading = document.getElementById("inbox-request-heading");
      heading?.focus({ preventScroll: true });
      if (window.matchMedia("(max-width: 850px)").matches)
        heading?.scrollIntoView({ block: "start" });
    });
  };
  return (
    <div className={`manager-inbox${settledEmpty ? " is-empty" : ""}`}>
      {!settledEmpty && (
      <aside className="request-queue" aria-label="Requests queue">
        <div className="queue-heading">
          <h2>For review</h2>
          <span className="queue-count">{items.length}</span>
        </div>
        {(items.length > 1 || query.length > 0) && (
          <label className="queue-search">
            <Icon name="search" />
            <input
              aria-label="Find a request"
              placeholder="Find a request…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </label>
        )}
        <Resource res={requests} rows={3}>
          {() => (
            <>
              <ul>
                {filtered.map((item) => (
                  <li key={`${item.job_id}:${item.ref}`}>
                    <button
                      type="button"
                      className={`queue-item${selected?.ref === item.ref ? " on" : ""}`}
                      aria-current={
                        selected?.ref === item.ref ? "true" : undefined
                      }
                      onClick={() => choose(item)}
                    >
                      <span className="queue-item-meta">
                        <span className="queue-status">
                          {requestKind(item)}
                        </span>
                        <time
                          dateTime={item.created_at}
                          title={workspaceTime(item.created_at)}
                        >
                          {workspaceTime(item.created_at)}
                        </time>
                      </span>
                      <strong>
                        {jobs.find((j) => j.job_id === item.job_id)
                          ?.goal_text ?? "Job context unavailable"}
                      </strong>
                      <span className="queue-request-title"><WorkspaceText text={queueRequestTitle(item)} /></span>
                    </button>
                  </li>
                ))}
              </ul>
              {!filtered.length && (
                <div className="queue-empty">
                  <strong>No matching requests</strong>
                  <p>Try another job or request name.</p>
                </div>
              )}
              {filtered.length > 0 && !query && (
                <p className="queue-caught-up">
                  <Icon name="check" />
                  You’re caught up after {items.length === 1 ? "this" : "these"}.
                </p>
              )}
            </>
          )}
        </Resource>
      </aside>
      )}
      <div className="inbox-detail" key={selected?.ref ?? "empty"}>
        {selected && job ? (
          <>
            <header className="inbox-context">
              <div>
                <span className="overline">
                  {job.job_type === "procure_package"
                    ? "Purchase request"
                    : "Job request"}
                </span>
                <h2 tabIndex={-1} id="inbox-request-heading">
                  {job.goal_text}
                </h2>
                <p>
                  Requested {workspaceTime(selected.created_at)} · {requestState}
                </p>
              </div>
              <button
                className="btn ghost small"
                onClick={() => onOpenJob(job.job_id)}
              >
                Job details
                <Icon name="arrow" />
              </button>
            </header>
            {data.error && (
              <div role="alert" className="banner banner-err">
                Current request data could not be refreshed.{" "}
                <button className="btn" onClick={data.refresh}>
                  Retry
                </button>
              </div>
            )}
            {selectedTicket?.superseded && (
              <p className="banner banner-stale" role="status">
                Superseded by updated evidence.
                {items[0] && (
                  <button
                    className="btn small"
                    onClick={() => choose(items[0])}
                  >
                    Open current request
                    <Icon name="arrow" />
                  </button>
                )}
              </p>
            )}
            {data.warnings.length > 0 && (
              <p className="banner banner-stale">
                Some supporting information is unavailable.
              </p>
            )}
            {selected.kind === "failed_step" ? (
              <section className="interrupted-work">
                <h3><WorkspaceText text={selected.title} /></h3>
                <details><summary>Details</summary><p>{selected.detail}</p></details>
                <button
                  className="btn primary"
                  onClick={() => onOpenJob(job.job_id, true)}
                >
                  See what stopped
                  <Icon name="arrow" />
                </button>
              </section>
            ) : (
              <HitlPanel
                key={job.job_id}
                jobId={job.job_id}
                job={job}
                data={data}
                selectedRequest={selected.ref}
                tickets={data.tickets}
                citations={data.citations}
                offline={offline}
                staleAward={staleAward}
                onChanged={changed}
                onCompareQuotes={onCompareQuotes}
                embedded
              />
            )}
            {!items.some((i) => i.ref === selected.ref) && items.length > 0 && (
              <button
                className="btn primary next-request"
                onClick={() => choose(items[0])}
              >
                Review next request
                <Icon name="arrow" />
              </button>
            )}
          </>
        ) : (
          <div className="inbox-welcome">
            <span className="receipt-icon">
              <Icon name={settledEmpty ? "check" : "inbox"} />
            </span>
            <h2>
              {requests.error
                ? "Inbox unavailable"
                : requests.loading
                  ? "Loading requests…"
                  : selected
                    ? "Loading job…"
                    : "You’re all caught up"}
            </h2>
            {settledEmpty && (
              <p>
                Nothing is waiting for your review. New requests that need your
                decision will appear here.
              </p>
            )}
            <button
              className="btn"
              onClick={() => onOpenJob(jobs[0]?.job_id ?? "")}
            >
              View jobs
              <Icon name="arrow" />
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
