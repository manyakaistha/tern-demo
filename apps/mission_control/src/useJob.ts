import { useCallback, useEffect, useRef, useState } from "react";
import { api, openStream } from "./api";
import type {
  Citation,
  Dag,
  Economics,
  EventRow,
  LedgerEntry,
  NodeStatus,
  Span,
  Ticket,
} from "./types";

export interface JobData {
  dag: Dag | null;
  tickets: Ticket[];
  ledger: LedgerEntry[];
  citations: Citation[];
  events: EventRow[];
  spans: Span[];
  economics: Economics | null;
  live: boolean;
  error: string | null;
  warnings: string[];
  updatedAt: string | null;
  refresh: () => void;
}

const EMPTY: Omit<
  JobData,
  "live" | "error" | "refresh" | "warnings" | "updatedAt"
> = {
  dag: null,
  tickets: [],
  ledger: [],
  citations: [],
  events: [],
  spans: [],
  economics: null,
};

/** Loads every panel's data for one job, then keeps it live from the job's SSE stream. */
export function useJob(jobId: string | null, onJobChange: () => void): JobData {
  const [data, setData] = useState(EMPTY);
  const [loadedJob, setLoadedJob] = useState<string | null>(null);
  const latestLoad = useRef(0);
  const [live, setLive] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const current = useRef<string | null>(null);

  const load = useCallback(async (id: string) => {
    const generation = ++latestLoad.current;
    try {
      const [dag, tickets, ledger, citations, events, tel] =
        await Promise.allSettled([
          api.dag(id),
          api.hitl(id),
          api.ledger(id),
          api.citations(id),
          api.events(id),
          api.telemetry(id),
        ]);
      if (current.current !== id || generation !== latestLoad.current) return;
      if (dag.status === "rejected" || tickets.status === "rejected")
        throw new Error(
          "The workflow or current approval requests could not be refreshed.",
        );
      setData((previous) => ({
        dag: dag.value,
        tickets: tickets.value,
        ledger: ledger.status === "fulfilled" ? ledger.value : previous.ledger,
        citations:
          citations.status === "fulfilled"
            ? citations.value
            : previous.citations,
        events: events.status === "fulfilled" ? events.value : previous.events,
        spans: tel.status === "fulfilled" ? tel.value.spans : previous.spans,
        economics:
          tel.status === "fulfilled" ? tel.value.economics : previous.economics,
      }));
      setWarnings(
        [
          [ledger, "action history"],
          [citations, "evidence"],
          [events, "activity"],
          [tel, "usage"],
        ]
          .filter(
            ([result]) =>
              typeof result !== "string" && result.status === "rejected",
          )
          .map(([, name]) => name as string),
      );
      setUpdatedAt(new Date().toISOString());
      setLoadedJob(id);
      setError(null);
    } catch (e) {
      if (current.current === id && generation === latestLoad.current)
        setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  const refresh = useCallback(() => {
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      if (current.current) void load(current.current);
    }, 200);
  }, [load]);

  useEffect(() => {
    current.current = jobId;
    setData(EMPTY);
    setLoadedJob(null);
    setWarnings([]);
    setUpdatedAt(null);
    setError(null);
    setLive(false);
    if (!jobId) return;
    void load(jobId);
    const close = openStream(
      jobId,
      (m) => {
        if (m.event === "hello") {
          refresh();
        } else if (m.event === "event_log") {
          const ev = m.data as EventRow;
          setData((d) =>
            d.events.some((x) => x.seq === ev.seq)
              ? d
              : { ...d, events: [...d.events, ev] },
          );
          refresh();
          onJobChange();
        } else if (m.event === "node_status") {
          const { nodes } = m.data as { nodes: Record<string, NodeStatus> };
          setData((d) =>
            d.dag
              ? {
                  ...d,
                  dag: {
                    ...d.dag,
                    nodes: d.dag.nodes.map((n) => ({
                      ...n,
                      status: nodes[n.node_id] ?? n.status,
                    })),
                  },
                }
              : d,
          );
          refresh();
        } else if (m.event === "job") {
          onJobChange();
        }
      },
      setLive,
    );
    return () => {
      current.current = null;
      latestLoad.current++;
      close();
      window.clearTimeout(timer.current);
    };
  }, [jobId, load, refresh, onJobChange]);

  const matching = loadedJob === jobId;
  return {
    ...(matching ? data : EMPTY),
    warnings: matching ? warnings : [],
    updatedAt: matching ? updatedAt : null,
    live: matching && live,
    error: current.current === jobId ? error : null,
    refresh,
  };
}
