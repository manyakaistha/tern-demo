import { useCallback, useEffect, useRef, useState } from "react";
import { getTalkback, setTalkback, subscribeTalkback, TalkbackPlayer } from "./talkback";

export type VoiceState =
  | "idle"
  | "listening"
  | "transcribing"
  | "pending-send"
  | "speaking"
  | "error"
  | "denied";

/**
 * Voice session: the USER ends the turn, never a silence timer.
 *
 * `start()` opens the mic and keeps listening through any pause until:
 *   - `finish()`  (tap the covered pill / press Enter): end and send. The recording
 *                  is transcribed and held in the pending-send window (Cancel/Edit).
 *   - `stop()`    (Escape): cancel and discard everything.
 *   - `maxMs`     (safety cap, default 90s): ends gracefully, exactly like `finish()`.
 * Speaking (TTS) gates the mic and listening does not resume by itself afterwards. Replies are spoken by the
 * server's streamed voice (`TalkbackPlayer`), falling back to the browser's speechSynthesis when that is
 * unavailable. `stopSpeaking()`, `stop()` and `start()` all cut the audio and abort the stream at once.
 */
export interface UseVoiceSessionOptions {
  transcribe(blob: Blob): Promise<string>;
  onSend(text: string): void;
  autoSendDelayMs?: number;
  maxMs?: number;
}

export interface VoiceSession {
  state: VoiceState;
  level: number;
  heardSpeech: boolean;
  pendingText: string;
  /** True while the pending-send countdown is held (pointer over it, or keyboard focus on Cancel/Edit/Send). */
  pendingPaused: boolean;
  error?: string;
  start(): void;
  /** End the turn and send what was said. Tap: transcribe, then the pending-send window (Cancel/Edit). With
   * ``sendNow`` (Enter) the transcript is sent as soon as it is ready, with no pending window. */
  finish(sendNow?: boolean): void;
  /** While transcribing: send the transcript as soon as it is ready instead of opening the pending window. */
  sendWhenReady(): void;
  /** Cancel and discard. */
  stop(): void;
  cancelPending(): void;
  pausePending(paused: boolean): void;
  /** Send the pending transcript now instead of waiting for the countdown. */
  sendPendingNow(): void;
  takePendingForEdit(): string;
  speak(text: string): void;
  stopSpeaking(): void;
  muted: boolean;
  setMuted(m: boolean): void;
  /** Engine that voiced the latest reply: "elevenlabs", "say", "kokoro" or "browser" ("" before any). */
  engine: string;
}

const DEFAULT_AUTO_SEND_DELAY_MS = 2000;
const DEFAULT_MAX_MS = 90_000;
const MAX_BYTES = 8 * 1024 * 1024;
const SPEECH_ONSET_RMS = 0.015;
const SPEECH_ONSET_MIN_MS = 60;
const LEVEL_GAIN = 6.5;
const LEVEL_ATTACK_MS = 35;
const LEVEL_RELEASE_MS = 160;

function pickEnglishVoice(
  voices: SpeechSynthesisVoice[],
): SpeechSynthesisVoice | null {
  const english = voices.filter((v) =>
    v.lang.toLowerCase().startsWith("en"),
  );
  if (!english.length) return null;
  let best = english[0];
  let bestScore = -1;
  for (const voice of english) {
    let score = 0;
    const name = voice.name.toLowerCase();
    const lang = voice.lang.toLowerCase();
    if (/natural|neural|premium|enhanced/.test(name)) score += 4;
    if (
      /samantha|ava|allison|serena|daniel|karen|google us english|google uk english|aria|jenny|libby|sonia/.test(
        name,
      )
    )
      score += 3;
    if (lang === "en-us" || lang === "en-gb") score += 2;
    if (voice.default) score += 1;
    if (score > bestScore) {
      bestScore = score;
      best = voice;
    }
  }
  return best;
}

