import { useRef, useState } from "react";
import { authHeaders } from "../api";
export function UploadEvidence({
  jobId,
  onUploaded,
}: {
  jobId: string;
  onUploaded: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [failed, setFailed] = useState(false);
  return (
    <div className="upload-evidence">
      <div>
        <h2>Add project evidence</h2>
        <p>
          Files are stored against this job. Uploading alone does not rerun its
          workflow.
        </p>
      </div>
      <input
        ref={input}
        type="file"
        className="sr"
        aria-label="Select evidence file"
        accept=".pdf,.xlsx,.eml,.txt,.png,.jpg,.jpeg"
        disabled={busy}
        onChange={async (e) => {
          const file = e.target.files?.[0];
          if (!file) return;
          setBusy(true);
          setMessage("");
          setFailed(false);
          try {
            if (file.size > 8 * 1024 * 1024)
              throw new Error("Choose a file of 8 MB or less.");
            const body = new FormData();
            body.append("file", file);
            const res = await fetch(
              `/api/jobs/${encodeURIComponent(jobId)}/attachments`,
              { method: "POST", headers: authHeaders(), body },
            );
            const result = await res.json();
            if (!res.ok)
              throw new Error(
                typeof result.error === "string"
                  ? result.error
                  : (result.error?.message ?? `Upload failed (${res.status}).`),
              );
            setMessage(
              `${file.name} stored (${result.bytes} bytes). Processing and workflow changes require a supported job event.`,
            );
            onUploaded();
          } catch (err) {
            setFailed(true);
            setMessage(err instanceof Error ? err.message : String(err));
          } finally {
            setBusy(false);
            if (input.current) input.current.value = "";
          }
        }}
      />
      <button
        className="btn"
        disabled={busy}
        onClick={() => input.current?.click()}
      >
        {busy ? "Uploading…" : "Attach a file"}
      </button>
      {message && (
        <p
          className={failed ? "error" : "ok"}
          role={failed ? "alert" : "status"}
        >
          {message}
        </p>
      )}
    </div>
  );
}
