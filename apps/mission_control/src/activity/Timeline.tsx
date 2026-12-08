import { useEffect, useRef, useState } from "react";
import { fmtDuration, label, labelParts, STATUS_TEXT } from "./format";
import type { ActivityJob, Step } from "./types";

const ROW = 30;
const BAR = 14;
const AXIS = 26;
const NAME_W = 330;

/** Nice round tick spacing (ms) for an axis spanning `span` ms with roughly `want` ticks. */
function tickStep(span: number, want: number): number {
  const steps = [100, 250, 500, 1000, 2000, 5000, 10_000, 15_000, 30_000, 60_000, 120_000, 300_000, 600_000, 1_800_000, 3_600_000,
    7_200_000, 21_600_000, 43_200_000, 86_400_000];
  return steps.find((s) => span / s <= want) ?? 86_400_000 * Math.ceil(span / 86_400_000 / want);
}

function useWidth() {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setWidth(Math.max(el.clientWidth, 360));
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width] as const;
}

const ms = (iso: string | null) => (iso ? Date.parse(iso) : NaN);

/**
 * Swimlane chart of the same steps the tree shows: one lane per step, a bar from its recorded start to its recorded end
 * (or to "now" while it is running), with its tool calls and outside actions drawn as ticks on the lane. Upcoming steps
 * have no bar because they have not happened. Plain SVG; every bar is keyboard-focusable and carries a text label.
 */
export function Timeline({ job, now }: { job: ActivityJob; now: number }) {
  const [ref, width] = useWidth();
  const lanes = job.steps.filter((s) => s.kind === "node" || s.kind === "approval" || s.kind === "effect");
  const timed = lanes.filter((s) => !Number.isNaN(ms(s.started_at)));
  const t0 = Math.min(ms(job.started_at), ...timed.map((s) => ms(s.started_at)));
  const live = !job.ended_at && job.status !== "CANCELLED";
  const t1 = Math.max(
    ...timed.map((s) => (Number.isNaN(ms(s.ended_at)) ? (s.status === "running" || s.status === "waiting" ? now : ms(s.started_at)) : ms(s.ended_at))),
    live ? now : ms(job.ended_at),
    t0 + 1000,
  );
  const span = t1 - t0;
  const plotW = Math.max(width - NAME_W - 24, 120);
  const x = (t: number) => NAME_W + ((t - t0) / span) * plotW;
  const every = tickStep(span, Math.max(Math.floor(plotW / 110), 2));
  const ticks: number[] = [];
  for (let t = 0; t <= span; t += every) ticks.push(t);
  const height = AXIS + lanes.length * ROW + 8;

  const bar = (s: Step) => {
    const a = ms(s.started_at);
    if (Number.isNaN(a)) return null;
    const e = Number.isNaN(ms(s.ended_at)) ? (s.status === "running" || s.status === "waiting" ? now : a) : ms(s.ended_at);
    return { x: x(a), w: Math.max(x(e) - x(a), 3) };
  };
  const text = (s: Step) => {
    const d = s.duration_ms ?? (Number.isNaN(ms(s.started_at)) ? null : (Number.isNaN(ms(s.ended_at)) ? now : ms(s.ended_at)) - ms(s.started_at));
    return `${label(s.label)}: ${STATUS_TEXT[s.status]}${d != null && s.status !== "pending" ? `, ${fmtDuration(d)}` : ""}`;
  };

  return (
    <div className="act-timeline" ref={ref}>
      {lanes.length === 0 ? (
        <p className="act-muted">No steps have started yet.</p>
      ) : (
        <svg width={width} height={height} role="group" aria-label={`Timeline of ${lanes.length} steps for ${job.title}`}>
          {ticks.map((t) => (
            <g key={t} className="act-tick">
              <line x1={x(t0 + t)} x2={x(t0 + t)} y1={AXIS - 6} y2={height - 4} />
              <text x={x(t0 + t)} y={12} textAnchor="middle">{t === 0 ? "start" : `+${fmtDuration(t)}`}</text>
            </g>
          ))}
          {lanes.map((s, i) => {
            const y = AXIS + i * ROW;
            const b = bar(s);
            const ticksOn = s.children.filter((c) => !Number.isNaN(ms(c.started_at)));
            return (
              <g key={s.id} className={`act-lane act-${s.status}`} transform={`translate(0 ${y})`}>
                <rect className="act-lane-bg" x={0} y={0} width={width} height={ROW} data-odd={i % 2 ? "true" : undefined} />
                <text className="act-lane-name" x={4} y={ROW / 2 + 4}>
                  {(() => {
                    const { name, synthetic } = labelParts(s.label);
                    return <>{name.length > 44 ? `${name.slice(0, 43)}…` : name}{synthetic && <tspan className="act-synthetic"> (synthetic)</tspan>}</>;
                  })()}
                  <title>{label(s.label)}</title>
                </text>
                {b ? (
                  <g tabIndex={0} role="img" aria-label={text(s)} className="act-bar-group">
                    <rect className="act-bar" x={b.x} y={(ROW - BAR) / 2} width={b.w} height={BAR} rx={4} />
                    {s.status === "running" && <rect className="act-bar-edge" x={b.x + b.w - 3} y={(ROW - BAR) / 2} width={3} height={BAR} rx={1.5} />}
                    {ticksOn.map((c) => {
                      const cb = bar(c);
                      return cb ? <rect key={c.id} className={`act-call act-${c.status}`} x={cb.x} y={ROW / 2 - 2} width={Math.max(cb.w, 3)} height={4} rx={2}><title>{text(c)}</title></rect> : null;
                    })}
                    <title>{text(s)}</title>
                  </g>
                ) : (
                  <text className="act-upcoming" x={NAME_W + 6} y={ROW / 2 + 4}>{STATUS_TEXT[s.status].toLowerCase()}</text>
                )}
              </g>
            );
          })}
        </svg>
      )}
      <ul className="act-legend" aria-label="Chart key">
        <li><i className="act-key act-done" />Done</li>
        <li><i className="act-key act-running" />Running now</li>
        <li><i className="act-key act-waiting" />Waiting</li>
        <li><i className="act-key act-failed" />Failed</li>
        <li><i className="act-key act-cancelled" />Stopped</li>
        <li><i className="act-key act-call" />Tool call or outside action (inner tick)</li>
      </ul>
    </div>
  );
}
