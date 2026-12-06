import { useEffect, useId, useRef, useState } from "react";
import { ApiError, killJob } from "../api";
import { PRODUCT_NAME } from "../brand";
import { Icon } from "../shell/Icon";
import type { ActivityJob, KillResult } from "./types";

/**
 * Confirm-then-stop. Nothing is sent until the person confirms; the reason is optional. Any failure (including a server
 * that does not have the stop endpoint yet) is shown inside the dialog and leaves the job untouched.
 */
export function StopDialog({
  job,
  onClose,
  onStopped,
  onSettled,
}: {
  job: ActivityJob | null;
  onClose: () => void;
  onStopped: (job: ActivityJob, result: KillResult) => void;
  onSettled: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (job) {
      setReason("");
      setError(null);
      setBusy(false);
      if (!dialog.open) dialog.showModal();
    } else {
      setReason(""); // a reason typed for one stop must not linger into the next dialog
      if (dialog.open) dialog.close();
    }
  }, [job]);

  const confirm = async () => {
    if (!job || busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await killJob(job.job_id, reason);
      onStopped(job, result);
    } catch (e) {
      setError(e instanceof ApiError || e instanceof Error ? e.message : "The stop request failed.");
      if (e instanceof ApiError && (e.code === "already_terminal" || e.code === "NOT_FOUND")) onSettled(); // the page was out of date
      setBusy(false);
    }
  };

  return (
    <dialog
      ref={ref}
      className="act-stop"
      aria-labelledby={titleId}
      onCancel={(e) => {
        if (busy) e.preventDefault();
        else onClose();
      }}
      onClose={() => {
        if (job && !busy) onClose();
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      {job && (
        <form
          method="dialog"
          onSubmit={(e) => {
            e.preventDefault();
            void confirm();
          }}
        >
          <header>
            <span className="act-stop-icon" aria-hidden="true"><Icon name="stop" /></span>
            <div>
              <h2 id={titleId}>Stop this job?</h2>
              <p className="act-stop-job">{job.title}</p>
            </div>
          </header>
          <p>
            {PRODUCT_NAME} stops work right away and cancels the steps still in progress. Anything already sent or saved
            outside stays exactly as it is; nothing is undone. This can’t be resumed.
          </p>
          <label className="field">
            <span>Reason <span className="act-muted">(optional, kept on the record)</span></span>
            <textarea
              className="glass-field"
              rows={2}
              maxLength={300}
              value={reason}
              placeholder="For example: wrong supplier list"
              onChange={(e) => setReason(e.target.value)}
              disabled={busy}
              autoFocus
            />
          </label>
          {error && <div className="banner banner-err" role="alert">{error}</div>}
          <footer>
            <button type="button" className="btn" onClick={onClose} disabled={busy}>Keep it running</button>
            <button type="submit" className="btn danger" disabled={busy} aria-busy={busy}>
              <Icon name="stop" />
              {busy ? "Stopping…" : "Stop job"}
            </button>
          </footer>
        </form>
      )}
    </dialog>
  );
}
