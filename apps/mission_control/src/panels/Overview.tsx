import { PRODUCT_NAME } from "../brand";
import { useEffect, useState } from "react";
import { api } from "../api";
import type { Job } from "../types";
import type { JobData } from "../useJob";
import { humanize, money, StatusPill, workspaceDate, WorkspaceText, workspaceTime } from "../ui";
import { Icon } from "../shell/Icon";
import { useDecisionContext } from "./useDecisionContext";

type Recommendation = {
  recommended_vendor?: string | null;
  recommended_total_usd?: number | null;
  recommended_rev?: string | null;
  recommended_price_usd?: number | null;
  owner_adders_usd?: number | null;
  dates?: {
    need_date?: string;
    forecast_basis?: string;
    order_by_sensitivity?: Record<
      string,
      { p80_at_planned_award?: string | null }
    >;
  };
};
export function Overview({
  job,
  data,
  offline,
}: {
  job: Job;
  data: JobData;
  offline: boolean;
}) {
  const context = useDecisionContext(job.job_id, data.dag);
  const recommendation = data.dag?.nodes.find(
    (n) => n.node_type === "decide.recommend",
  );
  const ref =
    recommendation?.status === "SUCCEEDED" ? recommendation.output_ref : null;
  const [output, setOutput] = useState<{
    ref: string;
    value: Recommendation;
  } | null>(null);
  useEffect(() => {
    if (!recommendation || !ref) return;
    let active = true;
    api
      .node(job.job_id, recommendation.node_id)
      .then((detail) => {
        if (active && detail.node.output_ref === ref)
          setOutput({ ref, value: detail.output as Recommendation });
      })
      .catch(() => {
        if (active) setOutput(null);
      });
    return () => {
      active = false;
    };
  }, [job.job_id, recommendation?.node_id, ref]);
  const current = output?.ref === ref ? output.value : null;
  const vendor = current?.recommended_vendor;
  const forecast = data.dag?.nodes.find(
    (n) =>
      n.node_type === "procurement.forecast" &&
      n.node_id.endsWith(`:${vendor}`),
  );
  const forecastKey =
    forecast?.status === "SUCCEEDED" && forecast.output_ref && vendor
      ? `${job.job_id}:${vendor}:${forecast.output_ref}`
      : null;
  const [forecastValue, setForecastValue] = useState<{
    key: string;
    p80: string;
  } | null>(null);
  useEffect(() => {
    if (!forecastKey || !forecast || !vendor) return;
    let active = true;
    api
      .node(job.job_id, forecast.node_id)
      .then((detail) => {
        const value = detail.output as {
          vendor_id?: string;
          schedule?: { dates?: { P80?: string } };
        };
        if (
          active &&
          detail.node.output_ref === forecast.output_ref &&
          value.vendor_id === vendor &&
          value.schedule?.dates?.P80
        )
          setForecastValue({ key: forecastKey, p80: value.schedule.dates.P80 });
      })
      .catch(() => {
        if (active) setForecastValue(null);
      });
    return () => {
      active = false;
    };
  }, [
    job.job_id,
    forecastKey,
    forecast?.node_id,
    forecast?.output_ref,
    vendor,
  ]);
  const p80 =
    (vendor
      ? current?.dates?.order_by_sensitivity?.[vendor]?.p80_at_planned_award
      : null) ??
    (forecastValue?.key === forecastKey ? forecastValue?.p80 : null);
  const need = current?.dates?.need_date;
  const validDate = (value: string | null | undefined): value is string =>
    Boolean(
      value &&
      /^\d{4}-\d{2}-\d{2}$/.test(value) &&
      !Number.isNaN(Date.parse(value)),
    );
  const hasForecast = validDate(p80) && validDate(need);
  const active = data.tickets.filter(
    (t) => t.actionable && t.status === "OPEN",
  );
  const stale = Boolean(data.dag?.nodes.some((n) => n.status === "STALE"));
  const revision = data.events
    .filter((ev) => ev.event_type === "ARTIFACT_SUPERSEDED")
    .at(-1);
  const procurement = job.job_type === "procure_package";
  const showOverviewStatus =
    offline ||
    !["SUCCEEDED", "WAITING_HUMAN", "RUNNING", "WAITING_EXTERNAL"].includes(
      job.status,
    );
  return (
    <section className="job-overview" aria-label="Job summary">
      <dl className="property-list">
        {showOverviewStatus && (
          <div>
            <dt>Status</dt>
            <dd>
              <StatusPill status={job.status} />
              {offline && <span className="muted">Live updates unavailable</span>}
            </dd>
          </div>
        )}
        <div>
          <dt>Workflow</dt>
          <dd>{humanize(job.job_type ?? "general")}</dd>
        </div>
        {procurement && (
          <>
            <div>
              <dt>Recommended vendor</dt>
              <dd>
                {(vendor ? <WorkspaceText text={context.names[vendor] ?? "Selected supplier"} /> : null) ??
                  (current
                    ? "No eligible vendor"
                    : stale
                      ? "Rechecking evidence…"
                      : "Pending recommendation")}
                {current?.recommended_rev && (
                  <span className="property-tag">
                    Revision {current.recommended_rev}
                  </span>
                )}
              </dd>
            </div>
            <div>
              <dt>Vendor quoted price</dt>
              <dd className="num">{money(current?.recommended_price_usd)}</dd>
            </div>
            <div>
              <dt>Owner’s extra costs</dt>
              <dd className="num">{money(current?.owner_adders_usd)}</dd>
            </div>
            <div>
              <dt>Total for comparison</dt>
              <dd className="num">
                {money(current?.recommended_total_usd)}
                <span className="muted">
                  Quote plus owner’s extra costs
                </span>
              </dd>
            </div>
            <div>
              <dt>Planned delivery date</dt>
              <dd>
                {hasForecast ? (
                  <>
                    <span className={p80! <= need! ? "ok" : "error"}>
                      {workspaceDate(p80!)}
                      {p80! <= need!
                        ? " · Within need date"
                        : " · After need date"}
                    </span>
                    <span className="muted">
                      Needed {workspaceDate(need!)} · Basis:{" "}
                      {humanize(
                        current?.dates?.forecast_basis ?? "planned award date",
                      )}
                    </span>
                  </>
                ) : (
                  <span className="muted">
                    {current
                      ? "Forecast unavailable in the current evidence"
                      : "Waiting for verified forecast"}
                  </span>
                )}
              </dd>
            </div>
          </>
        )}
        <div>
          <dt>Last updated</dt>
          <dd>{workspaceTime(job.updated_at)}</dd>
        </div>
      </dl>
      {revision && (
        <div className="revision-notice" role="status">
          <Icon name="clock" />
          <span>
            Updated evidence received.{" "}
            {stale
              ? `${PRODUCT_NAME} is rechecking affected steps.`
              : "The current recommendation reflects the latest processed evidence."}{" "}
            Superseded approvals cannot be reused.
          </span>
        </div>
      )}
      {active.length > 0 && (
        <details className="overview-request">
          <summary>Needs your decision</summary>
          <details><summary>Details</summary><p>{active[0].question}</p></details>
        </details>
      )}
    </section>
  );
}
