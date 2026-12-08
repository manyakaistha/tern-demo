import { useEffect, useId, useMemo, useRef, useState } from "react";
import { ws } from "../api";
import { PRODUCT_NAME } from "../brand";
import { EmptyState, Resource, useAsync } from "../resilience";
import { Icon } from "../shell/Icon";
import type { ConnectorCatalogEntry, McpConnection, McpTool } from "../workspaceTypes";
import { ConnectorLogo } from "./ConnectorLogo";


const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const toolsOf = (c: McpConnection): McpTool[] =>
  c.tools ?? c.toolsets.flatMap((t) => t.tools.map((name) => ({ name, read_only: false })));
const isConnected = (c?: McpConnection) => c?.health.state === "CONNECTED";


function StatusPill({ connection }: { connection?: McpConnection }) {
  if (!connection) return <span className="conn-status">Not connected</span>;
  if (isConnected(connection)) {
    const n = toolsOf(connection).length;
    return <span className="conn-status ok">Connected · {n} {n === 1 ? "tool" : "tools"}</span>;
  }
  return <span className="conn-status warn">Needs attention</span>;
}

function ToolList({ tools }: { tools: McpTool[] }) {
  if (!tools.length) return <p className="muted">No tools found yet. Try Check again.</p>;
  return (
    <ul className="conn-tools">
      {tools.map((t) => (
        <li key={t.name}>
          <div><strong className="mono">{t.name}</strong>{t.description && <small>{t.description}</small>}</div>
          <span className={`conn-badge ${t.read_only ? "read" : "write"}`}>{t.read_only ? "Read" : "Write"}</span>
        </li>
      ))}
    </ul>
  );
}

type Target = { entry: ConnectorCatalogEntry; connection?: McpConnection };

function ConnectorDialog({ target, project, onClose, onChanged }: {
  target: Target | null; project: string; onClose: () => void; onChanged: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [existing, setExisting] = useState<McpConnection | undefined>();
  const [credential, setCredential] = useState("");
  const [url, setUrl] = useState("");
  const [advanced, setAdvanced] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmOff, setConfirmOff] = useState(false);
  const popup = useRef<Window | null>(null);
  const entry = target?.entry;

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (target) {
      setExisting(target.connection);
      setCredential(""); setUrl(target.entry.url ?? ""); setAdvanced(!target.entry.url);
      setBusy(null); setError(null); setConfirmOff(false);
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) dialog.close();
  }, [target]);

  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.origin !== window.location.origin || (e.data as { type?: string } | null)?.type !== "tern-connector-connected") return;
      onChanged(); onClose();
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [onChanged, onClose]);

  if (!entry) return <dialog ref={ref} className="conn-dialog" />;
  const needsUrl = !entry.url;
  const run = async (name: string, fn: () => Promise<void>) => {
    setBusy(name); setError(null);
    try { await fn(); } catch (e) { setError(message(e)); } finally { setBusy(null); }
  };
  const submit = () => run("connect", async () => {
    const endpoint = url.trim();
    let connection: McpConnection;
    try {
      connection = await ws.connectMcp({
        preset_id: entry.preset_id, ...(endpoint ? { url: endpoint } : {}), ...(credential ? { credential } : {}),
      }, project || undefined);
    } finally {
      setCredential(""); // write-only: never kept after a submit attempt
    }
    setExisting(connection);
    onChanged();
    try { setExisting(await ws.checkMcp(connection.connection_id)); } finally { onChanged(); }
  });
  const check = () => run("check", async () => {
    if (!existing) return;
    setExisting(await ws.checkMcp(existing.connection_id)); onChanged();
  });
  const disconnect = () => run("disconnect", async () => {
    if (!existing) return;
    await ws.disconnectMcp(existing.connection_id); onChanged(); onClose();
  });
  const oauth = () => run("oauth", async () => {
    popup.current = window.open("", "tern-connector-oauth", "width=520,height=720");
    try {
      const { url: authUrl } = await ws.oauthStart(entry.preset_id, `${window.location.origin}/api/workspace/connectors/oauth/callback`);
      if (popup.current) popup.current.location.href = authUrl; else window.open(authUrl, "_blank");
    } catch (e) {
      popup.current?.close();
      throw e;
    }
  });

  const tools = existing ? toolsOf(existing) : [];
  const connectedView = Boolean(existing);
  return (
    <dialog
      ref={ref}
      className="conn-dialog"
      aria-labelledby={titleId}
      onCancel={(e) => { if (busy) e.preventDefault(); else onClose(); }}
      onClose={() => { if (target && !busy) onClose(); }}
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
    >
      <form
        method="dialog"
        onSubmit={(e) => { e.preventDefault(); if (!connectedView && !busy) void submit(); }}
      >
        <header>
          <ConnectorLogo id={entry.preset_id} label={entry.label} />
          <div>
            <h2 id={titleId}>{connectedView ? entry.label : `Connect ${entry.label}`}</h2>
            <p className="conn-sub">{entry.category}{existing && <> · <StatusPill connection={existing} /></>}</p>
          </div>
        </header>

        {connectedView && existing ? (
          <>
            {isConnected(existing)
              ? <p className="conn-success" role="status"><Icon name="check" /> Connected. {PRODUCT_NAME} can now use {entry.label}{tools.length ? ` through ${tools.length} ${tools.length === 1 ? "tool" : "tools"}` : ""}.</p>
              : <p className="banner banner-warm" role="status">{existing.health.detail || "The last check did not succeed."}</p>}
            <h3 className="conn-h">Tools {PRODUCT_NAME} can use</h3>
            <ToolList tools={tools} />
            <p className="muted small-text">Read tools run on their own. Write tools need your approval in chat unless Unrestricted mode is on.</p>
            {confirmOff && (
              <div className="banner banner-warm" role="alertdialog" aria-label="Confirm disconnect">
                <span>Disconnect {entry.label}? The saved credential is deleted and {PRODUCT_NAME} loses access.</span>
                <span className="row">
                  <button type="button" className="btn small" onClick={() => setConfirmOff(false)} disabled={Boolean(busy)}>Keep it</button>
                  <button type="button" className="btn small danger" onClick={() => void disconnect()} disabled={Boolean(busy)}>Disconnect</button>
                </span>
              </div>
            )}
          </>
        ) : (
          <>
            <p>{entry.description}</p>
            {entry.oauth_available ? (
              <button type="button" className="btn primary" onClick={() => void oauth()} disabled={Boolean(busy)} aria-busy={busy === "oauth"}>
                {busy === "oauth" ? "Waiting for sign in…" : `Continue with ${entry.label}`}<Icon name="arrow" />
              </button>
            ) : (
              <label className="field">
                <span>{entry.credential_label || "Access token"}</span>
                <input
                  className="glass-field" type="password" autoComplete="off" value={credential} autoFocus
                  onChange={(e) => setCredential(e.target.value)} disabled={Boolean(busy)}
                  placeholder="Paste it here; it is never shown again"
                />
                {entry.credential_help && <small className="conn-help">{entry.credential_help}</small>}
              </label>
            )}
            <details open={advanced} onToggle={(e) => setAdvanced(e.currentTarget.open)} className="conn-advanced">
              <summary>Advanced</summary>
              <label className="field">
                <span>Endpoint URL{needsUrl ? " (required)" : ""}</span>
                <input className="glass-field" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://" disabled={Boolean(busy)} required={needsUrl} />
              </label>
            </details>
            {entry.oauth_available && <p className="muted small-text">You sign in on {entry.label}’s own page. {PRODUCT_NAME} never sees your password.</p>}
          </>
        )}
        {error && <div className="banner banner-err" role="alert">{error}</div>}
        <footer>
          {connectedView ? (
            <>
              <button type="button" className="btn danger-quiet" onClick={() => setConfirmOff(true)} disabled={Boolean(busy) || confirmOff}>Disconnect</button>
              <span className="spacer" />
              <button type="button" className="btn" onClick={() => void check()} disabled={Boolean(busy)} aria-busy={busy === "check"}>{busy === "check" ? "Checking…" : "Check again"}</button>
              <button type="button" className="btn primary" onClick={onClose}>Done</button>
            </>
          ) : (
            <>
              <button type="button" className="btn" onClick={onClose} disabled={Boolean(busy)}>Cancel</button>
              {!entry.oauth_available && (
                <button type="submit" className="btn primary" disabled={Boolean(busy) || (needsUrl && !url.trim()) || (!credential && entry.preset_id !== "custom")} aria-busy={busy === "connect"}>
                  {busy === "connect" ? "Connecting and checking…" : "Connect"}
                </button>
              )}
            </>
          )}
        </footer>
      </form>
    </dialog>
  );
}

