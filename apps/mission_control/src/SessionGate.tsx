import { PRODUCT_NAME } from "./brand";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { authHeaders, clearSessionToken, setRuntimeMode, setSessionToken } from "./api";
import "./session.css";

type Session = { mode: "identity" | "development"; authenticated: boolean; actor?: string };

export function SessionGate({ children }: { children: ReactNode }) {
  const [state, setState] = useState<"checking" | "signin" | "ready">("checking");
  const [session, setSession] = useState<Session | null>(null);
  const [credential, setCredential] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const revision = useRef(0);

  async function verify() {
    const currentRevision = revision.current;
    const response = await fetch("/api/session", { headers: authHeaders({ Accept: "application/json" }), cache: "no-store", signal: AbortSignal.timeout(15_000) });
    if (currentRevision !== revision.current) return false;
    if (response.status === 401 || response.status === 403) {
      clearSessionToken();
      setState("signin");
      return false;
    }
    if (!response.ok) throw new Error(`${PRODUCT_NAME} could not verify this session. Check the service and retry.`);
    const current = await response.json() as Session;
    if (currentRevision !== revision.current) return false;
    if (current.mode !== "identity" && current.mode !== "development") throw new Error("The server returned an invalid session.");
    setRuntimeMode(current.mode);
    setSession(current);
    setState("ready");
    return true;
  }

  useEffect(() => {
    verify().catch((reason: Error) => { setError(reason.message); setState("signin"); });
    // Revalidate expiring/revoked keys without persisting credentials in browser storage.
    const timer = window.setInterval(() => { verify().catch(() => {}); }, 60_000);
    return () => window.clearInterval(timer);
  }, []);

  async function signIn(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    revision.current += 1;
    setSessionToken(credential);
    try {
      if (await verify()) setCredential("");
      else setError("This credential is invalid, expired, or has no project access.");
    } catch (reason) {
      clearSessionToken();
      setError(reason instanceof Error ? reason.message : "Sign-in failed. Retry when the service is available.");
    } finally { setBusy(false); }
  }

  if (state === "checking") return <main className="session-page" aria-busy="true"><p role="status">Connecting to {PRODUCT_NAME}…</p></main>;
  if (state === "signin") return <main className="session-page">
    <form className="session-form" onSubmit={signIn}>
      <p className="session-brand">{PRODUCT_NAME}</p>
      <h1>Sign in to your workspace</h1>
      <p>Use the access credential issued by your administrator. Your project permissions apply to every action.</p>
      <label htmlFor="session-credential">Access credential</label>
      <input id="session-credential" type="password" value={credential} onChange={event => setCredential(event.target.value)}
        autoComplete="off" autoCapitalize="none" spellCheck={false} required disabled={busy} autoFocus />
      {error && <p className="session-error" role="alert">{error}</p>}
      <button className="session-submit" type="submit" disabled={busy || !credential.trim()}>{busy ? "Signing in…" : "Sign in"}</button>
      <p className="session-note">The credential stays in this tab's memory. Closing or refreshing the tab signs you out.</p>
    </form>
  </main>;

  return <>{session?.mode === "identity" && <div className="session-account" aria-label="Account">
    <span>Signed in</span><button type="button" onClick={() => {
      revision.current += 1; clearSessionToken(); setCredential(""); setError(""); setSession(null); setState("signin");
    }}>Sign out</button>
  </div>}{children}</>;
}
