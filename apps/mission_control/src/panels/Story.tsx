import { useEffect, useMemo, useState, type CSSProperties } from "react";
import { authHeaders, ws, type JobStory, type StoryEntry } from "../api";
import { Panel } from "../ui";

// One colour + glyph per entry type; the palette reuses the app's status colours.
const KIND: Record<string, { label: string; color: string; glyph: string }> = {
  job: { label: "Job", color: "var(--cyan)", glyph: "◆" },
  inbound: { label: "Inbound", color: "var(--green)", glyph: "✉" },
  decision: { label: "Agent decision", color: "#6b4fa3", glyph: "◇" },
  approval: { label: "Approval", color: "var(--amber)", glyph: "✓" },
  effect: { label: "Irreversible effect", color: "var(--text)", glyph: "➤" },
  restart: { label: "Crash / restart", color: "var(--red)", glyph: "↻" },
  outage: { label: "Outage", color: "var(--red)", glyph: "⚠" },
  timer: { label: "Clock", color: "var(--grey)", glyph: "◷" },
  model: { label: "Model call", color: "var(--cyan)", glyph: "∑" },
};
const HEADLINE = ["crash", "reconciled", "stale_refused", "duplicate"];

const CSS = `
.story-summary{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.story-filter{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 8px;padding:0;border:0}
.story-filter button{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--edge);border-radius:999px;background:#fff;padding:3px 10px;font-size:12px}
.story-filter button[aria-pressed=false]{opacity:.45;text-decoration:line-through}
.story-glyph{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:50%;background:var(--k);color:#fff;font-size:11px;flex:none}
.story-day{margin-top:18px}
.story-day h3{position:sticky;top:0;z-index:1;margin:0 0 6px;padding:6px 0;font-size:14px;background:#fcfdfa;border-bottom:1px solid var(--edge-soft)}
.story-day h3 small{font-weight:400;color:var(--text-3);margin-left:6px}
.story-list{list-style:none;margin:0;padding:0 0 0 12px;border-left:2px solid var(--edge)}
.story-item{position:relative;padding:6px 0 6px 16px}
.story-item>.story-glyph{position:absolute;left:-23px;top:12px;box-shadow:0 0 0 3px #fcfdfa}
.story-card{background:#fff;border:1px solid var(--edge-soft);border-left:3px solid var(--k);border-radius:8px;padding:8px 12px}
.story-line{display:flex;flex-wrap:wrap;gap:8px;font-size:11px;color:var(--text-3)}
.story-line b{color:var(--k)}
.story-card h4{margin:2px 0;font-size:13.5px}
.story-card p{margin:3px 0;color:var(--text-2);font-size:12.5px}
.story-badges{display:flex;flex-wrap:wrap;gap:5px;margin:4px 0}
.sb{font-size:10.5px;font-weight:600;border-radius:999px;padding:1px 8px;border:1px solid var(--edge);background:#f3f3f1;color:var(--text-2)}
.sb-crash{background:#fbeaea;border-color:#e6b9ba;color:#8f2c2e}
.sb-reconciled{background:#e8f3ee;border-color:#b5d6c6;color:#245a44}
.sb-stale_refused{background:#fbf1e3;border-color:#e5cb9f;color:#6d4813}
.sb-duplicate{background:#eef1f8;border-color:#c2cbe3;color:#34508f}
.sb-draft{background:var(--text);border-color:var(--text);color:#fff}
.story-card details summary{font-size:11.5px;color:var(--cyan)}
.story-card pre{font:11px/1.45 var(--mono);background:var(--bg-recess);border-radius:6px;padding:8px;max-height:320px;overflow:auto;white-space:pre-wrap;word-break:break-word}
`;

function Badges({ entry }: { entry: StoryEntry }) {
  if (!entry.badges.length) return null;
  return <div className="story-badges">{entry.badges.map((b, i) =>
    <span key={b} className={`sb sb-${b}`}>{entry.badge_labels[i] ?? b}</span>)}</div>;
}