function isPermissionDeniedError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const name = "name" in err ? String((err as { name?: unknown }).name) : "";
  if (name === "NotAllowedError" || name === "PermissionDeniedError") {
    return true;
  }
  const msg =
    "message" in err ? String((err as { message?: unknown }).message) : "";
  return /permission\s*denied|not\s*allowed/i.test(msg);
}

function pickRecorderMimeType(): string | undefined {
  if (typeof MediaRecorder === "undefined") return undefined;
  return [
    "audio/webm;codecs=opus",
    "audio/ogg;codecs=opus",
    "audio/mp4",
  ].find((type) => MediaRecorder.isTypeSupported(type));
}

export function useVoiceSession(opts: UseVoiceSessionOptions): VoiceSession {
  const autoSendDelayMs = opts.autoSendDelayMs ?? DEFAULT_AUTO_SEND_DELAY_MS;
  const maxMs = opts.maxMs ?? DEFAULT_MAX_MS;

  const [state, setStateValue] = useState<VoiceState>("idle");
  const [level, setLevelValue] = useState(0);
  const [heardSpeech, setHeardSpeech] = useState(false);
  const [pendingText, setPendingTextValue] = useState("");
  const [pendingPaused, setPendingPausedValue] = useState(false);
  const [error, setError] = useState<string | undefined>(undefined);
  const [muted, setMutedState] = useState(() => getTalkback().muted);
  const [engine, setEngine] = useState("");

  const stateRef = useRef<VoiceState>("idle");
  const levelRef = useRef(0);
  const pendingTextRef = useRef("");
  const mutedRef = useRef(getTalkback().muted);
  const playerRef = useRef<TalkbackPlayer | null>(null);
  const mountedRef = useRef(true);

  const transcribeRef = useRef(opts.transcribe);
  transcribeRef.current = opts.transcribe;
  const onSendRef = useRef(opts.onSend);
  onSendRef.current = opts.onSend;

  const captureGenRef = useRef(0);
  const speakGenRef = useRef(0);
  const streamRef = useRef<MediaStream | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const rafRef = useRef(0);
  const maxTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const autoSendTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Set by Enter (finish(true) or sendWhenReady): the transcript skips the pending window and is sent at once.
  const sendNowRef = useRef(false);
  const autoSendDeadlineRef = useRef(0);
  const autoSendRemainingRef = useRef(0);
  const speakSafetyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const setState = useCallback((next: VoiceState) => {
    stateRef.current = next;
    if (mountedRef.current) setStateValue(next);
  }, []);

  const setLevel = useCallback((next: number) => {
    const clamped = next < 0.004 ? 0 : Math.min(1, next);
    if (
      clamped === levelRef.current ||
      (clamped > 0 && Math.abs(clamped - levelRef.current) < 0.003)
    )
      return;
    levelRef.current = clamped;
    if (mountedRef.current) setLevelValue(clamped);
  }, []);

  const setPendingText = useCallback((next: string) => {
    pendingTextRef.current = next;
    if (mountedRef.current) setPendingTextValue(next);
    // Any change of pending text starts or ends a pending window, so it is never left paused.
    if (mountedRef.current) setPendingPausedValue(false);
  }, []);

  const clearAutoSendTimer = useCallback(() => {
    if (autoSendTimerRef.current) {
      clearTimeout(autoSendTimerRef.current);
      autoSendTimerRef.current = null;
    }
  }, []);

  const releaseCaptureMedia = useCallback(() => {
    if (maxTimerRef.current) {
      clearTimeout(maxTimerRef.current);
      maxTimerRef.current = null;
    }
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((track) => {
        try {
          track.stop();
        } catch {
          /* ignore */
        }
      });
      streamRef.current = null;
    }
    if (audioCtxRef.current) {
      const ctx = audioCtxRef.current;
      audioCtxRef.current = null;
      void ctx.close().catch(() => {});
    }
    setLevel(0);
    if (mountedRef.current) setHeardSpeech(false);
  }, [setLevel]);

  const abortCapture = useCallback(() => {
    captureGenRef.current++;
    const rec = recorderRef.current;
    recorderRef.current = null;
    if (rec && rec.state !== "inactive") {
      rec.ondataavailable = null;
      rec.onstop = null;
      rec.onerror = null;
      try {
        rec.stop();
      } catch {
        /* ignore */
      }
    }
    releaseCaptureMedia();
  }, [releaseCaptureMedia]);

  const getPlayer = useCallback(() => {
    playerRef.current ??= new TalkbackPlayer({
      onLevel: (next) => setLevel(next),
      onEngine: (name) => {
        if (mountedRef.current) setEngine(name || "server");
      },
    });
    return playerRef.current;
  }, [setLevel]);

  const cancelSpeechInternal = useCallback(() => {
    speakGenRef.current++;
    playerRef.current?.stop();
    if (speakSafetyTimerRef.current) {
      clearTimeout(speakSafetyTimerRef.current);
      speakSafetyTimerRef.current = null;
    }
    if (typeof window !== "undefined" && window.speechSynthesis) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* ignore */
      }
    }
  }, []);

  const applyMuted = useCallback(
    (m: boolean) => {
      mutedRef.current = m;
      if (mountedRef.current) setMutedState(m);
      if (m && stateRef.current === "speaking") {
        cancelSpeechInternal();
        setState("idle");
      }
    },
    [cancelSpeechInternal, setState],
  );

  // Muting is a saved preference (Settings) shared by every voice session on the page.
  const setMuted = useCallback((m: boolean) => setTalkback({ muted: m }), []);
  useEffect(
    () => subscribeTalkback(() => applyMuted(getTalkback().muted)),
    [applyMuted],
  );

  const sendPendingNow = useCallback(() => {
    clearAutoSendTimer();
    if (!mountedRef.current || stateRef.current !== "pending-send") return;
    const payload = pendingTextRef.current;
    setPendingText("");
    setState("idle");
    if (payload) onSendRef.current(payload);
  }, [clearAutoSendTimer, setPendingText, setState]);

  const schedulePending = useCallback(() => {
    const delay = autoSendRemainingRef.current;
    autoSendDeadlineRef.current = performance.now() + delay;
    autoSendTimerRef.current = setTimeout(() => {
      autoSendTimerRef.current = null;
      sendPendingNow();
    }, delay);
  }, [sendPendingNow]);

  const pausePending = useCallback((paused: boolean) => {
    if (stateRef.current !== "pending-send") return;
    if (mountedRef.current) setPendingPausedValue(paused);
    if (paused && autoSendTimerRef.current !== null) {
      autoSendRemainingRef.current = Math.max(0, autoSendDeadlineRef.current - performance.now());
      clearAutoSendTimer();
    } else if (!paused && autoSendTimerRef.current === null) {
      schedulePending();
    }
  }, [clearAutoSendTimer, schedulePending]);

  const beginPendingSend = useCallback((text: string) => {
    clearAutoSendTimer();
    if (sendNowRef.current) {
      sendNowRef.current = false;
      setPendingText("");
      setState("idle");
      if (text) onSendRef.current(text);
      return;
    }
    autoSendRemainingRef.current = autoSendDelayMs;
    setPendingText(text);
    setState("pending-send");
    schedulePending();
  }, [autoSendDelayMs, clearAutoSendTimer, schedulePending, setPendingText, setState]);

  const finishTurnAndTranscribe = useCallback(
    (run: number) => {
      if (run !== captureGenRef.current || stateRef.current !== "listening")
        return;
      setState("transcribing");
      const rec = recorderRef.current;
      if (rec && rec.state !== "inactive") {
        try {
          rec.stop();
        } catch {
          recorderRef.current = null;
          releaseCaptureMedia();
          setError("Recording could not be finalized.");
          setState("error");
        }
      } else {
        recorderRef.current = null;
        releaseCaptureMedia();
        setState("idle");
      }
      releaseCaptureMedia();
    },
    [releaseCaptureMedia, setState],
  );

  const startCapture = useCallback(async () => {
    if (!mountedRef.current) return;
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices?.getUserMedia ||
      typeof MediaRecorder === "undefined"
    ) {
      setError("Microphone recording is not supported in this browser.");
      setState("error");
      return;
    }

    abortCapture();
    clearAutoSendTimer();
    setPendingText("");
    setError(undefined);

    const run = ++captureGenRef.current;

    let input: MediaStream;
    try {
      input = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      if (!mountedRef.current || run !== captureGenRef.current) return;
      let denied = isPermissionDeniedError(err);
      if (
        !denied &&
        typeof navigator !== "undefined" &&
        navigator.permissions?.query
      ) {
        try {
          const status = await navigator.permissions.query({
            name: "microphone" as PermissionName,
          });
          if (status.state === "denied") {
            denied = true;
          }
        } catch {
          /* Permissions API may not support 'microphone' on all engines. */
        }
      }
      if (!mountedRef.current || run !== captureGenRef.current) return;
      if (denied) {
        setError("Microphone permission was denied.");
        setState("denied");
      } else {
        setError(
          err instanceof Error && err.message
            ? err.message
            : "Microphone access failed. Check your browser permissions.",
        );
        setState("error");
      }
      return;
    }

    if (!mountedRef.current || run !== captureGenRef.current) {
      input.getTracks().forEach((track) => track.stop());
      return;
    }

    streamRef.current = input;
    const mimeType = pickRecorderMimeType();
    let rec: MediaRecorder;
    try {
      rec = mimeType
        ? new MediaRecorder(input, { mimeType })
        : new MediaRecorder(input);
    } catch (err) {
      input.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
      setError(
        err instanceof Error && err.message
          ? err.message
          : "Could not start audio recorder.",
      );
      setState("error");
      return;
    }

    recorderRef.current = rec;
    const chunks: Blob[] = [];
    let totalBytes = 0;
    let speechDetected = false;

    rec.ondataavailable = (event: BlobEvent) => {
      if (run !== captureGenRef.current || !event.data.size) return;
      totalBytes += event.data.size;
      if (totalBytes > MAX_BYTES) {
        abortCapture();
        setError("Recording exceeded 8 MB. Please try a shorter message.");
        setState("error");
        return;
      }
      chunks.push(event.data);
    };

    rec.onerror = () => {
      if (run !== captureGenRef.current) return;
      abortCapture();
      setError("Recording failed. Please try again.");
      setState("error");
    };

    rec.onstop = async () => {
      if (run !== captureGenRef.current) return;
      recorderRef.current = null;
      releaseCaptureMedia();

      if (!chunks.length) {
        setState("idle");
        return;
      }

      const blobType = rec.mimeType?.split(";")[0] || "audio/webm";
      const audioBlob = new Blob(chunks, { type: blobType });
      try {
        const transcript = await transcribeRef.current(audioBlob);
        if (!mountedRef.current || run !== captureGenRef.current) return;
        const clean = transcript.trim();
        if (!clean) {
          setState("idle");
          return;
        }
        beginPendingSend(clean);
      } catch (err) {
        if (!mountedRef.current || run !== captureGenRef.current) return;
        setError(
          err instanceof Error && err.message
            ? err.message
            : "Could not transcribe that recording. Please try again.",
        );
        setState("error");
      }
    };

    try {
      rec.start(250);
    } catch (err) {
      abortCapture();
      setError(
        err instanceof Error && err.message
          ? err.message
          : "Could not start recording.",
      );
      setState("error");
      return;
    }

    setState("listening");

    maxTimerRef.current = setTimeout(() => {
      if (run !== captureGenRef.current || stateRef.current !== "listening")
        return;
      // Safety cap: end gracefully, exactly as if the user had tapped finish.
      finishTurnAndTranscribe(run);
    }, maxMs);

    try {
      const ctx = new AudioContext();
      audioCtxRef.current = ctx;
      if (ctx.state === "suspended") {
        void ctx.resume().catch(() => {});
      }
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      ctx.createMediaStreamSource(input).connect(analyser);
      const samples = new Uint8Array(analyser.fftSize);

      let smoothed = 0;
      let speechOnsetAccumMs = 0;
      let lastFrameAt = performance.now();

      const tick = () => {
        if (
          !mountedRef.current ||
          run !== captureGenRef.current ||
          stateRef.current !== "listening"
        )
          return;

        const now = performance.now();
        const dt = Math.max(0, Math.min(200, now - lastFrameAt));
        lastFrameAt = now;

        analyser.getByteTimeDomainData(samples);
        let sum = 0;
        for (let i = 0; i < samples.length; i++) {
          const norm = (samples[i] - 128) / 128;
          sum += norm * norm;
        }
        const rms = Math.sqrt(sum / samples.length);
        const scaled = Math.min(1, rms * LEVEL_GAIN);
        const tau = scaled >= smoothed ? LEVEL_ATTACK_MS : LEVEL_RELEASE_MS;
        const alpha = 1 - Math.exp(-Math.max(1, dt) / tau);
        smoothed = smoothed + (scaled - smoothed) * alpha;
        setLevel(smoothed);

        if (!speechDetected) {
          if (rms >= SPEECH_ONSET_RMS) {
            speechOnsetAccumMs += dt;
            if (speechOnsetAccumMs >= SPEECH_ONSET_MIN_MS) {
              speechDetected = true;
              setHeardSpeech(true);
            }
          } else {
            speechOnsetAccumMs = 0;
          }
        }
        // No silence-based end of turn: pauses never stop the session.

        rafRef.current = requestAnimationFrame(tick);
      };

      rafRef.current = requestAnimationFrame(tick);
    } catch {
      /* AudioContext analyser failed; recording remains capped by maxMs/stop. */
    }
  }, [
    abortCapture,
    beginPendingSend,
    clearAutoSendTimer,
    finishTurnAndTranscribe,
    maxMs,
    releaseCaptureMedia,
    setLevel,
    setPendingText,
    setState,
  ]);

  const start = useCallback(() => {
    if (
      stateRef.current === "listening" ||
      stateRef.current === "transcribing"
    ) {
      return;
    }
    if (stateRef.current === "speaking") {
      cancelSpeechInternal();
    }
    // The tap is a user gesture: unlock audio output now so the spoken reply is not blocked later.
    getPlayer().prime();
    clearAutoSendTimer();
    sendNowRef.current = false;
    setPendingText("");
    void startCapture();
  }, [cancelSpeechInternal, clearAutoSendTimer, getPlayer, setPendingText, startCapture]);

  const finish = useCallback((sendNow = false) => {
    if (stateRef.current !== "listening") return;
    sendNowRef.current = sendNow;
    finishTurnAndTranscribe(captureGenRef.current);
  }, [finishTurnAndTranscribe]);

  const sendWhenReady = useCallback(() => {
    if (stateRef.current === "transcribing") sendNowRef.current = true;
  }, []);

  const stop = useCallback(() => {
    clearAutoSendTimer();
    sendNowRef.current = false;
    cancelSpeechInternal();
    abortCapture();
    setPendingText("");
    setError(undefined);
    setState("idle");
  }, [
    abortCapture,
    cancelSpeechInternal,
    clearAutoSendTimer,
    setPendingText,
    setState,
  ]);

  const cancelPending = useCallback(() => {
    clearAutoSendTimer();
    setPendingText("");
    if (stateRef.current === "pending-send") {
      setState("idle");
    }
  }, [clearAutoSendTimer, setPendingText, setState]);

  const takePendingForEdit = useCallback(() => {
    clearAutoSendTimer();
    const text = pendingTextRef.current;
    setPendingText("");
    if (stateRef.current === "pending-send") {
      setState("idle");
    }
    return text;
  }, [clearAutoSendTimer, setPendingText, setState]);

  const stopSpeaking = useCallback(() => {
    cancelSpeechInternal();
    if (stateRef.current === "speaking") {
      setState("idle");
    }
  }, [cancelSpeechInternal, setState]);

  /** Browser speechSynthesis: the fallback voice. Returns false when it cannot speak. */
  const speakInBrowser = useCallback(
    (clean: string, speakGen: number): boolean => {
      const synth =
        typeof window !== "undefined" ? window.speechSynthesis : undefined;
      if (
        !synth ||
        typeof synth.speak !== "function" ||
        typeof SpeechSynthesisUtterance === "undefined"
      )
        return false;

      const finishSpeak = () => {
        if (!mountedRef.current || speakGen !== speakGenRef.current) return;
        if (speakSafetyTimerRef.current) {
          clearTimeout(speakSafetyTimerRef.current);
          speakSafetyTimerRef.current = null;
        }
        setState("idle");
      };

      try {
        const utterance = new SpeechSynthesisUtterance(clean);
        const voices =
          typeof synth.getVoices === "function" ? synth.getVoices() : [];
        const voice = pickEnglishVoice(voices);
        if (voice) {
          try {
            utterance.voice = voice;
          } catch {
            /* Shim or non-native voice object; fall back to lang-only utterance. */
          }
          utterance.lang = voice.lang;
        } else {
          utterance.lang = "en-US";
        }
        utterance.rate = 1;
        utterance.pitch = 1;
        utterance.onend = finishSpeak;
        utterance.onerror = finishSpeak;

        speakSafetyTimerRef.current = setTimeout(
          finishSpeak,
          Math.max(20_000, clean.length * 160),
        );

        synth.speak(utterance);
        if (mountedRef.current) setEngine("browser");
      } catch {
        finishSpeak();
      }
      return true;
    },
    [setState],
  );

  const speak = useCallback(
    (text: string) => {
      // Never allow the microphone to remain open while speaking.
      abortCapture();
      clearAutoSendTimer();
      setPendingText("");

      const clean = text.trim();
      if (mutedRef.current || !clean) {
        if (stateRef.current === "speaking") cancelSpeechInternal();
        setState("idle");
        return;
      }

      cancelSpeechInternal();
      const speakGen = ++speakGenRef.current;
      setState("speaking");

      const current = () =>
        mountedRef.current && speakGen === speakGenRef.current;
      const fallbackToBrowser = () => {
        if (!current()) return;
        if (!speakInBrowser(clean, speakGen)) setState("idle");
      };

      const { engine: preferred } = getTalkback();
      if (preferred === "browser") {
        fallbackToBrowser();
        return;
      }
      // Rejects only if no audio started; a stop() resolves with the generation already advanced.
      getPlayer()
        .play(clean, preferred)
        .then(() => {
          if (current()) setState("idle");
        }, fallbackToBrowser);
    },
    [
      abortCapture,
      cancelSpeechInternal,
      clearAutoSendTimer,
      getPlayer,
      setPendingText,
      setState,
      speakInBrowser,
    ],
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearAutoSendTimer();
      cancelSpeechInternal();
      abortCapture();
      playerRef.current?.destroy();
      playerRef.current = null;
    };
  }, [abortCapture, cancelSpeechInternal, clearAutoSendTimer]);

  return {
    state,
    level,
    heardSpeech,
    pendingText,
    pendingPaused,
    error,
    start,
    finish,
    sendWhenReady,
    stop,
    cancelPending,
    pausePending,
    sendPendingNow,
    takePendingForEdit,
    speak,
    stopSpeaking,
    muted,
    setMuted,
    engine,
  };
}
