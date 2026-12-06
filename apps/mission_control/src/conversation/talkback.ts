import { authHeaders } from "../api";

/**
 * Talkback: spoken replies. Preferences live in localStorage; `TalkbackPlayer` fetches streamed audio from
 * `POST /api/assistant/speak` and plays it (MediaSource when the browser can stream mp3, a blob otherwise).
 * It reports a 0..1 output level from an AnalyserNode so the pill can react to the actual voice.
 * `play()` rejects only when no audio has started, so the caller can fall back to browser speech without
 * ever speaking the same reply twice.
 */

export type TalkbackEngine = "auto" | "local" | "browser";
export type Talkback = { muted: boolean; engine: TalkbackEngine };
export type TalkbackStatus = {
  engine: string | null;
  voice: string | null;
  model?: string | null;
  available: boolean;
  engines: string[];
};

const KEY = "tern.talkback";
const EVENT = "tern:talkback";
const DEFAULTS: Talkback = { muted: false, engine: "auto" };
let cached: Talkback | null = null;

export function getTalkback(): Talkback {
  if (cached) return cached;
  try {
    const raw = JSON.parse(window.localStorage.getItem(KEY) ?? "{}") as Partial<Talkback>;
    cached = {
      muted: raw.muted === true,
      engine: raw.engine === "local" || raw.engine === "browser" ? raw.engine : "auto",
    };
  } catch {
    cached = { ...DEFAULTS };
  }
  return cached;
}

export function setTalkback(patch: Partial<Talkback>) {
  cached = { ...getTalkback(), ...patch };
  try {
    window.localStorage.setItem(KEY, JSON.stringify(cached));
  } catch {
    /* private mode: the preference lasts for this page load */
  }
  window.dispatchEvent(new Event(EVENT));
}

export function subscribeTalkback(listener: () => void) {
  const onStorage = (event: StorageEvent) => {
    if (event.key === KEY) {
      cached = null;
      listener();
    }
  };
  window.addEventListener(EVENT, listener);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(EVENT, listener);
    window.removeEventListener("storage", onStorage);
  };
}

export async function fetchTalkbackStatus(signal?: AbortSignal): Promise<TalkbackStatus> {
  const res = await fetch("/api/assistant/speak/status", { headers: authHeaders({ Accept: "application/json" }), signal });
  if (!res.ok) throw new Error(`status ${res.status}`);
  return res.json();
}

const WATCHDOG_MS = 120_000;
const LEVEL_GAIN = 3.5;
const LEVEL_ATTACK_MS = 40;
const LEVEL_RELEASE_MS = 140;

type Handlers = { onLevel(level: number): void; onEngine?(engine: string): void };

export class TalkbackPlayer {
  private audio: HTMLAudioElement | null = null;
  private ctx: AudioContext | null = null;
  private analyser: AudioNode | null = null;
  private analyserNode: AnalyserNode | null = null;
  private abort: AbortController | null = null;
  private url: string | null = null;
  private raf = 0;
  private finish: (() => void) | null = null;
  private failure: unknown = null;

  constructor(private readonly handlers: Handlers) {}

  /** Call from a user gesture (mic tap) so later playback is not blocked by autoplay policy. */
  prime() {
    this.ensureGraph();
    void this.ctx?.resume().catch(() => {});
  }

  private ensureGraph() {
    if (this.audio) return;
    const audio = new Audio();
    audio.preload = "auto";
    this.audio = audio;
    try {
      const ctx = new AudioContext();
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      this.ctx = ctx;
      this.analyserNode = analyser;
    } catch {
      /* no Web Audio: playback works, the pill falls back to its idle motion */
    }
  }

  /** Route the element through the analyser once the context is running (a suspended context would mute it). */
  private async attachAnalyser() {
    const { ctx, audio, analyserNode } = this;
    if (!ctx || !audio || !analyserNode || this.analyser) return;
    if (ctx.state !== "running") await ctx.resume().catch(() => {});
    if (ctx.state !== "running") return;
    const source = ctx.createMediaElementSource(audio);
    source.connect(analyserNode);
    analyserNode.connect(ctx.destination);
    this.analyser = source;
  }

  stop() {
    this.abort?.abort();
    this.abort = null;
    cancelAnimationFrame(this.raf);
    this.raf = 0;
    const audio = this.audio;
    if (audio) {
      audio.onended = audio.onerror = null;
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    }
    if (this.url) URL.revokeObjectURL(this.url);
    this.url = null;
    this.handlers.onLevel(0);
    const done = this.finish;
    this.finish = null;
    done?.();
  }

  destroy() {
    this.stop();
    void this.ctx?.close().catch(() => {});
    this.ctx = this.audio = this.analyser = this.analyserNode = null;
  }

