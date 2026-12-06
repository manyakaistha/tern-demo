import { useCallback, useEffect, useRef, useState } from "react";
import { api, openSse } from "../api";
import type { ActivityJob, ActivitySnapshot } from "./types";

interface State {
  jobs: ActivityJob[];
  loaded: boolean;
  error: string | null;
  live: boolean;
}

/**
 * Live view of /api/activity. One snapshot to start, then the SSE stream pushes whole-job updates as events land.
 * If the stream is down it polls, so the page still moves. The clock is the server's (offset measured on every
 * message), so elapsed timers do not drift when the browser clock is wrong.
 */
export function useActivity() {
  const [state, setState] = useState<State>({ jobs: [], loaded: false, error: null, live: false });
  const offset = useRef(0); // server time minus browser time, ms
  const alive = useRef(true);

  const sync = useCallback((now: string) => {
    const server = Date.parse(now);
    if (!Number.isNaN(server)) offset.current = server - Date.now();
  }, []);

  const apply = useCallback((snap: ActivitySnapshot) => {
    sync(snap.now);
    setState((s) => ({ ...s, jobs: snap.jobs, loaded: true, error: null }));
  }, [sync]);

  const reload = useCallback(() => {
    api.activity().then(
      (snap) => alive.current && apply(snap),
      (e: unknown) => alive.current && setState((s) => ({ ...s, loaded: true, error: e instanceof Error ? e.message : String(e) })),
    );
  }, [apply]);

  useEffect(() => {
    alive.current = true;
    reload();
    const stop = openSse(
      "/api/activity/stream",
      (m) => {
        if (!alive.current) return;
        if (m.event === "hello") apply(m.data as ActivitySnapshot);
        else if (m.event === "job") {
          const { now, job } = m.data as { now: string; job: ActivityJob };
          sync(now);
          setState((s) => {
            const at = s.jobs.findIndex((j) => j.job_id === job.job_id);
            const jobs = at < 0 ? [job, ...s.jobs] : s.jobs.map((j, i) => (i === at ? job : j));
            return { ...s, jobs, loaded: true, error: null };
          });
        }
      },
      (live) => alive.current && setState((s) => ({ ...s, live })),
    );
    return () => {
      alive.current = false;
      stop();
    };
  }, [apply, reload, sync]);

  // The stream is the fast path; this keeps the page honest when it cannot connect.
  useEffect(() => {
    if (state.live) return;
    const t = window.setInterval(reload, 5000);
    return () => window.clearInterval(t);
  }, [state.live, reload]);

  const serverOffset = useCallback(() => offset.current, []);
  return { ...state, reload, serverOffset };
}

/** Wall-clock ms in server time, re-rendered every second while `active`. */
export function useServerClock(offset: () => number, active: boolean): number {
  const [now, setNow] = useState(() => Date.now() + offset());
  useEffect(() => {
    setNow(Date.now() + offset());
    if (!active) return;
    const t = window.setInterval(() => setNow(Date.now() + offset()), 1000);
    return () => window.clearInterval(t);
  }, [active, offset]);
  return now;
}
