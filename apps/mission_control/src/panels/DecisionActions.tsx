import { PRODUCT_NAME } from "../brand";
import { useState } from "react";
import type { Ticket } from "../types";
import type { ApprovalPacket } from "../workspaceTypes";
import { decisionLabels, isDraftRequest } from "./decisionModel";
import { Icon } from "../shell/Icon";
import { draftApprovalConsequence } from "../ui";

export type PendingDecision = {
  ticket: Ticket;
  decision: "approve" | "reject" | "edit";
  option_id?: string;
  constraint_patch?: Record<string, unknown>;
  label?: string;
  consequence?: string;
};
const fields: Record<
  string,
  { label: string; type: "text" | "date" | "number" | "list" }
> = {
  planned_award_date: { label: "Planned award date", type: "date" },
  required_on_site_date: { label: "Required on-site date", type: "date" },
  order_by_date: { label: "Order-by date", type: "date" },
  budget_cap_usd: { label: "Project budget cap (USD)", type: "number" },
  objective: { label: "What needs to be done?", type: "text" },
  package_id: { label: "Package identifier", type: "text" },
  spec_section: { label: "Specification section", type: "text" },
  vendor_pool: {
    label: "Supplier identifiers, separated by commas",
    type: "list",
  },
};

export function DecisionActions({
  ticket,
  packet,
  disabled,
  onPropose,
}: {
  ticket: Ticket;
  packet?: ApprovalPacket;
  disabled: boolean;
  onPropose: (decision: PendingDecision) => void;
}) {
  const [choice, setChoice] = useState("");
  const [value, setValue] = useState("");
  const [patchField, setPatchField] = useState("required_on_site_date");
  const [patchValue, setPatchValue] = useState("");
  const intake = ticket.node_id.startsWith("intake:");
  const inputField = intake
    ? ticket.node_id.slice(7)
    : ticket.node_id === "project_context" &&
        ticket.trigger_type === "MISSING_DATA"
      ? "planned_award_date"
      : null;
  const definition = inputField
    ? (fields[inputField] ?? {
        label: inputField.replaceAll("_", " "),
        type: "text" as const,
      })
    : null;
  const choices = ticket.options.filter(
    (option) =>
      !["approve", "reject", "ack", "edit", "provide"].includes(
        option.option_id ?? option.id ?? "",
      ),
  );
  const labels = decisionLabels(ticket, packet);
  const pick = choices.find(
    (option) => (option.option_id ?? option.id) === choice,
  );
  const infeasible = Boolean(
    (ticket.proposed_diff as { infeasible?: unknown } | null)?.infeasible,
  );
  const parseValue = (raw: string, type: string) =>
    type === "number"
      ? Number(raw)
      : type === "list"
        ? raw
            .split(",")
            .map((v) => v.trim())
            .filter(Boolean)
        : raw.trim();
  return (
    <div className="decision-controls">
      {definition && inputField ? (
        <form
          className="information-form"
          onSubmit={(event) => {
            event.preventDefault();
            onPropose({
              ticket,
              decision: "edit",
              constraint_patch: {
                [inputField]: parseValue(value, definition.type),
              },
              label: "Save information and recheck",
              consequence:
                `${PRODUCT_NAME} saves this value and rechecks the job. It does not approve the previous proposal.`,
            });
          }}
        >
          <h4>Information {PRODUCT_NAME} needs</h4>
          <label className="field">
            <span>{definition.label}</span>
            <input
              required
              className="glass-field"
              type={definition.type === "list" ? "text" : definition.type}
              min={definition.type === "number" ? "0" : undefined}
              value={value}
              onChange={(e) => setValue(e.target.value)}
            />
          </label>
          <button className="btn primary" disabled={disabled || !value.trim()}>
            Review information
            <Icon name="arrow" />
          </button>
        </form>
      ) : choices.length > 0 ? (
        <fieldset className="decision-options">
          <legend>Choose how {PRODUCT_NAME} should proceed</legend>
          {choices.map((option) => (
            <label key={option.option_id ?? option.id}>
              <input
                type="radio"
                name={`option-${ticket.hitl_id}`}
                value={option.option_id ?? option.id}
                checked={choice === (option.option_id ?? option.id)}
                onChange={(e) => setChoice(e.target.value)}
              />
              <span>
                <strong>{option.label}</strong>
                <small>{option.effect}</small>
              </span>
            </label>
          ))}
          <button
            className="btn primary"
            disabled={disabled || !pick}
            onClick={() =>
              pick &&
              onPropose({
                ticket,
                decision: "approve",
                option_id: choice,
                label: pick.label,
                consequence: pick.effect,
              })
            }
          >
            Review selected option
            <Icon name="arrow" />
          </button>
        </fieldset>
      ) : null}
      <div className="row decision-actions">
        <span>
          <Icon name="inbox" />
          {isDraftRequest(packet)
            ? draftApprovalConsequence
            : labels.consequence}
        </span>
        {!definition && !choices.length && (
          <button
            className="btn primary"
            disabled={disabled}
            onClick={() => onPropose({ ticket, decision: "approve" })}
          >
            {labels.approve}
          </button>
        )}
        <button
          className="btn"
          disabled={disabled}
          onClick={() => onPropose({ ticket, decision: "reject" })}
        >
          {labels.decline}
        </button>
      </div>
      {infeasible && (
        <details className="constraint-change">
          <summary>Change a constraint and ask {PRODUCT_NAME} to recheck</summary>
          <p>
            A changed constraint creates a new review. It does not authorize the
            current action.
          </p>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              onPropose({
                ticket,
                decision: "edit",
                constraint_patch: {
                  [patchField]: parseValue(patchValue, fields[patchField].type),
                },
                label: "Change constraint and recheck",
                consequence:
                  `${PRODUCT_NAME} saves the changed constraint and recomputes affected work. Any new action needs its own current approval.`,
              });
            }}
          >
            <label className="field">
              <span>Constraint</span>
              <select
                className="glass-field"
                value={patchField}
                onChange={(e) => {
                  setPatchField(e.target.value);
                  setPatchValue("");
                }}
              >
                {[
                  "required_on_site_date",
                  "planned_award_date",
                  "order_by_date",
                  "budget_cap_usd",
                ].map((field) => (
                  <option key={field} value={field}>
                    {fields[field].label}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>New value</span>
              <input
                className="glass-field"
                type={fields[patchField].type}
                required
                min={fields[patchField].type === "number" ? "0" : undefined}
                value={patchValue}
                onChange={(e) => setPatchValue(e.target.value)}
              />
            </label>
            <button className="btn" disabled={disabled || !patchValue}>
              Review change
            </button>
          </form>
        </details>
      )}
    </div>
  );
}
