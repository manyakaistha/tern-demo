import { useCallback, useEffect, useState } from "react";
import { PRODUCT_NAME } from "../brand";
import { Icon } from "../shell/Icon";
import {
  modelConnection,
  type ModelConnectionId,
  type ModelConnectionOption,
  type ModelConnectionState,
  type ModelConnectionTest,
} from "../api";

const errorText = (e: unknown) => {
  const status = (e as { status?: number })?.status;
  if (status === 403) return "Only a workspace administrator can change the model connection.";
  return e instanceof Error ? e.message : String(e);
};
const tokens = (n: number) => n.toLocaleString("en-US");

function TestResult({ id, result }: { id: ModelConnectionId; result: ModelConnectionTest | null }) {
  if (!result) return <p className="conn-help" data-testid={`mc-test-result-${id}`}>Not tested yet.</p>;
  const u = result.usage;
  return (
    <div data-testid={`mc-test-result-${id}`} role="status">
      {result.ok
        ? <p className="conn-success"><Icon name="check" />Connection works · {tokens(result.latency_ms)} ms</p>
        : <p className="chat-error">Test failed{result.latency_ms ? ` after ${tokens(result.latency_ms)} ms` : ""}: {result.error || "unknown error"}</p>}
      {u && <p className="conn-help">
        Tokens: {tokens(u.input_tokens)} in · {tokens(u.output_tokens)} out
        {u.cache_read_tokens ? ` · ${tokens(u.cache_read_tokens)} cache read` : ""}
        {u.cache_write_tokens ? ` · ${tokens(u.cache_write_tokens)} cache write` : ""}
      </p>}
    </div>
  );
}

function loginLine(option: ModelConnectionOption, test: ModelConnectionTest | null): { text: string; ok: boolean | null } {
  if (option.id === "anthropic_key") {
    return option.key?.configured ? { text: "Key saved", ok: true } : { text: "No key saved", ok: false };
  }
  if (option.installed === false) return { text: `${option.id === "codex" ? "codex" : "claude"} CLI not found on this server`, ok: false };
  const login = test?.login;
  if (!login || !login.checked) return { text: "CLI found · run Test to check login", ok: null };
  return { text: login.detail || (login.logged_in ? "Logged in" : "Not logged in"), ok: login.logged_in };
}

