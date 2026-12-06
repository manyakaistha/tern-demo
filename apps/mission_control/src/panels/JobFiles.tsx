import { useState } from "react";
import { api } from "../api";
import { Resource, useAsync } from "../resilience";
import { Icon } from "../shell/Icon";
import type { JobFile } from "../types";

const NAMED: Record<string, string> = {
  recommend: "Recommendation",
  level_bids: "Bid comparison",
  schedule_risk: "Schedule risk",
  quote: "Quote",
};

/** Plain-language document name; the system name stays available as a tooltip. */
export function documentName(logical: string): string {
  if (!logical.startsWith("node:")) return logical;
  const [kind, ...rest] = logical.slice(5).split(":");
  const base =
    NAMED[kind] ??
    kind.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());
  const subject = rest
    .map((part) => part.replace(/^V-([A-Z])$/, "Supplier $1"))
    .join(" · ");
  return subject ? `${base} · ${subject}` : base;
}

export function JobFiles({
  jobId,
  version,
}: {
  jobId: string;
  version: string | null;
}) {
  const files = useAsync(() => api.files(jobId), [jobId, version], 10000);
  const [query, setQuery] = useState("");
  const [all, setAll] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const download = async (file: JobFile) => {
    setError(null);
    setBusy(file.artifact_id);
    try {
      const bytes = await api.blob(file.blob_url);
      const url = URL.createObjectURL(
        new Blob([bytes], { type: file.mime_type }),
      );
      const link = document.createElement("a");
      link.href = url;
      link.download = file.logical_name.replaceAll("/", "-");
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      setError("This file could not be downloaded. Try again.");
    } finally {
      setBusy(null);
    }
  };
  return (
    <section className="job-files">
      <div className="section-heading">
        <h2>Job documents</h2>
        <label className="queue-search">
          <Icon name="search" />
          <input
            aria-label="Find a document"
            placeholder="Find a document…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </label>
      </div>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      <Resource res={files} rows={2}>
        {(rows) => {
          const superseded = new Set(
            rows.map((file) => file.supersedes).filter(Boolean),
          );
          const filtered = rows
            .filter((file) =>
              `${file.logical_name} ${documentName(file.logical_name)}`.toLowerCase().includes(query.toLowerCase()),
            )
            .sort((a, b) => b.created_at.localeCompare(a.created_at));
          return (
            <>
              <ul>
                {(all ? filtered : filtered.slice(0, 6)).map((file) => (
                  <li key={file.artifact_id}>
                    <Icon name="file" />
                    <div>
                      <strong title={file.logical_name}>{documentName(file.logical_name)}</strong>
                      <small>
                        Revision {file.revision} ·{" "}
                        {Math.ceil(file.byte_size / 1024)} KB
                        {file.artifact_id && superseded.has(file.artifact_id)
                          ? " · Replaced by a newer version"
                          : ""}
                      </small>
                    </div>
                    <button
                      className="btn small"
                      disabled={busy === file.artifact_id}
                      onClick={() => void download(file)}
                    >
                      {busy === file.artifact_id
                        ? "Downloading…"
                        : "Download file"}
                    </button>
                  </li>
                ))}
              </ul>
              {!filtered.length && (
                <p className="muted">
                  {query
                    ? "No documents match this name."
                    : "No documents are stored for this job yet."}
                </p>
              )}
              {filtered.length > 6 && (
                <button className="text-button" onClick={() => setAll(!all)}>
                  {all
                    ? "Show fewer documents"
                    : `Show all ${filtered.length} documents`}
                </button>
              )}
            </>
          );
        }}
      </Resource>
    </section>
  );
}
