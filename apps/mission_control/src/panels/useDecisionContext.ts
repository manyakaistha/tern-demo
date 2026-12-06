import { useEffect, useState } from "react";
import { api } from "../api";
import type { Dag } from "../types";
type DecisionContext = {
  names: Record<string, string>;
  forecasts: Record<string, { date: string; award: string; need: string }>;
  loading: boolean;
};

export function useDecisionContext(
  jobId: string,
  dag?: Dag | null,
): DecisionContext {
  const [value, setValue] = useState<{
    key: string;
    names: Record<string, string>;
    forecasts: Record<string, { date: string; award: string; need: string }>;
  } | null>(null);
  const nodes =
    dag?.nodes.filter(
      (n) =>
        (n.node_id === "directory" || n.node_type === "procurement.forecast") &&
        n.status === "SUCCEEDED" &&
        n.output_ref,
    ) ?? [];
  const key = `${jobId}:${nodes.map((n) => `${n.node_id}:${n.output_ref}`).join("|")}`;
  useEffect(() => {
    let active = true;
    const wanted = nodes;
    void Promise.allSettled(
      wanted.map((n) =>
        api.node(jobId, n.node_id).then((detail) => ({ expected: n, detail })),
      ),
    ).then((results) => {
      if (!active) return;
      const names: Record<string, string> = {};
      const forecasts: Record<
        string,
        { date: string; award: string; need: string }
      > = {};
      for (const result of results) {
        if (result.status !== "fulfilled") continue;
        const { expected, detail } = result.value;
        if (detail.node.output_ref !== expected.output_ref) continue;
        if (expected.node_id === "directory") {
          const output = detail.output as {
            result?: { vendors?: { vendor_id: string; legal_name: string }[] };
          };
          for (const vendor of output?.result?.vendors ?? []) {
            if (
              typeof vendor.vendor_id === "string" &&
              typeof vendor.legal_name === "string"
            )
              names[vendor.vendor_id] = vendor.legal_name;
          }
        } else {
          const output = detail.output as {
            vendor_id?: string;
            award_date?: string;
            need_date?: string;
            schedule?: { dates?: { P80?: string } };
          };
          if (
            output?.vendor_id &&
            output.schedule?.dates?.P80 &&
            output.award_date &&
            output.need_date
          )
            forecasts[output.vendor_id] = {
              date: output.schedule.dates.P80,
              award: output.award_date,
              need: output.need_date,
            };
        }
      }
      setValue({ key, names, forecasts });
    });
    return () => {
      active = false;
    };
    // The key includes the job and every current output hash; stale or replaced outputs are excluded immediately.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return value?.key === key
    ? { ...value, loading: false }
    : { names: {}, forecasts: {}, loading: true };
}
