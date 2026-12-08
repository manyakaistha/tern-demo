import { Fragment, useState } from "react";
import type { ReactNode } from "react";

export const decisionNeeded = "Needs your decision";
export const draftApprovalConsequence = "Approval creates an unissued draft. No supplier notification.";

export function workspaceCopy(text: string, suppliers: Record<string, string> = {}) {
  return text
    .replace(/\bV-[A-Z]\b/g, (code) => suppliers[code] ?? "the supplier")
    .replace(/\b(?:Quote revision|Rev\.?)\s+([A-Z])\b/gi, (_, revision: string) => `Revision ${revision.toUpperCase()}`)
    .replace(/\b(?:Needs decision|Decision needed|Decision pending|Awaiting approval|Waiting for a reviewer)\b/gi, decisionNeeded)
    .replace(/\b(?:estimated|planning|planned|forecast) delivery(?: date)?\s*\(P80\)/gi, "planned delivery date")
    .replace(/\bP80\b/gi, "planned delivery date")
    .replace(/\bPlan v\d+\b/gi, "Plan")
    .replace(/\bengine clock\b/gi, "workspace time")
    .replace(/\s*\(SYNTHETIC\)(['’]s)/gi, "$1 (SYNTHETIC)")
    .replace(/\bGMT(?=[+-]\d)/g, "UTC");
}

export const DEMO_DISCLAIMER = "All vendors, people, projects, prices and quotes in this demo are fictional. Any resemblance to real companies is coincidental.";
export const SAMPLE_SUPPLIER_DESCRIPTION = `Synthetic supplier from the demo data set. ${DEMO_DISCLAIMER}`;

/** Persistent, non-dismissable shell disclosure: fictional demo data. Shown in live and replay mode. */
export function DemoDataChip() {
  return (
    <span className="demo-data-chip" role="note" title={DEMO_DISCLAIMER} aria-label={DEMO_DISCLAIMER}>
      <span className="demo-data-dot" aria-hidden="true" />
      Fictional demo data
    </span>
  );
}

export function SampleTag() {
  return (
    <span
      className="sample-tag"
      title={SAMPLE_SUPPLIER_DESCRIPTION}
      aria-description={SAMPLE_SUPPLIER_DESCRIPTION}
    >
      Synthetic
    </span>
  );
}

export function WorkspaceText({
  text,
  suppliers,
  showSampleTag = true,
}: {
  text: string;
  suppliers?: Record<string, string>;
  showSampleTag?: boolean;
}) {
  const parts = workspaceCopy(text, suppliers).split(/\s*\(SYNTHETIC\)/gi);
  return parts.map((part, index) => (
    <Fragment key={index}>
      {part}
      {showSampleTag && index < parts.length - 1 && (
        <>
          {"\u00a0"}
          <SampleTag />
        </>
      )}
    </Fragment>
  ));
}

export function StatusPill({ status }: { status: string }) {
  return (
    <span className={`pill st-${status}`}>
      {{
        WAITING_HUMAN: decisionNeeded,
        WAITING_EXTERNAL: "Waiting for replies",
        SUCCEEDED: "Workflow finished",
        RUNNING: "In progress",
        PREPARED: "Prepared",
        UNKNOWN_OUTCOME: "Outcome unknown",
      }[status] ?? humanize(status)}
    </span>
  );
}

export type SegmentedOption = { id: string; label: string; count?: number };

/**
 * The one page-level tab / filter menu. Flat ink-underlined tabs on a hairline, deliberately unlike the raised
 * teal pill used by the top navigation. `mode="nav"` marks the active view with aria-current (route tabs);
 * `mode="filter"` uses aria-pressed (filters and scope switches).
 */
export function Segmented({
  options,
  value,
  onChange,
  label,
  mode = "filter",
  trailing,
}: {
  options: SegmentedOption[];
  value: string;
  onChange: (id: string) => void;
  label: string;
  mode?: "nav" | "filter";
  trailing?: ReactNode;
}) {
  const items = options.map((o) => {
    const active = o.id === value;
    return (
      <button
        key={o.id}
        type="button"
        className="segmented-item"
        aria-current={mode === "nav" && active ? "page" : undefined}
        aria-pressed={mode === "filter" ? active : undefined}
        onClick={() => onChange(o.id)}
      >
        {o.label}
        {!!o.count && <span className="segmented-count">{o.count}</span>}
      </button>
    );
  });
  const body = (
    <>
      <div className="segmented-items">{items}</div>
      {trailing}
    </>
  );
  return mode === "nav" ? (
    <nav className="segmented" aria-label={label}>{body}</nav>
  ) : (
    <div className="segmented" role="group" aria-label={label}>{body}</div>
  );
}

export function Json({
  value,
  collapsed = false,
}: {
  value: unknown;
  collapsed?: boolean;
}) {
  const [open, setOpen] = useState(!collapsed);
  const text = JSON.stringify(value, null, 2) ?? "null";
  return (
    <div className="json">
      <button
        className="btn ghost small"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
      >
        {open ? "Hide JSON" : "Show JSON"}
      </button>
      {open && (
        <pre className="mono">
          {text.length > 12000
            ? `${text.slice(0, 12000)}\n… (${text.length - 12000} more characters)`
            : text}
        </pre>
      )}
    </div>
  );
}

export function Panel({
  title,
  aside,
  children,
}: {
  title: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>{title}</h2>
        <div className="row">{aside}</div>
      </header>
      <div className="panel-body">{children}</div>
    </section>
  );
}

export const usd = (v: number | null | undefined, digits = 4) =>
  v === null || v === undefined ? "-" : `$${v.toFixed(digits)}`;
const workspaceDateTime = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
});
const localZoneFormats = [undefined, "en-IN", "en-GB", "en-US"].map(
  (locale) => new Intl.DateTimeFormat(locale, { timeZoneName: "short" }),
);
const workspaceCalendarDate = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});
export const workspaceTime = (isoOrMs: string | number) => {
  const parsed = new Date(isoOrMs);
  if (Number.isNaN(parsed.getTime())) return workspaceCopy(String(isoOrMs));
  const zones = localZoneFormats.map((format) =>
    format.formatToParts(parsed).find((part) => part.type === "timeZoneName")?.value ?? "UTC",
  );
  const zone = zones.find((label) => !/[+-]\d/.test(label)) ?? zones[0].replace(/^GMT/, "UTC");
  return `${workspaceDateTime.format(parsed)} ${zone}`;
};
export const workspaceDate = (value?: string | null) => {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value) || Number.isNaN(Date.parse(value))) {
    return "Not provided";
  }
  return workspaceCalendarDate.format(new Date(`${value}T00:00:00Z`));
};
export const shortTime = workspaceTime;