function Entry({ entry }: { entry: StoryEntry }) {
  const k = KIND[entry.kind] ?? { label: entry.kind, color: "var(--grey)", glyph: "•" };
  const style = { "--k": k.color } as CSSProperties;
  return <li className="story-item" style={style} data-kind={entry.kind}>
    <span className="story-glyph" aria-hidden="true">{k.glyph}</span>
    <div className="story-card">
      <div className="story-line">
        <b>{k.label}</b>
        <span title={`${entry.clock_basis} clock`}>{(entry.sim_at ?? "").slice(11, 19)} · {entry.clock_basis}</span>
        {entry.seq !== null && <span>event #{entry.seq}</span>}
      </div>
      <h4>{entry.title}</h4>
      <Badges entry={entry} />
      {entry.detail && <p>{entry.detail}</p>}
      {Object.keys(entry.evidence).length > 0 && <details>
        <summary>Evidence</summary>
        <pre>{JSON.stringify(entry.evidence, null, 2)}</pre>
      </details>}
    </div>
  </li>;
}

export function StoryPanel({ jobId }: { jobId: string }) {
  const [story, setStory] = useState<JobStory | null>(null);
  const [error, setError] = useState("");
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  useEffect(() => {
    let active = true;
    const load = () => ws.story(jobId).then(value => { if (active) { setStory(value); setError(""); } })
      .catch((reason: Error) => { if (active) setError(reason.message); });
    setStory(null);
    void load();
    const timer = window.setInterval(() => { void load(); }, 15_000);
    return () => { active = false; window.clearInterval(timer); };
  }, [jobId]);

  const days = useMemo(() => {
    const out: { day: number; date: string; entries: StoryEntry[] }[] = [];
    for (const e of story?.entries ?? []) {
      if (hidden.has(e.kind)) continue;
      const last = out[out.length - 1];
      if (last && last.day === e.sim_day) last.entries.push(e);
      else out.push({ day: e.sim_day, date: (e.sim_at ?? "").slice(0, 10), entries: [e] });
    }
    return out;
  }, [story, hidden]);

  const toggle = (kind: string) => setHidden(prev => {
    const next = new Set(prev);
    if (next.has(kind)) next.delete(kind); else next.add(kind);
    return next;
  });
  const download = async () => {
    const res = await fetch(`/api/jobs/${jobId}/story?format=html`, { headers: authHeaders() });
    if (!res.ok) { setError(`Export failed (${res.status})`); return; }
    const url = URL.createObjectURL(new Blob([await res.text()], { type: "text/html" }));
    const a = document.createElement("a");
    a.href = url; a.download = `story_${jobId}.html`; a.click();
    URL.revokeObjectURL(url);
  };

  return <Panel title="Job story" aside={story && <button className="btn small" type="button" onClick={() => { void download(); }}>Download offline page</button>}>
    <style>{CSS}</style>
    {error && <p className="error" role="alert">{error}</p>}
    {!story && !error && <p role="status">Reading persisted job state…</p>}
    {story && <>
      <p className="muted small-text">
        {story.entries.length} entries across {story.days.length} simulated day(s). Model cost: {story.cost.status}
        {story.cost.reason ? ` (${story.cost.reason})` : story.cost.cost_usd !== null ? ` USD ${story.cost.cost_usd.toFixed(4)}` : ""}.
        {story.sources.story_journal !== "present" && " Restart, duplicate and refusal entries need the story journal, which this state does not have."}
      </p>
      <div className="story-summary" aria-label="Recovery highlights">
        {HEADLINE.map(b => <span key={b} className={`sb sb-${b}`}>{story.badges[b]} × {story.counts[`badge:${b}`] ?? 0}</span>)}
      </div>
      <fieldset className="story-filter">
        <legend className="small-text muted">Show entry types</legend>
        {story.kinds.filter(k => story.counts[k]).map(k => {
          const meta = KIND[k];
          return <button key={k} type="button" aria-pressed={!hidden.has(k)} onClick={() => toggle(k)}
            style={{ "--k": meta?.color ?? "var(--grey)" } as CSSProperties}>
            <span className="story-glyph" aria-hidden="true">{meta?.glyph ?? "•"}</span>{meta?.label ?? k} ({story.counts[k]})
          </button>;
        })}
      </fieldset>
      {days.map(d => <section className="story-day" key={d.day} aria-label={`Day ${d.day}`}>
        <h3>Day {d.day}<small>{d.date} · simulated clock</small></h3>
        <ol className="story-list">{d.entries.map(e => <Entry key={e.id} entry={e} />)}</ol>
      </section>)}
      <p className="muted small-text">{story.clock_note}</p>
    </>}
  </Panel>;
}
