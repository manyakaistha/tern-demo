import { useEffect, useRef, useState } from "react";
import { ws } from "../api";
import { Resource, useAsync } from "../resilience";
import type { Job } from "../types";
import type { NextAction } from "../workspaceTypes";
import { PRODUCT_NAME } from "../brand";
import { call, supplierNamesFor, type Brief } from "../conversation/assistant";
import { decisionNeeded, WorkspaceText, workspaceTime } from "../ui";
import { Icon } from "./Icon";

export function ActivityDock({
  jobs,
  refreshRevision = 0,
  onOpenJob,
  onOpenRequest,
  onOpenInbox,
  onOpenActivity,
}: {
  jobs: Job[];
  refreshRevision?: number;
  onOpenJob: (id: string) => void;
  onOpenRequest: (request: NextAction) => void;
  onOpenInbox: () => void;
  onOpenActivity: () => void;
}) {
  const revision = jobs
    .map((job) => `${job.job_id}:${job.last_event_seq}`)
    .join("|");
  const requests = useAsync(() => ws.nextActions(), [revision, refreshRevision], 10000);
  const [open, setOpen] = useState(false);
  const [pinned, setPinned] = useState(false);
  const [mobile, setMobile] = useState(() => matchMedia("(max-width: 600px)").matches);
  const [brief, setBrief] = useState<Brief | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDialogElement>(null);
  const closeTimer = useRef<number | undefined>(undefined);
  const restoringFocus = useRef(false);
  const pending = requests.data?.total;
  const finished = jobs
    .filter((job) => job.status === "SUCCEEDED")
    .sort((a, b) => b.updated_at.localeCompare(a.updated_at))
    .slice(0, 4);

  const clearClose = () => window.clearTimeout(closeTimer.current);
  const dismiss = (restoreFocus = false) => {
    clearClose();
    if (restoreFocus) restoringFocus.current = true;
    if (mobile) panel.current?.close();
    setOpen(false);
    setPinned(false);
    if (restoreFocus) {
      trigger.current?.focus();
      requestAnimationFrame(() => {
        restoringFocus.current = false;
      });
    }
  };
  useEffect(() => {
    const query = matchMedia("(max-width: 600px)");
    const update = () => setMobile(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    const element = panel.current;
    if (!open || !element || !mobile) return;
    element.showModal();
    return () => element.close();
  }, [open, mobile]);
  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    void call<Brief>("brief?view=actions", { signal: abort.signal }).then(setBrief).catch(() => {});
    return () => abort.abort();
  }, [open, revision, refreshRevision]);
  useEffect(() => {
    const outside = (event: PointerEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) {
        setOpen(false);
        setPinned(false);
      }
    };
    document.addEventListener("pointerdown", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      window.clearTimeout(closeTimer.current);
    };
  }, []);

  return (
    <div
      ref={root}
      className={`activity-dock${open ? " is-open" : ""}`}
      onPointerEnter={(event) => {
        clearClose();
        if (
          !window.matchMedia("(max-width: 600px)").matches &&
          event.pointerType !== "touch" &&
          window.matchMedia("(hover: hover)").matches
        )
          setOpen(true);
      }}
      onPointerLeave={() => {
        if (!pinned && !root.current?.contains(document.activeElement))
          closeTimer.current = window.setTimeout(() => setOpen(false), 180);
      }}
      onFocus={() => {
        clearClose();
        const isMobile = window.matchMedia("(max-width: 600px)").matches;
        if (isMobile !== mobile) setMobile(isMobile);
        if (!isMobile && !restoringFocus.current) setOpen(true);
      }}
      onBlur={(event) => {
        if (!root.current?.contains(event.relatedTarget as Node) && !pinned)
          setOpen(false);
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open) {
          event.preventDefault();
          event.stopPropagation();
          dismiss(true);
        }
      }}
    >
      <button
        ref={trigger}
        className="btn activity-trigger"
        aria-label={`Recent activity${pending ? `, ${pending} pending requests` : ""}`}
        aria-expanded={open}
        aria-controls="recent-activity"
        onClick={() => {
          clearClose();
          if (pinned) dismiss();
          else {
            setPinned(true);
            setOpen(true);
          }
        }}
      >
        <span className="activity-orb">
          <Icon name="clock" />
        </span>
        <span>Activity</span>
        {Boolean(pending) && <span className="activity-count">{pending}</span>}
        <span className="activity-caret">
          <Icon name="chevron" />
        </span>
      </button>
      <dialog
        key={mobile ? "sheet" : "popover"}
        ref={panel}
        open={mobile ? undefined : open}
        id="recent-activity"
        className="activity-popover"
        aria-label="Recent activity"
        onCancel={(event) => { event.preventDefault(); dismiss(true); }}
        onClick={(event) => {
          if (mobile && event.target === event.currentTarget) {
            const bounds = event.currentTarget.getBoundingClientRect();
            if (event.clientX < bounds.left || event.clientX > bounds.right ||
              event.clientY < bounds.top || event.clientY > bounds.bottom) dismiss(true);
          }
        }}
      >
        <header>
          <div>
            <h2>Activity</h2>
          </div>
          <button
            className="btn ghost icon-only"
            aria-label="Close recent activity"
            onClick={() => dismiss(true)}
          >
            <Icon name="close" />
          </button>
        </header>
        <div className="activity-body">
          <div className="activity-group-heading">
            <h3>Needs attention</h3>
            {pending !== undefined && <span>{pending}</span>}
          </div>
          <Resource res={requests} rows={2}>
            {(value) =>
              value.items.length ? (
                <ul className="activity-items">
                  {value.items.slice(0, 5).map((item) => (
                    <li key={item.ref}>
                      <button className="btn ghost"
                        onClick={() => {
                          dismiss();
                          onOpenRequest(item);
                        }}
                      >
                        <span className="activity-event-icon attention">
                          <Icon
                            name={
                              item.kind === "failed_step" ? "clock" : "inbox"
                            }
                          />
                        </span>
                        <span>
                          <strong><WorkspaceText text={item.title} suppliers={supplierNamesFor(brief?.requests ?? [], item.job_id)} /></strong>
                          {item.kind === "decision" && <small className="attention-text">{decisionNeeded}</small>}
                          <small>
                            {jobs.find((job) => job.job_id === item.job_id)
                              ?.goal_text ?? "Job request"}
                          </small>
                          <time dateTime={item.created_at}>
                            {workspaceTime(item.created_at)}
                          </time>
                        </span>
                        <Icon name="chevron" />
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="activity-empty">
                  <Icon name="check" />
                  No pending requests
                </p>
              )
            }
          </Resource>
          <div className="activity-group-heading">
            <h3>Finished workflows</h3>
          </div>
          <ul className="activity-items">
            {finished.map((job) => (
              <li key={job.job_id}>
                <button
                  className="btn ghost"
                  onClick={() => {
                    dismiss();
                    onOpenJob(job.job_id);
                  }}
                >
                  <span className="activity-event-icon finished">
                    <Icon name="check" />
                  </span>
                  <span>
                    <strong>{job.goal_text}</strong>
                    <small>Workflow finished</small>
                    <time dateTime={job.updated_at}>
                      {workspaceTime(job.updated_at)}
                    </time>
                  </span>
                  <Icon name="chevron" />
                </button>
              </li>
            ))}
          </ul>
          {!finished.length && (
            <p className="activity-empty">No finished workflows yet</p>
          )}
        </div>
        <footer>
          <button
            className="btn ghost small"
            onClick={() => {
              dismiss();
              onOpenActivity();
            }}
          >
            See everything {PRODUCT_NAME} is doing
            <Icon name="arrow" />
          </button>
          <button
            className="btn ghost small"
            onClick={() => {
              dismiss();
              onOpenInbox();
            }}
          >
            Review inbox
          </button>
        </footer>
      </dialog>
    </div>
  );
}
