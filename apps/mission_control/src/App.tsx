import { PRODUCT_NAME } from "./brand";
import { TernMark } from "./brand/TernMark";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import { CitationsPanel } from "./panels/Citations";
import { DagPanel } from "./panels/Dag";
import { DemoControls } from "./panels/Demo";
import { EconomicsPanel } from "./panels/Economics";
import { HitlPanel } from "./panels/Hitl";
import { Overview } from "./panels/Overview";
import { LedgerPanel } from "./panels/Ledger";
import { Composer, PlanReviewView } from "./panels/Composer";
import {
  CompletionPanel,
  EvidenceSearchPanel,
  TimelinePanel,
} from "./panels/JobExtras";
import { Settings, SETTINGS_SECTIONS, type SettingsSection } from "./settings/Settings";
import type { Citation, Job } from "./types";
import type { NextAction } from "./workspaceTypes";
import { DemoDataChip, humanize, Panel, Segmented, StatusPill, workspaceTime } from "./ui";
import { useJob } from "./useJob";
import { UploadEvidence } from "./panels/UploadEvidence";
import { JobFiles } from "./panels/JobFiles";
import { ManagerInbox } from "./panels/ManagerInbox";
import { WorkActivity, WorkMilestones, WorkResult } from "./panels/WorkStory";
import { UnrestrictedBadge } from "./settings/UnrestrictedMode";
import { AgentStatus } from "./shell/AgentStatus";
import { Icon } from "./shell/Icon";
import { ActivityDock } from "./shell/ActivityDock";
import { PrimaryNav } from "./shell/PrimaryNav";
import { ActivityPage } from "./activity/ActivityPage";
import { ReliabilityPanel } from "./panels/Reliability";
import { Conversation } from "./conversation/Conversation";
import { isReview } from "./conversation/assistant";
import { StoryPanel } from "./panels/Story";

type Tab =
  | "summary"
  | "dag"
  | "citations"
  | "hitl"
  | "economics"
  | "ledger"
  | "plan"
  | "timeline"
  | "search"
  | "audit"
  | "story";
type Area =
  | "chat"
  | "jobs"
  | "detail"
  | "actions"
  | "activity"
  | "settings"
  | "new";
const AREAS: Area[] = ["chat", "jobs", "detail", "actions", "activity", "settings", "new"];
// Old deep links: ?view=connections and ?view=setup now open the matching Settings section.
const LEGACY_SETTINGS: Record<string, SettingsSection> = { connections: "connections", setup: "setup", connectors: "connectors", autonomy: "autonomy", usage: "usage", models: "models" };
const TABS: Tab[] = [
  "summary",
  "dag",
  "citations",
  "hitl",
  "economics",
  "ledger",
  "plan",
  "timeline",
  "search",
  "audit",
  "story",
];
function readRoute() {
  const q = new URLSearchParams(window.location.search);
  const view = q.get("view") ?? "",
    tab = q.get("tab") as Tab;
  const legacy = LEGACY_SETTINGS[view];
  const area = (legacy ? "settings" : view) as Area;
  const requested = (legacy ?? q.get("section")) as SettingsSection;
  return {
    section: SETTINGS_SECTIONS.includes(requested) ? requested : ("connectors" as SettingsSection),
    area: AREAS.includes(area) ? area : ("chat" as Area),
    tab: TABS.includes(tab) ? tab : ("summary" as Tab),
    job: q.get("job"),
    request: q.get("request"),
    report: q.get("report"),
  };
}
const jobTitle = (j: Job) =>
  j.goal_text || humanize(j.job_type ?? "Untitled job");
const kind = (j: Job) =>
  j.job_type === "procure_package"
    ? "Procurement"
    : j.job_type === "chase_late_submittals"
      ? "Submittals"
      : "General";