  /**
   * Speak `text`. Resolves when playback ends (or is stopped). Rejects if no audio started, so the caller can
   * fall back to browser speech; a failure after audio began just ends playback.
   */
  async play(text: string, engine: TalkbackEngine): Promise<void> {
    this.stop();
    this.ensureGraph();
    this.failure = null;
    const audio = this.audio!;
    const abort = (this.abort = new AbortController());
    const { signal } = abort;
    let started = false;
    const ended = new Promise<void>((resolve) => {
      this.finish = resolve;
    });
    audio.onended = () => this.finish?.();
    audio.onerror = () => {
      this.failure = new Error("audio error");
      this.finish?.();
    };
    const watchdog = window.setTimeout(() => this.finish?.(), WATCHDOG_MS);

    try {
      const res = await fetch("/api/assistant/speak", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json", Accept: "audio/*" }),
        body: JSON.stringify({ text, engine: engine === "local" ? "local" : "auto" }),
        signal,
      });
      if (!res.ok || !res.body) throw new Error(`speak ${res.status}`);
      this.handlers.onEngine?.(res.headers.get("X-Tern-TTS-Engine") ?? "");
      const type = res.headers.get("content-type") ?? "audio/mpeg";
      await this.attachAnalyser();
      if (signal.aborted) return;

      const streamable =
        type.startsWith("audio/mpeg") && typeof MediaSource !== "undefined" && MediaSource.isTypeSupported("audio/mpeg");
      if (streamable) await this.streamMse(res, audio, signal, () => (started = true));
      else {
        const blob = await res.blob();
        if (signal.aborted) return;
        this.url = URL.createObjectURL(blob);
        audio.src = this.url;
        await audio.play();
        started = true;
      }
      if (signal.aborted) return;
      this.startLevel();
      await ended;
    } catch (error) {
      if (signal.aborted) return;
      if (!started) throw error;
    } finally {
      window.clearTimeout(watchdog);
      if (this.abort === abort) {
        this.abort = null;
        cancelAnimationFrame(this.raf);
        this.raf = 0;
        this.handlers.onLevel(0);
        this.finish = null;
      }
    }
  }

  /** Append network chunks to a MediaSource and start playing on the first one. */
  private async streamMse(res: Response, audio: HTMLAudioElement, signal: AbortSignal, onStart: () => void) {
    const source = new MediaSource();
    this.url = URL.createObjectURL(source);
    audio.src = this.url;
    await new Promise<void>((resolve, reject) => {
      source.addEventListener("sourceopen", () => resolve(), { once: true });
      signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
    });
    const buffer = source.addSourceBuffer("audio/mpeg");
    const idle = () =>
      buffer.updating
        ? new Promise<void>((resolve) => buffer.addEventListener("updateend", () => resolve(), { once: true }))
        : Promise.resolve();
    const reader = res.body!.getReader();
    let playing: Promise<void> | null = null;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (signal.aborted) return;
        if (this.failure) throw this.failure;
        if (done) break;
        if (!value?.byteLength) continue;
        await idle();
        buffer.appendBuffer(value);
        if (!playing) {
          // Not awaited here: play() only resolves once enough audio is buffered, which needs this pump to keep going.
          playing = audio.play();
          playing.then(
            () => {
              if (signal.aborted) return;
              onStart();
              this.startLevel();
            },
            (error) => {
              this.failure ??= error;
            },
          );
        }
      }
      await idle();
      if (!playing) throw new Error("empty audio");
      if (source.readyState === "open") source.endOfStream();
      await playing; // a rejected play() (autoplay blocked) means nothing was audible
    } finally {
      void reader.cancel().catch(() => {});
    }
  }

  private startLevel() {
    const analyser = this.analyserNode;
    if (!analyser || !this.analyser || this.raf) return;
    const samples = new Uint8Array(analyser.fftSize);
    let smoothed = 0;
    let last = performance.now();
    const tick = () => {
      const now = performance.now();
      const dt = Math.max(1, Math.min(200, now - last));
      last = now;
      analyser.getByteTimeDomainData(samples);
      let sum = 0;
      for (const sample of samples) sum += ((sample - 128) / 128) ** 2;
      const target = Math.min(1, Math.sqrt(sum / samples.length) * LEVEL_GAIN);
      const tau = target >= smoothed ? LEVEL_ATTACK_MS : LEVEL_RELEASE_MS;
      smoothed += (target - smoothed) * (1 - Math.exp(-dt / tau));
      this.handlers.onLevel(smoothed);
      this.raf = requestAnimationFrame(tick);
    };
    this.raf = requestAnimationFrame(tick);
  }
}