function ConnectionCard({ option, state, onChange }: {
  option: ModelConnectionOption; state: ModelConnectionState; onChange: (next: ModelConnectionState) => void;
}) {
  const active = state.active.provider === option.id;
  const [model, setModel] = useState(active && state.active.model && option.models.includes(state.active.model)
    ? state.active.model : option.default_model);
  const [test, setTest] = useState<ModelConnectionTest | null>(null);
  const [busy, setBusy] = useState<"" | "test" | "use" | "key" | "remove">("");
  const [error, setError] = useState<string | null>(null);
  const [key, setKey] = useState("");
  const [replacing, setReplacing] = useState(false);
  const login = loginLine(option, test);
  const keyCard = option.id === "anthropic_key";
  const keyConfigured = Boolean(option.key?.configured);

  const run = async (kind: typeof busy, work: () => Promise<void>) => {
    setBusy(kind); setError(null);
    try { await work(); } catch (e) { setError(errorText(e)); } finally { setBusy(""); }
  };
  const doTest = () => run("test", async () => setTest(await modelConnection.test(option.id, model)));
  const doUse = () => run("use", async () => onChange(await modelConnection.save({ provider: option.id, model })));
  const doSaveKey = () => run("key", async () => {
    const next = await modelConnection.save({ api_key: key.trim() });
    setKey(""); setReplacing(false); onChange(next);
  });
  const doRemoveKey = () => run("remove", async () => onChange(await modelConnection.save({ remove_key: true })));

  return (
    <li className="conn-card" data-testid={`mc-card-${option.id}`} data-state={active ? "ok" : undefined}>
      <div className="conn-head">
        <span className="unrestricted-icon" aria-hidden="true"><Icon name={keyCard ? "lock" : "model"} /></span>
        <div>
          <h3>{option.label}</h3>
          <small>{option.needs}</small>
        </div>
        <span className={`conn-status${login.ok === true ? " ok" : login.ok === false ? " warn" : ""}`}>{login.text}</span>
      </div>
      {active && <p className="conn-success"><Icon name="check" />In use for chat{state.active.model ? ` · ${state.active.model}` : ""}</p>}
      {keyCard && (
        keyConfigured && !replacing ? (
          <div className="conn-actions">
            <span className="mono" data-testid="mc-key-last4">••••{option.key?.last4 ?? ""}</span>
            <button type="button" className="btn small" onClick={() => setReplacing(true)} disabled={!!busy}>Replace</button>
            <button type="button" className="btn small danger-quiet" onClick={() => void doRemoveKey()} disabled={!!busy}>
              {busy === "remove" ? "Removing…" : "Remove"}
            </button>
          </div>
        ) : (
          <form className="field" onSubmit={(e) => { e.preventDefault(); if (key.trim()) void doSaveKey(); }}>
            <label className="field">
              Anthropic API key
              <input type="password" autoComplete="off" spellCheck={false} value={key}
                placeholder="sk-ant-…" onChange={(e) => setKey(e.target.value)} data-testid="mc-key-input" />
            </label>
            <div className="conn-actions">
              <button type="submit" className="btn small primary" disabled={!key.trim() || !!busy}>
                {busy === "key" ? "Saving…" : "Save key"}
              </button>
              {replacing && <button type="button" className="btn small" onClick={() => { setReplacing(false); setKey(""); }}>Cancel</button>}
            </div>
          </form>
        )
      )}
      <label className="field">
        Model
        <select value={model} onChange={(e) => setModel(e.target.value)} data-testid={`mc-model-${option.id}`}>
          {option.models.map((m) => <option key={m} value={m}>{m}{m === option.default_model ? " (default)" : ""}</option>)}
        </select>
      </label>
      <TestResult id={option.id} result={test} />
      {error && <div className="banner banner-err" role="alert">{error}</div>}
      <div className="conn-actions">
        <button type="button" className="btn small" onClick={() => void doTest()} disabled={!!busy} aria-busy={busy === "test"}>
          {busy === "test" ? "Testing…" : "Test connection"}
        </button>
        <button type="button" className="btn small primary" onClick={() => void doUse()}
          disabled={!!busy || (active && state.active.model === model && state.active.source === "settings")}>
          {busy === "use" ? "Saving…" : "Use for chat"}
        </button>
      </div>
    </li>
  );
}

export function ModelConnections() {
  const [state, setState] = useState<ModelConnectionState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    try { setState(await modelConnection.get()); setError(null); } catch (e) { setError(errorText(e)); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const clear = async () => {
    setBusy(true);
    try { setState(await modelConnection.save({ provider: null })); setError(null); } catch (e) { setError(errorText(e)); } finally { setBusy(false); }
  };

  if (!state) return error
    ? <div className="banner banner-err" role="alert">Could not read the model connection. {error}</div>
    : <p className="conn-help">Loading…</p>;
  const { active } = state;
  return (
    <div className="stack">
      <p className="conn-summary" data-testid="mc-active">
        {active.provider
          ? <>Chat uses <strong>{state.connections.find((c) => c.id === active.provider)?.label ?? active.provider}</strong>
            {active.model ? <> with <span className="mono">{active.model}</span></> : null}
            {active.source === "environment" ? " (from the server’s environment variables)." : "."}
            {!state.available && ` It is not ready yet, so ${PRODUCT_NAME} can’t answer.`}</>
          : <>No model is connected, so {PRODUCT_NAME} can’t answer in chat. Pick one below, test it and choose Use for chat.</>}
        {active.source === "settings" && <>{" "}<button type="button" className="btn small" disabled={busy} onClick={() => void clear()}>
          Use environment settings instead</button></>}
      </p>
      {error && <div className="banner banner-err" role="alert">{error}</div>}
      <ul className="conn-grid">
        {state.connections.map((option) => (
          <ConnectionCard key={option.id} option={option} state={state} onChange={setState} />
        ))}
      </ul>
    </div>
  );
}
