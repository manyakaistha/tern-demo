import { PRODUCT_NAME } from "../brand";
import type { Ticket } from "../types";
import { money, workspaceDate } from "../ui";
import type { ApprovalPacket } from "../workspaceTypes";

export type VendorVerdict = {
  vendor_id: string;
  rev: string | null;
  eligible: boolean;
  leveled_total: number | null;
  reasons: string[];
  flags: string[];
};
export type AwardFacts = {
  recommended_vendor: string;
  recommended_rev?: string;
  recommended_price_usd: number;
  recommended_total_usd?: number;
  owner_adders_usd?: number;
  owner_adders?: { scope_item: string; amount: number; reason: string }[];
  verdicts?: VendorVerdict[];
  cheapest_leveled_vendor?: string | null;
  premium_vs_cheapest_usd?: number | null;
  flags?: string[];
  dates?: {
    need_date?: string;
    planned_award_date?: string;
    as_of?: string;
    order_by_date?: string | null;
  };
  recommended_terms?: {
    lead_time?: {
      raw?: string;
      ship_date?: string | null;
      approval_deadline?: string | null;
    };
    scope_not_in_quote?: string[];
  };
};

export function isDraftRequest(packet?: ApprovalPacket) {
  return (
    packet?.effects.length === 1 &&
    packet.effects[0].action === "create_po_draft" &&
    packet.effects[0].mode === "DRAFT"
  );
}

/** Business context must belong to the same saved request as the exact effect shown for approval. */
export function awardFacts(
  ticket: Ticket,
  packet?: ApprovalPacket,
): AwardFacts | null {
  if (
    !isDraftRequest(packet) ||
    packet?.decision_nonce !== ticket.decision_nonce
  )
    return null;
  const value = ticket.proposed_diff as Partial<AwardFacts> | null;
  const effect = packet.effects[0];
  if (
    !value ||
    typeof value !== "object" ||
    typeof value.recommended_vendor !== "string" ||
    typeof value.recommended_price_usd !== "number" ||
    value.recommended_vendor !== (effect.vendor_id ?? effect.args?.vendor_id) ||
    value.recommended_price_usd !==
      (effect.amount_usd ?? effect.args?.amount_usd)
  )
    return null;
  return value as AwardFacts;
}

export const dateLabel = workspaceDate;

export function reasonLabel(reason: string): string {
  const [code, detail] = reason.split(":");
  if (code === "p80_late")
    return `Delivery forecast is after the required date (${dateLabel(detail?.split(">")[0])})`;
  if (code === "critical_non_compliance")
    return `Does not meet requirement ${detail ?? "in the specification"}`;
  if (code === "unverifiable")
    return `Requirement ${detail ?? "check"} could not be verified`;
  if (code === "over_cap") return "Comparison cost exceeds the budget cap";
  if (code === "excluded" && detail === "NO_BID") return "No bid submitted";
  if (code === "excluded")
    return `Excluded: ${detail?.replaceAll("_", " ").toLowerCase() ?? "see source record"}`;
  if (code === "quote_expires_before_award")
    return `Quote expires ${dateLabel(detail?.split("<")[0])}, before the planned award`;
  if (code === "quote_validity_unknown")
    return "Quote validity date could not be confirmed";
  if (code === "order_by_expired") return "The order-by deadline has passed";
  if (code === "no_compliance_result")
    return "Specification review is unavailable";
  if (code === "no_schedule_result") return "Delivery forecast is unavailable";
  return reason.replaceAll("_", " ");
}

export function decisionLabels(ticket: Ticket, packet?: ApprovalPacket) {
  if (isDraftRequest(packet))
    return {
      approve: "Approve draft",
      decline: "Decline request",
      consequence: "Create an unissued draft. No supplier notification.",
      reject: "Stop this award. No draft is created.",
    };
  const approve = ticket.options.find((o) =>
    ["approve", "ack"].includes(o.option_id ?? o.id ?? ""),
  );
  const decline = ticket.options.find(
    (o) => (o.option_id ?? o.id) === "reject",
  );
  return {
    approve:
      approve?.label === "Acknowledge"
        ? "Acknowledge and continue"
        : (approve?.option_id ?? approve?.id) === "ack"
          ? (approve?.label ?? "Acknowledge request")
          : "Approve request",
    decline: decline?.label === "Stop" ? "Stop this work" : "Decline request",
    consequence:
      packet?.source === "elicitation"
        ? "Your answer is recorded and returned to the connected tool."
        : (approve?.effect ??
          (packet?.effects.length
            ? `${PRODUCT_NAME} can proceed with the exact actions below.`
            : `${PRODUCT_NAME} records your decision; no external action is authorized by this request.`)),
    reject:
      decline?.effect ??
      `${PRODUCT_NAME} records that you declined. This action will not receive approval.`,
  };
}

/**
 * Plain-language reason a quote was excluded or flagged, from the recommend node's own reason codes.
 * Numbers and dates come from the code itself (for example `over_cap:total>cap`), never from elsewhere.
 */
export function quoteReason(reason: string): string {
  const [code, detail = ""] = reason.split(":");
  if (code === "p80_late") {
    const [forecast, need] = detail.split(">");
    return `Missed the delivery date: planned delivery ${dateLabel(forecast)}, needed by ${dateLabel(need)}`;
  }
  if (code === "over_cap") {
    const [total, cap] = detail.split(">").map(Number);
    return Number.isFinite(total) && Number.isFinite(cap)
      ? `Over the budget cap: ${money(total)} against a ${money(cap)} cap`
      : "Over the budget cap";
  }
  if (code === "quote_expires_before_award")
    return `Quote expired: valid until ${dateLabel(detail.split("<")[0])}, before the planned award`;
  if (code === "quote_validity_unknown") return "Quote validity date could not be confirmed";
  if (code === "excluded" && detail === "NO_BID") return "No bid submitted";
  return reasonLabel(reason);
}

export type QuoteComparison = {
  rows: (VendorVerdict & { recommended: boolean })[];
  /** Next-best eligible quote after the recommended one, when there is one. */
  runnerUp: VendorVerdict | null;
  excluded: VendorVerdict[];
};

/** Orders the backend verdicts recommended first, other eligible quotes by total, excluded quotes last. */
export function compareQuotes(facts: AwardFacts, vendor: string | undefined): QuoteComparison {
  const verdicts = facts.verdicts ?? [];
  const rows = verdicts
    .map((v) => ({ ...v, recommended: v.vendor_id === vendor }))
    .sort(
      (a, b) =>
        Number(b.recommended) - Number(a.recommended) ||
        Number(b.eligible) - Number(a.eligible) ||
        (a.leveled_total ?? Infinity) - (b.leveled_total ?? Infinity),
    );
  const others = rows.filter((r) => !r.recommended);
  return {
    rows,
    runnerUp: others.find((r) => r.eligible && r.leveled_total != null) ?? null,
    excluded: others.filter((r) => !r.eligible),
  };
}
