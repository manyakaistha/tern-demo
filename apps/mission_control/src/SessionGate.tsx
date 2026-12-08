import { PRODUCT_NAME } from "./brand";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { authHeaders, clearSessionToken, setRuntimeMode, setSessionToken } from "./api";
import "./session.css";

type Session = { mode: "identity" | "development"; authenticated: boolean; actor?: string };

// The public hosted demo (VITE_PUBLIC_DEMO=1) never shows the sign-in form: its token is compiled into the bundle.
// The page is served before the demo world finishes booting, so /api answers 502 for a while (minutes on a 0.1 CPU
// free host). Until it answers, keep a "starting" screen up and retry instead of falling back to sign-in.
const PUBLIC_DEMO = import.meta.env.VITE_PUBLIC_DEMO === "1";
const STARTUP_RETRY_MS = 3_000;

export function SessionGate({ children }: { children: ReactNode }) {
  const [state, setState] = useState<"checking" | "signin" | "ready">("checking");
  const [session, setSession] = useState<Session | null>(null);
  const [credential, setCredential] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const revision = useRef(0);
  const [waitedS, setWaitedS] = useState(0);

  async function verify() {
    const currentRevision = revision.current;
    const response = await fetch("/api/session", { headers: authHeaders({ Accept: "application/json" }), cache: "no-store", signal: AbortSignal.timeout(15_000) });
    if (currentRevision !== revision.current) return false;
    if (response.status === 401 || response.status === 403) {
      if (PUBLIC_DEMO) throw new Error(`${PRODUCT_NAME} rejected the demo session (${response.status}).`);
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
    let stopped = false;
    let retry = 0;
    const started = Date.now();
    const tick = PUBLIC_DEMO ? window.setInterval(() => setWaitedS(Math.round((Date.now() - started) / 1000)), 1_000) : 0;
    const attempt = () => verify()
      .then(ok => { if (ok) window.clearInterval(tick); })
      .catch((reason: Error) => {
        if (stopped) return;
        if (PUBLIC_DEMO) { retry = window.setTimeout(attempt, STARTUP_RETRY_MS); return; }
        setError(reason.message); setState("signin");
      });
    attempt();
    // Revalidate expiring/revoked keys without persisting credentials in browser storage.
    const timer = window.setInterval(() => { verify().catch(() => {}); }, 60_000);
    return () => { stopped = true; window.clearInterval(timer); window.clearInterval(tick); window.clearTimeout(retry); };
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

  if (state === "checking" || (PUBLIC_DEMO && state === "signin")) return <main className="session-page" aria-busy="true">
    {PUBLIC_DEMO
      ? <div className="session-form" role="status" aria-live="polite">
          <p className="session-brand">{PRODUCT_NAME} demo</p>
          <h1>Starting the demo…</h1>
          <p>The demo world boots on first visit. On a free host this can take two to three minutes after a quiet spell. This page continues by itself; no sign-in needed.</p>
          {waitedS >= 5 && <p className="session-note">Waiting {waitedS} s</p>}
        </div>
      : <p role="status">Connecting to {PRODUCT_NAME}…</p>}
  </main>;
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
