import { useEffect, useId, useRef, useState } from "react";
import { PRODUCT_NAME } from "../brand";
import { Icon } from "../shell/Icon";
import { Panel } from "../ui";
import { saveAutonomy, useAutonomy } from "./autonomy";

export function Switch({ checked, onChange, label, describedBy, disabled }: {
  checked: boolean; onChange: (next: boolean) => void; label: string; describedBy?: string; disabled?: boolean;
}) {
  return (
    <button
      type="button" role="switch" aria-checked={checked} aria-label={label} aria-describedby={describedBy}
      className="switch" disabled={disabled} onClick={() => onChange(!checked)}
    >
      <span className="switch-knob" />
    </button>
  );
}

const model = (name: string | null | undefined) => name ?? "the default model";
/** Name both models only when both are configured and differ; otherwise do not render a self-referential "X becomes X". */
const distinctModels = (standard: string | null | undefined, larger: string | null | undefined) =>
  !!standard && !!larger && standard !== larger;

function ConfirmDialog({ open, onClose, onConfirm, busy, error, standard, unrestricted }: {
  open: boolean; onClose: () => void; onConfirm: () => void; busy: boolean; error: string | null;
  standard: string | null | undefined; unrestricted: string | null | undefined;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);
  return (
    <dialog
      ref={ref} className="conn-dialog unrestricted-dialog" aria-labelledby={titleId}
      onCancel={(e) => { if (busy) e.preventDefault(); else onClose(); }}
      onClose={() => { if (open && !busy) onClose(); }}
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
    >
      {open && (
        <form method="dialog" onSubmit={(e) => { e.preventDefault(); if (!busy) onConfirm(); }}>
          <header>
            <span className="unrestricted-icon" aria-hidden="true"><Icon name="warning" /></span>
            <h2 id={titleId}>Turn on Unrestricted mode</h2>
          </header>
          <ul className="unrestricted-points">
            <li>{PRODUCT_NAME} will <strong>stop asking for approvals</strong> and do what it judges right, including sending messages and starting jobs.</li>
            <li><strong>This increases API usage.</strong> {distinctModels(standard, unrestricted)
              ? <>A larger model ({model(unrestricted)} instead of {model(standard)}) is used so it reasons better.</>
              : <>A larger model than the default (model not configured in this run) is used so it reasons better.</>}</li>
            <li>Every automatic decision is recorded as made by Unrestricted mode, so you can review it later.</li>
          </ul>
          {error && <div className="banner banner-err" role="alert">{error}</div>}
          <footer>
            <button type="button" className="btn" onClick={onClose} disabled={busy}>Keep asking me</button>
            <button type="submit" className="btn primary warm" disabled={busy} aria-busy={busy} autoFocus>
              {busy ? "Turning on…" : "Turn on Unrestricted mode"}
            </button>
          </footer>
        </form>
      )}
    </dialog>
  );
}

export function UnrestrictedMode() {
  const { autonomy, unrestricted, error: loadError, loaded } = useAutonomy();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const hintId = useId();
  const standard = autonomy?.models.standard, larger = autonomy?.models.unrestricted;

  const apply = async (next: boolean, acknowledge = false) => {
    setBusy(true); setError(null);
    try { await saveAutonomy(next, acknowledge); setConfirming(false); } catch (e) { setError(e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  };
  const toggle = (next: boolean) => {
    if (next) { setError(null); setConfirming(true); } else void apply(false);
  };

  return (
    <div className="stack">
      <Panel title="Mode">
        <div className={`unrestricted-status${unrestricted ? " on" : ""}`}>
          <span className="unrestricted-icon" aria-hidden="true"><Icon name="bolt" /></span>
          <div>
            <strong id={hintId}>Unrestricted mode is {!loaded ? "loading…" : unrestricted ? "on" : "off"}</strong>
            <small>
              {unrestricted
                ? `${PRODUCT_NAME} acts on its own judgement and does not ask for approvals.${autonomy?.updated_by ? ` Turned on by ${autonomy.updated_by}.` : ""}`
                : `${PRODUCT_NAME} asks before anything that sends, spends or changes something outside.`}
            </small>
          </div>
          <Switch checked={unrestricted} onChange={toggle} label="Unrestricted mode" describedBy={hintId} disabled={!autonomy || busy} />
        </div>
        {!confirming && error && <div className="banner banner-err" role="alert">{unrestricted ? `Could not turn off Unrestricted mode. ${error}` : error}</div>}
        {loadError && <div className="banner banner-err" role="alert">Could not read the current setting. {loadError}</div>}
      </Panel>
      <Panel title="What changes">
        <div className="unrestricted-warning">
          <Icon name="warning" />
          <p><strong>This increases API usage.</strong> Unrestricted mode uses a larger model so the agent reasons better
            {autonomy && distinctModels(standard, larger)
              ? <>: <span className="mono">{model(standard)}</span> becomes <span className="mono">{model(larger)}</span></>
              : " (a larger model than the default; model not configured in this run)"}. Each reply costs more than in the default mode; a per-reply figure has not been measured.</p>
        </div>
        <ul className="unrestricted-list">
          <li>{PRODUCT_NAME} does not ask for approvals. It approves, answers, starts jobs and calls connected apps (including write actions) on its own judgement.</li>
          <li>Open decisions about risky or conflicting items are approved automatically and marked as made by Unrestricted mode.</li>
          <li><strong>Still needs a person:</strong> missing information. {PRODUCT_NAME} cannot guess a value only you know.</li>
          <li><strong>The kill switch still works.</strong> A stopped job stays stopped and is never approved afterwards.</li>
          <li>Turn it off at any time. It takes effect immediately.</li>
        </ul>
      </Panel>
      <ConfirmDialog open={confirming} onClose={() => setConfirming(false)} onConfirm={() => void apply(true, true)} busy={busy} error={confirming ? error : null} standard={standard} unrestricted={larger} />
    </div>
  );
}

/** Small amber pill shown in the topbar and the chat drawer while Unrestricted mode is on. */
export function UnrestrictedBadge({ onClick, className = "" }: { onClick?: () => void; className?: string }) {
  const { unrestricted } = useAutonomy();
  if (!unrestricted) return null;
  const body = <><Icon name="bolt" />Unrestricted</>;
  return onClick
    ? <button type="button" className={`unrestricted-pill ${className}`} onClick={onClick} title="Unrestricted mode is on. Click to review." aria-label="Unrestricted mode is on. Open settings.">{body}</button>
    : <span className={`unrestricted-pill ${className}`} title="Unrestricted mode is on">{body}</span>;
}