export const shortId = (id: string, n = 10) =>
  id.length > n + 4 ? `${id.slice(0, n)}…${id.slice(-4)}` : id;

export function humanize(value: string) {
  const words = value.toLowerCase().replace(/[_.]/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export const money = (value: number | null | undefined) =>
  value == null
    ? "—"
    : new Intl.NumberFormat("en-US", {
        style: "currency",
        currency: "USD",
        maximumFractionDigits: 2,
        minimumFractionDigits: 0,
      }).format(value);

const STEP_LABELS: Record<string, string> = {
  await_context: "Collect project inputs",
  directory: "Find qualified vendors",
  need_date: "Get required delivery date",
  allowances: "Read pricing allowances",
  spec: "Read specification",
  project_context: "Check project requirements",
  hitl_plan: "Review quote requests",
  rfq_send: "Send quote request",
  await_quote: "Wait for quote",
  quote: "Review vendor quote",
  schedule_risk: "Forecast delivery",
  level_bids: "Compare adjusted bids",
  recommend: "Recommend supplier",
  hitl_award: "Review award",
  po_draft: "Draft purchase order",
  late: "Find late submittals",
  parties: "Find responsible contacts",
  window: "Check follow-up window",
  hitl_followups: "Review follow-ups",
  chase: "Send follow-ups",
  report: "Summarize follow-ups",
};

export function stepLabel(id: string, suppliers?: Record<string, string>) {
  const [key, ...suffix] = id.split(":");
  return workspaceCopy([STEP_LABELS[key] ?? humanize(key), ...suffix].join(" · "), suppliers);
}

export const STEP_STATUS: Record<string, string> = {
  SUCCEEDED: "Done",
  SATISFIED: "Reused",
  STALE: "Needs recheck",
  WAITING: "Waiting",
  READY: "Queued",
  RUNNING: "Running",
  PENDING: "Upcoming",
  SKIPPED: "Skipped",
  CANCELLED: "Cancelled",
  FAILED: "Failed",
};