export function ConnectorsPage({ project }: { project: string }) {
  const data = useAsync(() => ws.connectors(), [], 15000);
  const [target, setTarget] = useState<Target | null>(null);
  const cards = useMemo(() => {
    const out: Target[] = [];
    for (const entry of data.data?.catalog ?? []) {
      const mine = (data.data?.connections ?? []).filter((c) => c.preset_id === entry.preset_id);
      if (entry.preset_id === "custom") {
        mine.forEach((connection) => out.push({ entry, connection }));
        out.push({ entry });
      } else out.push({ entry, connection: mine[0] });
    }
    return out;
  }, [data.data]);
  const connectedCount = (data.data?.connections ?? []).filter(isConnected).length;

  return (
    <div className="stack">
      <Resource res={data} rows={3} empty={(d) => d.catalog.length === 0}>{() => (
        <>
          <p className="conn-summary" aria-live="polite">
            {connectedCount ? `${connectedCount} connected.` : "Nothing connected yet."} Connected apps become tools {PRODUCT_NAME} can use when you ask it for something.
          </p>
          <ul className="conn-grid">
            {cards.map(({ entry, connection }) => (
              <li key={`${entry.preset_id}:${connection?.connection_id ?? "new"}`} className="conn-card" data-state={connection ? (isConnected(connection) ? "ok" : "warn") : "off"}>
                <div className="conn-head">
                  <ConnectorLogo id={entry.preset_id} label={entry.label} />
                  <div>
                    <h3>{connection && entry.preset_id === "custom" ? new URL(connection.url, window.location.href).host : entry.label}</h3>
                    <small>{entry.category}</small>
                  </div>
                  <StatusPill connection={connection} />
                </div>
                <p>{entry.description}</p>
                <ul className="conn-caps" aria-label={`${entry.label} capabilities`}>
                  {entry.capabilities.map((c) => <li key={c}>{c}</li>)}
                </ul>
                <div className="conn-actions">
                  <button type="button" className={`btn small${connection ? "" : " primary"}`} onClick={() => setTarget({ entry, connection })}>
                    <Icon name={connection ? "settings" : "plug"} />{connection ? "Manage" : "Connect"}
                  </button>
                </div>
              </li>
            ))}
          </ul>
          {!cards.length && <EmptyState title="No apps available" />}
        </>
      )}</Resource>
      <ConnectorDialog target={target} project={project} onClose={() => setTarget(null)} onChanged={data.reload} />
    </div>
  );
}
