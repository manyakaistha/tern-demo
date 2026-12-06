import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { PRODUCT_NAME } from "../brand";
import { Icon } from "../shell/Icon";
import { Panel } from "../ui";
import {
  fetchTalkbackStatus,
  getTalkback,
  setTalkback,
  subscribeTalkback,
  TalkbackPlayer,
  type TalkbackEngine,
  type TalkbackStatus,
} from "../conversation/talkback";

const ENGINES: { id: TalkbackEngine; label: string; hint: string }[] = [
  { id: "auto", label: "Best available", hint: "Studio voice when configured, else this computer’s voice" },
  { id: "local", label: "This computer", hint: "Free, private, plainer" },
  { id: "browser", label: "Browser voice", hint: "No server audio" },
];
const ENGINE_NAMES: Record<string, string> = { elevenlabs: "ElevenLabs", kokoro: "Kokoro (local neural)", say: "macOS voice" };

function describe(status: TalkbackStatus | null | undefined, preference: TalkbackEngine) {
  if (status === undefined) return "Checking the voice…";
  if (preference === "browser") return "Using your browser’s built-in voice.";
  const engines = preference === "local" ? status?.engines.filter((name) => name !== "elevenlabs") : status?.engines;
  const first = engines?.[0];
  if (!first) return "No server voice is set up, so your browser’s built-in voice is used.";
  const name = ENGINE_NAMES[first] ?? first;
  return `${name}.`;
}

export function VoiceSettings() {
  const prefs = useSyncExternalStore(subscribeTalkback, getTalkback);
  const [status, setStatus] = useState<TalkbackStatus | null | undefined>(undefined);
  const [testing, setTesting] = useState(false);
  const player = useRef<TalkbackPlayer | null>(null);

  useEffect(() => {
    const abort = new AbortController();
    fetchTalkbackStatus(abort.signal).then(setStatus, () => !abort.signal.aborted && setStatus(null));
    return () => abort.abort();
  }, []);
  useEffect(() => () => player.current?.destroy(), []);

  const sample = async () => {
    if (testing) {
      player.current?.stop();
      return;
    }
    setTesting(true);
    player.current ??= new TalkbackPlayer({ onLevel: () => {} });
    const text = `Hi, I’m ${PRODUCT_NAME}. This is how I’ll sound when I talk back.`;
    player.current.prime();
    try {
      if (prefs.engine === "browser") throw new Error("browser voice");
      await player.current.play(text, prefs.engine);
    } catch {
      window.speechSynthesis?.cancel();
      if (window.speechSynthesis) window.speechSynthesis.speak(new SpeechSynthesisUtterance(text));
    } finally {
      setTesting(false);
    }
  };

  return (
    <div className="stack">
      <Panel title="Talkback">
        <div className="voice-setting">
          <div>
            <strong>Speak replies after a voice question</strong>
            <small>{prefs.muted ? "Replies stay on screen." : `${PRODUCT_NAME} reads its short spoken summary aloud.`}</small>
          </div>
          <button
            type="button"
            className={`btn small${prefs.muted ? "" : " on"}`}
            aria-pressed={!prefs.muted}
            onClick={() => setTalkback({ muted: !prefs.muted })}
          >
            <Icon name={prefs.muted ? "speaker-off" : "speaker"} />
            {prefs.muted ? "Off" : "On"}
          </button>
        </div>
        <div className="voice-setting" role="group" aria-labelledby="voice-engine-label">
          <div>
            <strong id="voice-engine-label">Voice</strong>
            <small data-testid="voice-status" aria-live="polite">{describe(status, prefs.engine)}</small>
          </div>
          <div className="voice-options">
            {ENGINES.map((engine) => (
              <button
                key={engine.id}
                type="button"
                className={`btn small${prefs.engine === engine.id ? " on" : ""}`}
                aria-pressed={prefs.engine === engine.id}
                title={engine.hint}
                onClick={() => setTalkback({ engine: engine.id })}
              >
                {engine.label}
              </button>
            ))}
          </div>
        </div>
        <div className="voice-setting">
          <div>
            <strong>Hear it</strong>
            <small>Plays a short sample with the voice above.</small>
          </div>
          <button type="button" className="btn small" onClick={() => void sample()}>
            {testing ? "Stop" : "Play sample"}
          </button>
        </div>
      </Panel>
    </div>
  );
}
