import { PRODUCT_NAME } from "../brand";
import { useEffect, useRef, useState } from "react";
import type { EventRow, LedgerEntry } from "../types";
import { humanize, Json, Panel, shortTime, stepLabel } from "../ui";

const STATUS_CLASS: Record<string, string> = { COMMITTED: "SUCCEEDED", PREPARED: "WAITING", FAILED: "FAILED", COMPENSATED: "STALE" };

export function LedgerPanel({ ledger, events }: { ledger: LedgerEntry[]; events: EventRow[] }) {
  const [open, setOpen] = useState<number | null>(null);
  const [follow, setFollow] = useState(true);
  const list = useRef<HTMLOListElement>(null);
  useEffect(() => {
    if (follow && list.current) list.current.scrollTop = list.current.scrollHeight;
  }, [events.length, follow]);

  return (
    <div className="two-col">
      <Panel title="External actions" aside={<span className="muted num">{ledger.length} entries</span>}>
        {!ledger.length ? <p className="empty">{PRODUCT_NAME} has taken no external actions yet.</p> : (
          <ul className="plain ledger-list">
            {ledger.map((l) => (
              <li key={l.idem_key}>
                <details className="inspect">
                  <summary>{stepLabel(l.node_id)} <span className={`pill st-${STATUS_CLASS[l.status] ?? "PENDING"}`}>{humanize(l.status)}{l.mode === "DRAFT" ? " draft" : ""}</span></summary>
                  <Json value={l} />
                </details>
              </li>
            ))}
          </ul>
        )}
      </Panel>
      <Panel title="Event timeline" aside={
        <label className="check-inline"><input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> Follow latest</label>}>
        <ol className="timeline" ref={list}>
          {events.map((e) => (
            <li key={e.seq} className={`ev ev-${e.event_type}`}>
              <button className="ev-row" onClick={() => setOpen(open === e.seq ? null : e.seq)} aria-expanded={open === e.seq}>
                <span className="num seq">#{e.seq}</span>
                <span className="ev-type">{humanize(e.event_type)}</span>
                <span className="mono clip">{e.node_id ? stepLabel(e.node_id) : ""}</span>
                <span className="muted">{e.actor}</span>
                <time className="muted num">{shortTime(e.created_at)}</time>
              </button>
              {open === e.seq && <Json value={e.payload} />}
            </li>
          ))}
        </ol>
      </Panel>
    </div>
  );
}
