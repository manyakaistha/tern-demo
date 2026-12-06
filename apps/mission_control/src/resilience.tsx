// Feature 55: every workspace panel renders explicit loading / empty / error / recovery states through these.
import { PRODUCT_NAME } from "./brand";
import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";

export interface Async<T> { data: T | null; error: string | null; loading: boolean; reload: () => void; stale: boolean }

/**
 * Loads `fn` on mount and whenever `deps` change, then re-polls every `pollMs`. A failed poll keeps the last good
 * data (`stale` = true) and the next successful poll clears the error, so panels recover without a page reload.
 */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[], pollMs = 8000): Async<T> {
  const [state, setState] = useState<{ data: T | null; error: string | null; loading: boolean }>({ data: null, error: null, loading: true });
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const gen = useRef(0);
  const run = useCallback(() => {
    const mine = ++gen.current;
    fnRef.current().then(
      (data) => { if (mine === gen.current) setState({ data, error: null, loading: false }); },
      (e: unknown) => { if (mine === gen.current) setState((s) => ({ data: s.data, error: e instanceof Error ? e.message : String(e), loading: false })); },
    );
  }, []);
  useEffect(() => {
    setState({ data: null, error: null, loading: true });
    run();
    const t = pollMs > 0 ? window.setInterval(run, pollMs) : undefined;
    return () => { gen.current++; if (t !== undefined) window.clearInterval(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return { ...state, reload: run, stale: state.data !== null && state.error !== null };
}

export function Skeleton({ rows = 3, label = "Loading" }: { rows?: number; label?: string }) {
  return (
    <div className="skeleton" role="status" aria-label={label}>
      {Array.from({ length: rows }, (_, i) => <div key={i} className="skeleton-row" style={{ width: `${92 - i * 14}%` }} />)}
      <span className="sr">{label}…</span>
    </div>
  );
}

export function EmptyState({ title, hint, children }: { title: string; hint?: string; children?: ReactNode }) {
  return <div className="empty-state"><strong>{title}</strong>{hint && <p className="muted">{hint}</p>}{children}</div>;
}

export function ErrorBanner({ error, onRetry, stale }: { error: string; onRetry?: () => void; stale?: boolean }) {
  return (
    <div className="banner banner-err" role="alert">
      <div>{stale ? `Showing the last data received. ${PRODUCT_NAME} is not responding; retrying automatically.` : "This panel could not load. Retrying automatically."}
        <details><summary>Details</summary>{error}</details></div>
      {onRetry && <button className="btn ghost small" onClick={onRetry}>Retry now</button>}
    </div>
  );
}

/** Wraps one async source: skeleton while first loading, banner on error, empty state, else the content. */
export function Resource<T>({ res, empty, children, rows }: {
  res: Async<T>; empty?: (d: T) => boolean; children: (d: T) => ReactNode; rows?: number;
}) {
  if (res.loading && res.data === null) return <Skeleton rows={rows} />;
  return (
    <>
      {res.error && <ErrorBanner error={res.error} onRetry={res.reload} stale={res.stale} />}
      {res.data !== null && !(empty?.(res.data)) && children(res.data)}
      {res.data !== null && empty?.(res.data) && <EmptyState title="Nothing here yet" />}
    </>
  );
}

/** Honest data-origin label: "FIXTURE" and "STUB" mean the rows are not live. */
export function SourceBadge({ kind, note }: { kind: "live" | "fixture" | "stub" | "unavailable"; note?: string }) {
  const text = { live: "Live data", fixture: "Sample fixture, not live", stub: "Stub: backend pending", unavailable: "Not connected" }[kind];
  return <span className={`source source-${kind}`} title={note}>{text}</span>;
}
