import { useEffect, useState } from "react";
import { fetchTalkbackStatus } from "./talkback";

/**
 * Dev/test affordance: with `?voiceSim=1` on a server started with AMBER_VOICE_SIMULATE=1, a text box injects
 * text exactly where a transcribed utterance enters (a voice-mode turn), so the whole spoken loop can be driven
 * without a microphone. Renders nothing otherwise.
 */
export function VoiceSim({ onSay, disabled }: { onSay(text: string): void; disabled: boolean }) {
  const wanted = new URLSearchParams(window.location.search).get("voiceSim") === "1";
  const [enabled, setEnabled] = useState(false);
  const [text, setText] = useState("");
  useEffect(() => {
    if (!wanted) return;
    const abort = new AbortController();
    fetchTalkbackStatus(abort.signal).then((s) => setEnabled(Boolean((s as { simulate?: boolean }).simulate)), () => {});
    return () => abort.abort();
  }, [wanted]);
  if (!wanted || !enabled) return null;
  return (
    <form
      className="voice-sim"
      data-testid="voice-sim"
      onSubmit={(event) => {
        event.preventDefault();
        const said = text.trim();
        if (!said || disabled) return;
        setText("");
        onSay(said);
      }}
    >
      <input value={text} onChange={(event) => setText(event.target.value)} placeholder="Say it (simulated voice)" aria-label="Simulated spoken text" />
      <button type="submit" className="btn small" disabled={disabled || !text.trim()}>Say</button>
    </form>
  );
}