export function App() {
  const [route, setRoute] = useState(readRoute);
  const [chatOpen, setChatOpen] = useState(false);
  const [explainNonce, setExplainNonce] = useState(0);
  const explainIt = useCallback(() => {
    setChatOpen(true);
    setExplainNonce((n) => n + 1);
  }, []);
  const [historySlot, setHistorySlot] = useState<HTMLDivElement | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [citation, setCitation] = useState<Citation | null>(null);
  const [project, setProject] = useState("");
  const [filter, setFilter] = useState("all");
  const [command, setCommand] = useState("");
  const palette = useRef<HTMLDialogElement>(null);
  const more = useRef<HTMLDetailsElement>(null);
  const paletteTrigger = useRef<HTMLElement | null>(null);
  const paletteNavigated = useRef(false);
  const chatScroll = useRef(0);
  // The Inbox stays mounted while hidden and auto-selects its first request; keep that as a
  // pending selection instead of letting it navigate the user away from where they are.
  const inboxPick = useRef<NextAction | null>(null);
  // Primary views stay mounted (Jobs and Inbox from the start, Settings once opened), so switching never refetches or flashes.
  const visited = useRef(new Set<Area>(["jobs", "actions"]));
  visited.current.add(route.area);
  const go = useCallback(
    (
      target: Area | "connections" | "setup" | "connectors" | "autonomy" | "usage" | "models",
      job = route.job,
      tab: Tab = "summary",
      request: string | null = null,
      section?: SettingsSection,
      report: string | null = null,
    ) => {
      if (target === "actions" && !request && inboxPick.current) {
        job = inboxPick.current.job_id;
        request = inboxPick.current.ref;
      }
      if (target === "actions") inboxPick.current = null;
      const legacy = LEGACY_SETTINGS[target];
      const area = (legacy ? "settings" : target) as Area;
      const nextSection = section ?? legacy ?? route.section;
      const next = { area, job, tab, request, section: nextSection, report };
      const q = new URLSearchParams({ view: area });
      if (area === "settings") q.set("section", nextSection);
      if (job && (area === "detail" || area === "actions")) {
        q.set("job", job);
        q.set("tab", tab);
        if (request) q.set("request", request);
        if (report) q.set("report", report);
      }
      const leavingChat = route.area === "chat" && area !== "chat";
      if (leavingChat)
        chatScroll.current = document.querySelector<HTMLElement>(".chat-scroll")?.scrollTop ?? 0;
      window.history.pushState(null, "", `${window.location.pathname}?${q}`);
      setRoute(next);
      setChatOpen(false);
      setCitation(null);
      if (more.current) more.current.open = false;
      if (palette.current?.open) {
        paletteNavigated.current = true;
        palette.current.close();
      }
      requestAnimationFrame(() => {
        if (area === "chat") {
          // Returning to Ask: the thread is kept in state; put the transcript back where it was.
          requestAnimationFrame(() => {
            const scroller = document.querySelector<HTMLElement>(".chat-scroll");
            if (scroller && route.area !== "chat" && chatScroll.current) scroller.scrollTop = chatScroll.current;
          });
          return;
        }
        document.getElementById("workspace-main")?.scrollTo(0, 0);
        if (tab === "hitl" && area === "detail")
          document.getElementById("review-heading")?.focus();
        else document.querySelector<HTMLElement>(`[data-view="${area}"] h1`)?.focus();
      });
    },
    [route.job, route.area, route.section],
  );
  useEffect(() => {
    const pop = () => {
      setRoute(readRoute());
      setChatOpen(false);
      setCitation(null);
    };
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, []);
  const loadJobs = useCallback(() => {
    api
      .jobs()
      .then((j) => {
        setJobs(j);
        setLoaded(true);
        setListError(null);
      })
      .catch((e: Error) => {
        setListError(e.message);
        setLoaded(true);
      });
  }, []);
  useEffect(() => {
    loadJobs();
    const t = window.setInterval(loadJobs, 6000);
    return () => window.clearInterval(t);
  }, [loadJobs]);
  const jobId = route.job ?? jobs[0]?.job_id ?? null;
  const data = useJob(route.area === "detail" ? jobId : null, loadJobs);
  const job = jobs.find((j) => j.job_id === jobId);
  const pending = jobs.reduce((sum, j) => sum + j.open_hitl, 0);
  const open = data.tickets.filter(
    (t) =>
      t.actionable &&
      t.status === "OPEN" &&
      !(
        t.node_id === "hitl_award" &&
        data.dag?.nodes.some(
          (n) =>
            n.node_type === "procurement.award_approval" &&
            n.status === "STALE",
        )
      ),
  ).length;
  const offline = Boolean(listError || data.error || !data.live);
  const staleAward = Boolean(
    data.dag?.nodes.some(
      (n) =>
        n.node_type === "procurement.award_approval" && n.status === "STALE",
    ),
  );
  const [workspaceRevision, setWorkspaceRevision] = useState(0);
  const changed = useCallback(() => {
    data.refresh();
    loadJobs();
    setWorkspaceRevision((old) => old + 1);
  }, [data.refresh, loadJobs]);
  const selectTab = (tab: Tab) => go("detail", jobId, tab);
  const openJob = (id: string) => {
    go("detail", id);
    loadJobs();
  };
  /** The bid comparison lives in the job's Evidence view, opened on the verified bid tab. */
  const compareQuotes = (id: string) => go("detail", id, "citations", null, undefined, "bid_tab");
  const openCitation = (c: Citation) => {
    go("detail", jobId, "citations");
    setCitation(c);
  };
  const filtered = useMemo(
    () => jobs.filter((job) => filter === "all" ||
      (filter === "attention" ? job.open_hitl > 0 : job.status === "SUCCEEDED")),
    [jobs, filter],
  );
  const showPalette = useCallback(() => {
    if (palette.current?.open) return;
    paletteTrigger.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    paletteNavigated.current = false;
    setCommand("");
    palette.current?.showModal();
  }, []);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        showPalette();
      }
      if (e.key === "Escape" && more.current?.open) {
        more.current.open = false;
        more.current.querySelector("summary")?.focus();
      }
    };
    const outside = (e: PointerEvent) => {
      if (more.current && !more.current.contains(e.target as Node))
        more.current.open = false;
    };
    document.addEventListener("keydown", key);
    document.addEventListener("pointerdown", outside);
    return () => {
      document.removeEventListener("keydown", key);
      document.removeEventListener("pointerdown", outside);
    };
  }, [showPalette]);
  const extra: [Tab, string][] = [
    ["plan", "Execution plan"],
    ["timeline", "Activity timeline"],
    ["ledger", "Action history"],
    ["economics", "Costs & usage"],
    ["search", "Search evidence"],
    ["audit", "Completion & export"],
  ];
  return (
    <div className={`workspace-app area-${route.area}`}>
      <a className="skip" href="#workspace-main">
        Skip to content
      </a>
      <div className="workspace-stage">
        <header className="topbar">
          <button
            className="btn ghost topbar-brand"
            aria-label={`${PRODUCT_NAME} home`}
            onClick={() => go("chat")}
          >
            <TernMark size={32} />
            <strong>{PRODUCT_NAME}</strong>
          </button>
          <PrimaryNav
            active={
              route.area === "chat"
                ? "chat"
                : route.area === "actions"
                  ? "actions"
                  : route.area === "activity"
                    ? "activity"
                    : route.area === "jobs" || route.area === "detail"
                      ? "jobs"
                      : null
            }
            items={[
              {
                id: "chat",
                label: `Ask ${PRODUCT_NAME}`,
                icon: <Icon name="chat" />,
                onClick: () => go("chat"),
              },
              {
                id: "actions",
                label: "Inbox",
                icon: <Icon name="inbox" />,
                count: pending,
                onClick: () => go("actions"),
              },
              {
                id: "jobs",
                label: "Jobs",
                icon: <Icon name="jobs" />,
                onClick: () => go("jobs"),
              },
              {
                id: "activity",
                label: "Activity",
                icon: <Icon name="activity" />,
                onClick: () => go("activity"),
              },
            ]}
          />
          <div className="topbar-tools">
            <div ref={setHistorySlot} className="topbar-history-slot" />
            <DemoDataChip />
            <UnrestrictedBadge className="topbar-unrestricted" onClick={() => go("settings", route.job, "summary", null, "autonomy")} />
            <button
              className="topbar-search"
              onClick={showPalette}
              aria-label="Search jobs and navigate"
              aria-haspopup="dialog"
            >
              <Icon name="search" />
              <span className="search-label">Search</span>
              <kbd>⌘K</kbd>
            </button>
            <button
              className="icon-circle primary topbar-new"
              aria-label="New job"
              data-tip="New job"
              aria-current={route.area === "new" ? "page" : undefined}
              onClick={() => go("new")}
            >
              <Icon name="plus" />
            </button>
          </div>
        </header>
        <main
          id="workspace-main"
          className={`workspace-content${route.area === "detail" ? " detail-content" : ""}`}
        >
          <Conversation
            visible={route.area === "chat" || chatOpen}
            drawer={route.area !== "chat"}
            historySlot={historySlot}
            explainNonce={explainNonce}
            context={{
              job_id:
                route.area === "detail"
                  ? jobId
                  : route.area === "actions"
                    ? route.job
                    : null,
              view: route.area === "detail" ? route.tab : route.area,
              request_id: route.request ?? (route.area === "detail" && open === 1 ? data.tickets.find((ticket) => ticket.actionable && ticket.status === "OPEN" && !(staleAward && ticket.node_id === "hitl_award"))?.hitl_id : null),
            }}
            onClose={() => setChatOpen(false)}
            jobTitle={job && (route.area === "detail" || route.job) ? jobTitle(job) : undefined}
            onAction={(action) =>
              go(
                "detail",
                action.job_id ?? null,
                action.request_id && (action.money || isReview(action) || action.kind === "reject") ? "hitl" : "summary",
                action.request_id ?? null,
              )
            }
            onReopen={(action) => go("detail", action.job_id ?? null, "hitl")}
            onWorkspaceChanged={changed}
          />
          {listError && (
            <div className="banner banner-err" role="alert">
              Unable to refresh jobs. Existing data may be out of date.{" "}
              <button className="btn small" onClick={loadJobs}>
                Retry
              </button>
            </div>
          )}
          {visited.current.has("jobs") && (
            <div className="view-pane" data-view="jobs" hidden={route.area !== "jobs"}>
              <div className="page-heading">
                <div>
                  <h1 tabIndex={-1}>
                    Jobs
                  </h1>
                </div>
                <span className="record-count">
                  {jobs.length} {jobs.length === 1 ? "job" : "jobs"}
                </span>
              </div>
              <div className="list-toolbar">
                <Segmented
                  label="Job filters"
                  value={filter}
                  onChange={setFilter}
                  options={[
                    { id: "all", label: "All jobs" },
                    { id: "attention", label: "Needs attention" },
                    { id: "complete", label: "Completed" },
                  ]}
                />
              </div>
              <div className="job-table">
                <div className="job-table-head">
                  <span>Job</span>
                  <span>Status</span>
                  <span>Next action</span>
                  <span>Updated</span>
                </div>
                {filtered.map((j) => (
                  <button
                    key={j.job_id}
                    className="job-record"
                    onClick={() => openJob(j.job_id)}
                  >
                    <span className="job-name">
                      <span className="record-icon">
                        <Icon
                          name={
                            j.job_type === "procure_package" ? "jobs" : "file"
                          }
                        />
                      </span>
                      <span>
                        <strong>{jobTitle(j)}</strong>
                        <small>{kind(j)}</small>
                      </span>
                    </span>
                    <StatusPill status={j.status} />
                    <span className={`job-next ${j.open_hitl ? "attention-text" : "muted"}`}>
                      {j.open_hitl ? <>Review {j.open_hitl} {j.open_hitl === 1 ? "request" : "requests"}</> : "No decision waiting"}
                    </span>
                    <time dateTime={j.updated_at}>
                      {workspaceTime(j.updated_at)}
                      <Icon name="chevron" />
                    </time>
                  </button>
                ))}
                {!filtered.length && (
                  <div className="empty-state">
                    <h3>
                      {!loaded
                        ? "Loading your jobs…"
                        : filter !== "all"
                          ? "No matching jobs"
                          : "Your first job starts here"}
                    </h3>
                    <p>
                      {filter !== "all"
                        ? "Try another search or filter."
                        : `Give ${PRODUCT_NAME} a goal, or explore a sample in Workspace setup.`}
                    </p>
                    {loaded && !jobs.length && (
                      <button className="btn primary" onClick={() => go("new")}>
                        Create a job
                      </button>
                    )}
                  </div>
                )}
              </div>
              <div className="workspace-caption">
                <Icon name="check" />
                External actions remain subject to their approval gates.
              </div>
            </div>
          )}
          {route.area === "detail" && (
            <div className="view-pane" data-view="detail">
            {!job ? (
              <div className="empty-state">
                <h1 tabIndex={-1}>
                  {loaded ? "Job not available" : "Loading job…"}
                </h1>
                <p>This job may not exist or may no longer be accessible.</p>
                <button className="btn" onClick={() => go("jobs")}>
                  Back to jobs
                </button>
              </div>
            ) : (
              <>
                <div className="document-heading">
                  <div className="document-meta">
                    <span>{kind(job)}</span>
                    <span>Plan</span>
                  </div>
                  <div className="document-title-row">
                    <h1 tabIndex={-1}>{jobTitle(job)}</h1>
                    <button type="button" className="btn small assistant-action" onClick={explainIt}>
                      Explain it to me<Icon name="arrow" />
                    </button>
                  </div>
                </div>
                <div className="document-nav">
                  <Segmented
                    mode="nav"
                    label="Job views"
                    value={route.tab}
                    onChange={(id) => selectTab(id as Tab)}
                    options={[
                      { id: "summary", label: "Overview" },
                      { id: "dag", label: "Workflow" },
                      { id: "citations", label: "Evidence" },
                      { id: "hitl", label: "Decisions", count: open },
                      { id: "story", label: "Story" },
                    ]}
                    trailing={
                      <details ref={more} className="more-menu">
                        <summary aria-label="More job views">···</summary>
                        <div>
                          {extra.map(([id, label]) => (
                            <button key={id} onClick={() => selectTab(id)}>
                              {label}
                            </button>
                          ))}
                        </div>
                      </details>
                    }
                  />
                </div>
                {data.error && (
                  <div className="banner banner-err" role="alert">
                    Job data is unavailable. Actions are disabled until it can
                    be refreshed.
                    <button className="btn small" onClick={data.refresh}>
                      Retry
                    </button>
                  </div>
                )}
                {data.warnings.length > 0 && (
                  <div className="banner banner-stale" role="status">
                    Some supporting information is unavailable.
                  </div>
                )}
                <div className="job-view" key={jobId}>
                  {route.tab === "summary" && (
                    <>
                      <AgentStatus
                        job={job}
                        data={data}
                        onReview={() => selectTab("hitl")}
                        onOpenActivity={() => go("activity")}
                      />
                      <Overview job={job} data={data} offline={offline} />
                      {job.job_type === "procure_package" && (
                        <WorkMilestones data={data} />
                      )}
                      <ReliabilityPanel jobId={jobId!} />
                      <WorkResult
                        job={job}
                        onHistory={() => selectTab("audit")}
                      />
                      <WorkActivity
                        data={data}
                        jobId={job.job_id}
                        onAll={() => selectTab("timeline")}
                      />
                      <p className="freshness">
                        {data.updatedAt
                          ? `Data refreshed ${workspaceTime(data.updatedAt)}`
                          : "Waiting for job data"}{" "}
                        ·{" "}
                        {data.live
                          ? "Receiving updates"
                          : "Stream reconnecting; showing last received data"}
                      </p>
                    </>
                  )}
                  {route.tab === "dag" && (
                    <DagPanel
                      jobId={jobId!}
                      dag={data.dag}
                      onOpenCitation={openCitation}
                    />
                  )}
                  {route.tab === "citations" && (
                    <>
                      <UploadEvidence
                        key={jobId}
                        jobId={jobId!}
                        onUploaded={changed}
                      />
                      <JobFiles jobId={jobId!} version={data.updatedAt} />
                      <CitationsPanel
                        jobId={jobId!}
                        dag={data.dag}
                        citations={data.citations}
                        selected={citation}
                        onSelect={setCitation}
                        initialReport={route.report}
                      />
                    </>
                  )}
                  {route.tab === "hitl" && (
                    <HitlPanel
                      selectedRequest={route.request}
                      citations={data.citations}
                      jobId={jobId!}
                      job={job}
                      data={data}
                      tickets={data.tickets}
                      onChanged={changed}
                      offline={offline}
                      staleAward={staleAward}
                      onCompareQuotes={compareQuotes}
                    />
                  )}
                  {route.tab === "ledger" && (
                    <div className="stack">
                      <LedgerPanel ledger={data.ledger} events={data.events} />
                      <ReliabilityPanel jobId={jobId!} />
                    </div>
                  )}
                  {route.tab === "economics" && (
                    <EconomicsPanel
                      jobId={jobId!}
                      jobEconomics={data.economics}
                    />
                  )}
                  {route.tab === "plan" && (
                    <Panel title="Execution plan">
                      <PlanReviewView jobId={jobId!} />
                    </Panel>
                  )}
                  {route.tab === "timeline" && <TimelinePanel jobId={jobId!} />}
                  {route.tab === "search" && (
                    <EvidenceSearchPanel
                      jobId={jobId!}
                      citations={data.citations}
                      onOpen={openCitation}
                    />
                  )}
                  {route.tab === "audit" && <CompletionPanel jobId={jobId!} />}
                  {route.tab === "story" && <StoryPanel jobId={jobId!} />}
                </div>
              </>
            )}
            </div>
          )}
          {visited.current.has("actions") && (
            <div className="view-pane" data-view="actions" hidden={route.area !== "actions"}>
              <div className="page-heading">
                <div>
                  <h1 tabIndex={-1}>
                    Review inbox
                  </h1>
                </div>
                {route.job && <button type="button" className="btn small assistant-action" onClick={explainIt}>
                  Explain it to me<Icon name="arrow" />
                </button>}
              </div>
              <ManagerInbox
                jobs={jobs}
                selectedRef={route.request}
                onSelect={(item) => {
                  if (route.area === "actions") go("actions", item.job_id, "summary", item.ref);
                  else inboxPick.current = item;
                }}
                onOpenJob={(id, workflow) =>
                  id
                    ? go("detail", id, workflow ? "dag" : "summary")
                    : go("jobs")
                }
                onJobsChanged={loadJobs}
                onCompareQuotes={compareQuotes}
              />
              {jobs.some((j) => j.status === "SUCCEEDED") && (
                <section
                  className="attention-completed"
                  aria-labelledby="finished-jobs"
                >
                  <h2 id="finished-jobs">Recently finished</h2>
                  <ul className="attention-list">
                    {jobs
                      .filter((j) => j.status === "SUCCEEDED")
                      .sort((a, b) => b.updated_at.localeCompare(a.updated_at))
                      .slice(0, 3)
                      .map((j) => (
                        <li key={j.job_id}>
                          <span className="attention-icon">
                            <Icon name="check" />
                          </span>
                          <div>
                            <h3>{jobTitle(j)}</h3>
                            <p>{workspaceTime(j.updated_at)}</p>
                          </div>
                          <button
                            className="btn"
                            onClick={() => openJob(j.job_id)}
                          >
                            View job
                            <Icon name="arrow" />
                          </button>
                        </li>
                      ))}
                  </ul>
                </section>
              )}
            </div>
          )}
          {route.area === "activity" && (
            <div className="view-pane" data-view="activity">
              <ActivityPage onOpenJob={openJob} onOpenDecision={(id, hitlId) => go("actions", id, "summary", hitlId)} />
            </div>
          )}
          {visited.current.has("settings") && (
            <div className="view-pane" data-view="settings" hidden={route.area !== "settings"}>
              <Settings
                section={route.section}
                onSection={(section) => go("settings", route.job, "summary", null, section)}
                onJobCreated={openJob}
                project={project}
                setProject={setProject}
              />
            </div>
          )}
          {route.area === "new" && (
            <div className="view-pane" data-view="new">
              <div className="page-heading">
                <div>
                  <div className="overline">Delegate work</div>
                  <h1 tabIndex={-1}>
                    Start with an outcome
                  </h1>
                  <p>
                    Describe the work. {PRODUCT_NAME} will report whether it can plan it.
                  </p>
                </div>
              </div>
              <Composer
                onCreated={(id) => {
                  go("detail", id, "hitl");
                  loadJobs();
                }}
                project={project}
              />
            </div>
          )}
        </main>
      </div>
      <div className="workspace-floats">
        <div className="float-start">
          <ActivityDock
            jobs={jobs}
            refreshRevision={workspaceRevision}
            onOpenJob={openJob}
            onOpenInbox={() => go("actions")}
            onOpenActivity={() => go("activity")}
            onOpenRequest={(item) =>
              item.kind === "failed_step"
                ? go("detail", item.job_id, "dag")
                : go("actions", item.job_id, "summary", item.ref)
            }
          />
          <button
            type="button"
            className="icon-circle topbar-settings"
            aria-label="Settings"
            data-tip="Settings"
            data-tip-pos="top"
            aria-current={route.area === "settings" ? "page" : undefined}
            onClick={() => go("settings")}
          >
            <Icon name="gear" />
          </button>
        </div>
        <div className="workspace-source"><DemoControls onActed={changed} /></div>
      </div>
      <dialog
        ref={palette}
        className="command-palette"
        aria-label="Search jobs and navigate"
        onClick={(e) => {
          if (e.target === e.currentTarget) e.currentTarget.close();
        }}
        onClose={() => {
          if (!paletteNavigated.current) paletteTrigger.current?.focus();
        }}
        onKeyDown={(e) => {
          if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
          const stops = [
            ...e.currentTarget.querySelectorAll<HTMLElement>(".command-input input, .command-results button"),
          ];
          const at = stops.indexOf(document.activeElement as HTMLElement);
          const next = stops[(at + (e.key === "ArrowDown" ? 1 : -1) + stops.length) % stops.length];
          e.preventDefault();
          next?.focus();
        }}
      >
        <div className="command-sheet">
          <div className="command-input">
            <Icon name="search" />
            <input
              autoFocus
              aria-label="Search commands"
              placeholder="Find a job or go to…"
              value={command}
              onChange={(e) => setCommand(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter")
                  palette.current?.querySelector<HTMLButtonElement>(".command-results button")?.click();
              }}
            />
            <button
              className="command-esc"
              type="button"
              aria-label="Close search"
              onClick={() => palette.current?.close()}
            >
              Esc
            </button>
          </div>
          {(() => {
            const needle = command.toLowerCase();
            const destinations = (
              [
                ["chat", "Ask " + PRODUCT_NAME, "chat", ""],
                ["actions", "Inbox", "inbox", ""],
                ["jobs", "All jobs", "jobs", ""],
                ["activity", "What " + PRODUCT_NAME + " is doing", "activity", ""],
                ["new", "Create a job", "plus", ""],
                ["connectors", "Connectors", "plug", "Settings"],
                ["autonomy", "Unrestricted mode", "bolt", "Settings"],
                ["connections", "Service health", "connect", "Settings"],
                ["usage", "Usage & spend", "chart", "Settings"],
                ["models", "Model connections", "model", "Settings"],
                ["setup", "Workspace setup", "settings", "Settings"],
              ] as [Area | "connections" | "setup" | "connectors" | "autonomy" | "usage" | "models", string, string, string][]
            ).filter(([, name]) => name.toLowerCase().includes(needle));
            const matches = jobs.filter((j) => jobTitle(j).toLowerCase().includes(needle));
            return (
              <div className="command-results">
                {destinations.length > 0 && (
                  <section aria-label="Go to">
                    <h2 className="command-label">Go to</h2>
                    {destinations.map(([id, name, icon, hint]) => (
                      <button key={id} type="button" onClick={() => go(id)}>
                        <Icon name={icon} />
                        <span className="command-name">{name}</span>
                        {hint && <span className="command-hint">{hint}</span>}
                        <Icon name="arrow" />
                      </button>
                    ))}
                  </section>
                )}
                {matches.length > 0 && (
                  <section aria-label="Jobs">
                    <h2 className="command-label">Jobs</h2>
                    {matches.map((j) => (
                      <button key={j.job_id} type="button" onClick={() => openJob(j.job_id)}>
                        <Icon name="file" />
                        <span className="command-name">{jobTitle(j)}</span>
                        <span className="command-hint">Job</span>
                      </button>
                    ))}
                  </section>
                )}
                {!destinations.length && !matches.length && (
                  <p className="command-empty">Nothing matches “{command}”.</p>
                )}
              </div>
            );
          })()}
        </div>
      </dialog>
    </div>
  );
}
