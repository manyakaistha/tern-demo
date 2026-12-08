import { useCallback, useEffect, useRef, useState } from "react";
import { DEMO_DISCLAIMER, Json } from "../ui";
import { demo } from "../api";
import type { DemoAction, DemoStatus, DemoStep } from "../api";

const SEEN_KEY = "tern-demo-intro-seen";
const STATE_LABEL: Record<DemoStep["state"], string> = {
  ready: "Ready to send",
  running: "Sending…",
  done: "Sent",
  blocked: "Waiting for an earlier step",
};
const STATE_CLASS: Record<DemoStep["state"], string> = {
  ready: "st-READY",
  running: "st-RUNNING",
  done: "st-SUCCEEDED",
  blocked: "",
};

function waitingFor(step: DemoStep): string | null {
  const result = step.last?.result as Record<string, unknown> | undefined;
  if (!result) return null;
  if (typeof result.waiting_for === "string") return `Now waiting for you: ${result.waiting_for}`;
  if (typeof result.status === "string") {
    const open = Array.isArray(result.open_approvals) ? result.open_approvals.join(", ") : "";
    return `Tern replied: ${result.status.replaceAll("_", " ").toLowerCase()}${open ? ` (open: ${open})` : ""}`;
  }
  return null;
}

/** Demo controls (issue #16). With the Amber script (hosted demo) it lists Amber's predecided inputs for the visitor to
 *  send one at a time. Renders nothing while GET /demo/status is unreachable. */
export function DemoControls({ onActed }: { onActed: () => void }) {
  const [status, setStatus] = useState<DemoStatus | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [last, setLast] = useState<{ action: string; ok: boolean; body: unknown } | null>(null);

  const poll = useCallback(() => {
    void demo.status().then(setStatus);
  }, []);
  useEffect(() => {
    poll();
    const t = window.setInterval(poll, 4000);
    return () => window.clearInterval(t);
  }, [poll]);

  const script = status?.mode === "script" ? status.script ?? [] : null;
  // First visit to a fresh hosted demo: open the script so the visitor knows where to start.
  useEffect(() => {
    if (!script || !status?.public || sessionStorage.getItem(SEEN_KEY)) return;
    if (script.every((s) => s.state !== "done")) {
      sessionStorage.setItem(SEEN_KEY, "1");
      dialog.current?.showModal();
    }
  }, [script, status?.public]);

  if (status === null) return null;
  const act = async (action: DemoAction, label: string = action) => {
    setBusy(label);
    try {
      const result = await demo.act(action);
      setLast({ action: label, ...result });
    } catch (error) {
      setLast({ action: label, ok: false, body: String(error) });
    } finally {
      setBusy(null);
      setConfirmReset(false);
      poll();
      onActed();
    }
  };
  const next = script?.find((s) => s.state === "ready" && s.id !== "status");
  const down = status.amberd === "down";
  const resetting = status.phase === "resetting";
  const error = last && !last.ok ? (last.body as { error?: string } | null)?.error : null;

  return (
    <div className="demo">
      <button
        type="button"
        className="demo-source"
        aria-haspopup="dialog"
        title={script ? "Demo mode: send Amber's inputs" : "Sandbox demo controls"}
        onClick={() => dialog.current?.showModal()}
      >
        <span className="demo-source-dot" aria-hidden="true" />
        {script ? <>Demo mode{next && <span className="demo-next"> · next: {next.title}</span>}</> : "Sandbox demo"}
      </button>
      <dialog ref={dialog} className={`demo-pop glass-surface${script ? " demo-script-pop" : ""}`} aria-label="Demo controls">
        <header className="row demo-head">
          <h2>{script ? "Demo mode" : "Demo controls"}</h2>
          <button autoFocus className="btn small" onClick={() => dialog.current?.close()}>
            Close
          </button>
        </header>
        <p className="muted">{DEMO_DISCLAIMER}</p>
        {script && (
          <>
            <p className="demo-intro">
              You play <strong>Amber</strong>, the assistant a project manager talks to every day. Send Amber’s
              predecided requests to Tern in order. Every send is a real MCP call. Approvals stay with you: open{" "}
              <strong>Decisions</strong> or ask Tern in chat. All data is synthetic, and visitors share one sandbox,
              so reset it when you’re done.
            </p>
            <ol className="demo-steps">
              {script.map((step, i) => (
                <li key={step.id} className={`demo-step demo-step-${step.state}`}>
                  <div className="row demo-step-head">
                    <span className="demo-step-n" aria-hidden="true">{i + 1}</span>
                    <h3>{step.title}</h3>
                    <span className={`pill ${STATE_CLASS[step.state]}`}>{STATE_LABEL[step.state]}</span>
                  </div>
                  <blockquote className="demo-amber-says">
                    <span className="demo-from">Amber → Tern · <code>{step.tool}</code></span>
                    {step.message}
                  </blockquote>
                  <p className="demo-outcome">{step.outcome}</p>
                  {waitingFor(step) && <p className="demo-result" role="status">{waitingFor(step)}</p>}
                  <button
                    type="button"
                    className={`btn small${step === next ? " primary" : ""}`}
                    disabled={busy !== null || down || resetting || step.state !== "ready"}
                    onClick={() => void act(`script/${step.id}`, step.id)}
                  >
                    {busy === step.id ? "Sending…" : step.state === "done" ? "Sent" : "Send to Tern"}
                  </button>
                </li>
              ))}
            </ol>
          </>
        )}
        <div className="demo-sandbox">
          {script && <h3>Sandbox</h3>}
          <div className="row wrap">
            {!script && (
              <button
                className="btn primary"
                disabled={busy !== null || status.rev_b_injected === true}
                onClick={() => {
                  void act("inject-rev-b");
                  dialog.current?.close();
                }}
              >
                Add Revision B
              </button>
            )}
            <button className="btn danger" disabled={busy !== null || down || resetting} onClick={() => void act("crash")}>
              Simulate crash
            </button>
            <button className="btn" disabled={busy !== null || !down} onClick={() => void act("resume")}>
              Resume
            </button>
            {script && (
              confirmReset ? (
                <button className="btn danger" disabled={busy !== null} onClick={() => void act("reset")}>
                  Confirm reset
                </button>
              ) : (
                <button className="btn" disabled={busy !== null || resetting} onClick={() => setConfirmReset(true)}>
                  Reset demo
                </button>
              )
            )}
          </div>
          {script && (
            <p className="demo-note">
              {resetting
                ? "Resetting: the sandbox comes back empty in a few seconds."
                : down
                  ? "Tern was killed mid-run. Resume restarts it on the same database and nothing is sent twice."
                  : "Simulate crash is a real kill -9 of the Tern server. Reset wipes every job for all visitors."}
            </p>
          )}
        </div>
        {last && (
          <p role="status" className={last.ok ? "ok" : "error"}>
            {last.ok ? "Demo action accepted." : `Demo action failed${error ? `: ${error}` : "."}`}
          </p>
        )}
        <details className="inspect">
          <summary>Details</summary>
          <Json value={{ status, last }} collapsed />
        </details>
      </dialog>
    </div>
  );
}
