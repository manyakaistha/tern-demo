import { useEffect, useSyncExternalStore } from "react";
import { ws } from "../api";
import type { Autonomy } from "../workspaceTypes";

// Shared Unrestricted-mode state. The server owns it; this store mirrors it for the Settings page, topbar pill and chat drawer.
type State = { value: Autonomy | null; error: string | null; loaded: boolean };
let state: State = { value: null, error: null, loaded: false };
const listeners = new Set<() => void>();
const emit = (next: State) => { state = next; listeners.forEach((l) => l()); };

let inflight: Promise<void> | null = null;
// Bumped around every save: a GET that started before or during a save must not overwrite the saved value.
let version = 0;
export function refreshAutonomy(): Promise<void> {
  if (inflight) return inflight;
  const v = version;
  inflight = ws.autonomy().then(
    (value) => { if (v === version) emit({ value, error: null, loaded: true }); },
    (e: unknown) => { if (v === version) emit({ value: state.value, error: e instanceof Error ? e.message : String(e), loaded: true }); },
  ).finally(() => { inflight = null; });
  return inflight;
}

/** Throws ApiError on failure (for example ACKNOWLEDGE_REQUIRED) and leaves the stored state unchanged. */
export async function saveAutonomy(unrestricted: boolean, acknowledge = false): Promise<Autonomy> {
  version++;
  const value = await ws.setAutonomy(unrestricted, acknowledge);
  version++;
  emit({ value, error: null, loaded: true });
  return value;
}

const subscribe = (l: () => void) => { listeners.add(l); return () => { listeners.delete(l); }; };
const snapshot = () => state;

export function useAutonomy() {
  const s = useSyncExternalStore(subscribe, snapshot);
  useEffect(() => {
    if (!state.loaded) void refreshAutonomy();
    const again = () => void refreshAutonomy();
    window.addEventListener("focus", again);
    return () => window.removeEventListener("focus", again);
  }, []);
  return { autonomy: s.value, unrestricted: s.value?.unrestricted === true, error: s.error, loaded: s.loaded };
}
