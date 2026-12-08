import { PRODUCT_NAME } from "../brand";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { type BeadSurface, setupBead } from "./VoiceBead";
import type { VoiceState } from "./useVoiceSession";
import "./VoicePill.css";

export type VoicePillSize = "gem" | "hero" | "compact";

export interface VoicePillProps {
  state: VoiceState;
  level: number;
  size?: VoicePillSize;
  covered?: boolean;
  disabled?: boolean;
  onActivate: () => void;
  onStop?: () => void;
  composerRef?: React.RefObject<HTMLElement | null>;
  "aria-label"?: string;
}

const DEFAULT_ARIA_LABELS: Record<VoiceState, string> = {
  idle: `Talk to ${PRODUCT_NAME}`,
  listening: "Finish and send",
  transcribing: "Transcribing speech",
  "pending-send": "Sending voice message",
  speaking: `${PRODUCT_NAME} is speaking — tap to stop`,
  error: "Voice unavailable — tap to try again",
  denied: "Microphone access denied",
};

const STATE_MODES: Record<VoiceState, number> = {
  idle: 0,
  transcribing: 1,
  "pending-send": 2,
  speaking: 3,
  error: 4,
  denied: 5,
  listening: 6,
};

const ATTACK_TAU_S = 0.035;
const RELEASE_TAU_S = 0.16;
const GEM_SIZE = 48;
/** Border (1px) plus padding (5px) between each concentric layer. */
const LAYER_INSET = 6;
const GROW_DURATION_MS = 520;
const SHRINK_DURATION_MS = 460;
const REDUCED_FADE_MS = 140;

function dampedSpring(tSec: number, zeta: number, omegaN: number): number {
  const omegaD = omegaN * Math.sqrt(Math.max(0.0001, 1 - zeta * zeta));
  const decay = Math.exp(-zeta * omegaN * tSec);
  return (
    1 -
    decay *
      (Math.cos(omegaD * tSec) +
        (zeta / Math.sqrt(Math.max(0.0001, 1 - zeta * zeta))) *
          Math.sin(omegaD * tSec))
  );
}

type Box = { left: number; top: number; width: number; height: number };
type Morph = { outer: Keyframe[]; inner: Keyframe[] };

/**
 * One spring path between the gem and the composer-sized pill. Every frame keeps
 * the layers concentric: the bezel radius is always the container radius minus
 * the layer inset.
 */
function buildMorph(from: Box, to: Box, toRadius: number, zeta: number, omegaN: number, durationMs: number, reverse: boolean): Morph {
  const steps = 30;
  const outer: Keyframe[] = [];
  const inner: Keyframe[] = [];
  const durationS = durationMs / 1000;
  const fromRadius = GEM_SIZE / 2;
  for (let i = 0; i <= steps; i++) {
    const u = i / steps;
    const spring = i === steps ? 1 : dampedSpring(u * durationS, zeta, omegaN);
    // The grow may overshoot by a few pixels; the shrink only settles.
    const s = reverse ? 1 - Math.min(1, Math.max(0, spring)) : Math.min(1.012, spring);
    const lerp = (a: number, b: number) => a + (b - a) * s;
    const radius = Math.max(fromRadius, Math.min(toRadius, lerp(fromRadius, toRadius)));
    outer.push({
      left: `${lerp(from.left, to.left).toFixed(2)}px`,
      top: `${lerp(from.top, to.top).toFixed(2)}px`,
      width: `${lerp(from.width, to.width).toFixed(2)}px`,
      height: `${lerp(from.height, to.height).toFixed(2)}px`,
      borderRadius: `${radius.toFixed(2)}px`,
    });
    inner.push({ borderRadius: `${(radius - LAYER_INSET).toFixed(2)}px` });
  }
  return { outer, inner };
}

/** The CSS stand-in follows the shader: one smoothed 0..1 level drives glow and swell. No bands. */
function applyCssVars(
  container: HTMLElement | null,
  state: VoiceState,
  level: number,
  _flowPhase: number,
  _huePhase: number,
  _shimmerPhase: number,
  _speakPhase: number,
  _reduced: boolean,
): void {
  if (!container) return;
  const working =
    state === "listening" ||
    state === "transcribing" ||
    state === "pending-send" ||
    state === "speaking";
  const clamped = working ? Math.max(0, Math.min(1, level)) : 0;
  container.style.setProperty("--voice-level", clamped.toFixed(4));
}

function StateCue({ state }: { state: VoiceState }) {
  if (state === "speaking") {
    return (
      <span className="voice-pill-cue voice-pill-cue-speaking" aria-hidden="true">
        <span />
        <span />
        <span />
      </span>
    );
  }
  if (state === "pending-send") {
    return (
      <span className="voice-pill-cue voice-pill-cue-pending" aria-hidden="true">
        <svg viewBox="0 0 16 16" width="14" height="14" fill="none">
          <path
            d="M3.5 8.5L6.5 11.5L12.5 5"
            stroke="currentColor"
            strokeWidth="1.9"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </span>
    );
  }
  if (state === "error") {
    return (
      <span className="voice-pill-cue voice-pill-cue-error" aria-hidden="true">
        <svg viewBox="0 0 16 16" width="14" height="14" fill="none">
          <path
            d="M8 4.2V8.7M8 11.4H8.01"
            stroke="currentColor"
            strokeWidth="1.9"
            strokeLinecap="round"
          />
        </svg>
      </span>
    );
  }
  if (state === "denied") {
    return (
      <span className="voice-pill-cue voice-pill-cue-denied" aria-hidden="true">
        <svg viewBox="0 0 16 16" width="14" height="14" fill="none">
          <path
            d="M3.2 3.2L12.8 12.8M6.5 6.5V8a1.5 1.5 0 0 0 2.55 1.06M9.5 6.8V4.8a1.5 1.5 0 0 0-2.96-.33M5 8a3 3 0 0 0 5.12 2.12M8 11v2"
            stroke="currentColor"
            strokeWidth="1.45"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </span>
    );
  }
  return null;
}

export function VoicePill({
  state,
  level,
  size = "gem",
  covered: coveredProp,
  disabled = false,
  onActivate,
  onStop,
  composerRef,
  "aria-label": ariaLabelProp,
}: VoicePillProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const beadRef = useRef<HTMLSpanElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const gemButtonRef = useRef<HTMLButtonElement>(null);
  const stopButtonRef = useRef<HTMLButtonElement>(null);
  const bezelRef = useRef<HTMLSpanElement>(null);
  const bezelAnimRef = useRef<Animation | null>(null);
  const gemBoxRef = useRef<Box | null>(null);
  const surfaceRef = useRef<BeadSurface | null>(null);
  const animRef = useRef<Animation | null>(null);

  const isCovered =
    coveredProp ??
    (size === "gem" && (state === "listening" || state === "transcribing"));

  const [reducedMotion, setReducedMotion] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-reduced-motion: reduce)").matches
      : false,
  );
  const [hasWebGL, setHasWebGL] = useState(true);
  const [liveStatus, setLiveStatus] = useState("");
  const [morphUntil, setMorphUntil] = useState(0);

  const clampedLevel = Number.isFinite(level)
    ? Math.max(0, Math.min(1, level))
    : 0;
  const levelRef = useRef(clampedLevel);
  levelRef.current = clampedLevel;
  const smoothedLevelRef = useRef(clampedLevel);
  const flowPhaseRef = useRef(0);
  const huePhaseRef = useRef(0);
  const shimmerPhaseRef = useRef(0);
  const speakPhaseRef = useRef(0);
  const stateRef = useRef(state);
  stateRef.current = state;
  const reducedRef = useRef(reducedMotion);
  reducedRef.current = reducedMotion;
  const prevCoveredRef = useRef(isCovered);
  const prevStateRef = useRef<VoiceState>(state);
  const hadCoverFocusRef = useRef(false);

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function")
      return;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const update = () => setReducedMotion(mq.matches);
    update();
    mq.addEventListener("change", update);
    return () => mq.removeEventListener("change", update);
  }, []);

  const syncCanvasGeometry = useCallback((): number => {
    const bead = beadRef.current;
    const canvas = canvasRef.current;
    if (!bead || !canvas) return 1.0;
    const rect = bead.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return 1.0;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const targetW = Math.max(48, Math.round(rect.width * dpr));
    const targetH = Math.max(48, Math.round(rect.height * dpr));
    if (Math.abs(canvas.width - targetW) > 1 || Math.abs(canvas.height - targetH) > 1) {
      canvas.width = targetW;
      canvas.height = targetH;
    }
    const radiusPx =
      parseFloat(getComputedStyle(bead).borderTopLeftRadius) ||
      rect.height * 0.5;
    const halfMin = Math.max(1, Math.min(rect.width, rect.height) * 0.5);
    return Math.max(0.1, Math.min(1.0, radiusPx / halfMin));
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const surface = setupBead(canvas);
    surfaceRef.current = surface;
    setHasWebGL(Boolean(surface));
    const cornerRatio = syncCanvasGeometry();
    surface?.draw(
      stateRef.current === "listening" ? smoothedLevelRef.current : 0,
      {
        phase: flowPhaseRef.current,
        mode: STATE_MODES[stateRef.current],
        huePhase: huePhaseRef.current,
        shimmer: shimmerPhaseRef.current,
        reduced: reducedRef.current ? 1 : 0,
        cornerRatio,
      },
    );
    return () => {
      surface?.dispose();
      surfaceRef.current = null;
    };
  }, [syncCanvasGeometry]);

  // Announce voice state changes cleanly for screen readers.
  useEffect(() => {
    const prev = prevStateRef.current;
    prevStateRef.current = state;
    if (prev === state) return;
    if (state === "listening") {
      setLiveStatus("Listening. Press Enter to send, tap to review first, Escape to cancel.");
    } else if (state === "transcribing") {
      setLiveStatus("Transcribing speech");
    } else if (state === "speaking") {
      setLiveStatus(`${PRODUCT_NAME} is speaking`);
    } else if (state === "denied") {
      setLiveStatus("Microphone access denied");
    } else if (state === "error") {
      setLiveStatus("Voice unavailable");
    } else if (state === "pending-send") {
      setLiveStatus("");
    } else if (
      state === "idle" &&
      (prev === "listening" || prev === "transcribing" || prev === "speaking")
    ) {
      setLiveStatus("Voice stopped");
    } else {
      setLiveStatus("");
    }
  }, [state]);

  // Remember where the gem rests (relative to the composer) so the grow can start from it.
  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container || isCovered || animRef.current?.playState === "running") return;
    gemBoxRef.current = {
      left: container.offsetLeft,
      top: container.offsetTop,
      width: container.offsetWidth,
      height: container.offsetHeight,
    };
  });

  // Morph animation & focus handoff between gem and covered composer surface.
  useLayoutEffect(() => {
    const wasCovered = prevCoveredRef.current;
    prevCoveredRef.current = isCovered;
    if (wasCovered === isCovered) return;

    const container = containerRef.current;
    const composer =
      composerRef?.current ??
      container?.closest<HTMLElement>(".chat-composer") ??
      container?.parentElement;

    if (isCovered) {
      hadCoverFocusRef.current = true;
      stopButtonRef.current?.focus({ preventScroll: true });
    } else {
      if (hadCoverFocusRef.current) {
        hadCoverFocusRef.current = false;
        gemButtonRef.current?.focus({ preventScroll: true });
      }
    }

    if (!container || !composer) return;
    animRef.current?.cancel();
    animRef.current = null;
    bezelAnimRef.current?.cancel();
    bezelAnimRef.current = null;

    if (reducedMotion) {
      animRef.current = container.animate(
        [{ opacity: isCovered ? 0.25 : 0.65 }, { opacity: 1 }],
        { duration: REDUCED_FADE_MS, easing: "ease-out" },
      );
      return;
    }

    const cs = getComputedStyle(composer);
    const compR = parseFloat(cs.borderTopLeftRadius) || 30;
    const borderLeft = parseFloat(cs.borderLeftWidth) || 0;
    const borderTop = parseFloat(cs.borderTopWidth) || 0;
    const compBox: Box = {
      left: -borderLeft,
      top: -borderTop,
      width: composer.offsetWidth,
      height: composer.offsetHeight,
    };
    const gemBox: Box = isCovered
      ? gemBoxRef.current ?? { left: compBox.width - 60 - GEM_SIZE, top: (compBox.height - GEM_SIZE) / 2, width: GEM_SIZE, height: GEM_SIZE }
      : { left: container.offsetLeft, top: container.offsetTop, width: container.offsetWidth, height: container.offsetHeight };
    const morph = isCovered
      ? buildMorph(gemBox, compBox, compR, 0.85, 22, GROW_DURATION_MS, false)
      : buildMorph(gemBox, compBox, compR, 0.9, 24, SHRINK_DURATION_MS, true);
    const duration = isCovered ? GROW_DURATION_MS : SHRINK_DURATION_MS;
    animRef.current = container.animate(morph.outer, { duration, easing: "linear" });
    bezelAnimRef.current = bezelRef.current?.animate(morph.inner, { duration, easing: "linear" }) ?? null;
    setMorphUntil(performance.now() + duration + 40);
  }, [isCovered, reducedMotion, composerRef]);

  useEffect(() => {
    const surface = surfaceRef.current;
    const mode = STATE_MODES[state];
    const now = performance.now();
    const morphActive = !reducedMotion && morphUntil > now;

    if (
      !morphActive &&
      (state === "idle" || state === "error" || state === "denied")
    ) {
      smoothedLevelRef.current = 0;
      const cornerRatio = syncCanvasGeometry();
      surface?.draw(0, {
        phase: 0,
        mode,
        huePhase: 0,
        shimmer: 0,
        reduced: reducedMotion ? 1 : 0,
        cornerRatio,
      });
      applyCssVars(containerRef.current, state, 0, 0, 0, 0, 0, reducedMotion);
      return;
    }

    if (reducedMotion) {
      const target = state === "listening" ? levelRef.current : 0;
      if (state === "listening" && smoothedLevelRef.current === 0 && target > 0) {
        smoothedLevelRef.current = target;
      } else if (state !== "listening") {
        smoothedLevelRef.current = 0;
      }
      const cornerRatio = syncCanvasGeometry();
      surface?.draw(smoothedLevelRef.current, {
        phase: 0,
        mode,
        huePhase: 0,
        shimmer: 0,
        reduced: 1,
        cornerRatio,
      });
      applyCssVars(
        containerRef.current,
        state,
        smoothedLevelRef.current,
        0,
        0,
        0,
        0,
        true,
      );
      return;
    }

    if (state === "listening" && smoothedLevelRef.current === 0 && levelRef.current > 0) {
      smoothedLevelRef.current = levelRef.current;
    }

    let raf = 0;
    let lastNow = performance.now();
    const render = (tickNow: number) => {
      const dt = document.hidden
        ? 0
        : Math.min(0.05, Math.max(0.001, (tickNow - lastNow) / 1000));
      lastNow = tickNow;

      const curState = stateRef.current;
      const curMode = STATE_MODES[curState];
      let drawLevel = 0;
      let phase = 0;

      if (curState === "listening") {
        const target = levelRef.current;
        const cur = smoothedLevelRef.current;
        const tau = target >= cur ? ATTACK_TAU_S : RELEASE_TAU_S;
        const alpha = dt > 0 ? 1 - Math.exp(-dt / tau) : 0;
        let next = cur + (target - cur) * alpha;
        if (target === 0 && next < 0.002) next = 0;
        smoothedLevelRef.current = next;
        // Perceptual curve so ordinary speech reads as clearly active motion.
        drawLevel = Math.pow(next, 0.6);
        flowPhaseRef.current += dt * (0.55 + drawLevel * 5.5);
        huePhaseRef.current += dt * (0.4 + next * 2.0);
        phase = flowPhaseRef.current;
      } else if (curState === "speaking") {
        speakPhaseRef.current += dt * 1.85;
        // Real output level when the voice is streamed through the analyser; a gentle idle swell otherwise
        // (browser speech cannot be measured).
        const voiceLevel = levelRef.current;
        drawLevel =
          voiceLevel > 0.004
            ? 0.18 + 0.7 * Math.pow(voiceLevel, 0.6)
            : 0.25 + 0.15 * Math.sin(speakPhaseRef.current * 2.1);
        phase = speakPhaseRef.current;
      } else if (curState === "transcribing") {
        shimmerPhaseRef.current += dt * 0.55;
        drawLevel = 0.12;
      } else if (curState === "pending-send") {
        shimmerPhaseRef.current += dt * 0.42;
        drawLevel = 0.08;
      } else {
        smoothedLevelRef.current = 0;
      }

      const cornerRatio = syncCanvasGeometry();
      surface?.draw(drawLevel, {
        phase,
        mode: curMode,
        huePhase: huePhaseRef.current,
        shimmer: shimmerPhaseRef.current,
        reduced: 0,
        cornerRatio,
      });
      applyCssVars(
        containerRef.current,
        curState,
        drawLevel,
        flowPhaseRef.current,
        huePhaseRef.current,
        shimmerPhaseRef.current,
        speakPhaseRef.current,
        false,
      );

      const staticResting =
        curState === "idle" || curState === "error" || curState === "denied";
      if (staticResting && tickNow >= morphUntil) {
        return;
      }
      raf = requestAnimationFrame(render);
    };
    raf = requestAnimationFrame(render);
    return () => cancelAnimationFrame(raf);
  }, [state, reducedMotion, hasWebGL, morphUntil, syncCanvasGeometry]);

  // Under reduced motion, smoothly track mic level into ring/brightness without travelling animation
  useEffect(() => {
    if (!reducedMotion || state !== "listening") return;
    const surface = surfaceRef.current;
    const mode = STATE_MODES.listening;

    if (Math.abs(smoothedLevelRef.current - clampedLevel) < 0.002) {
      smoothedLevelRef.current = clampedLevel;
      const cornerRatio = syncCanvasGeometry();
      surface?.draw(clampedLevel, { phase: 0, mode, reduced: 1, cornerRatio });
      applyCssVars(containerRef.current, "listening", clampedLevel, 0, 0, 0, 0, true);
      return;
    }

    let raf = 0;
    let lastNow = performance.now();
    const settle = (now: number) => {
      const dt = Math.min(0.05, Math.max(0.001, (now - lastNow) / 1000));
      lastNow = now;
      const target = levelRef.current;
      const cur = smoothedLevelRef.current;
      const tau = target >= cur ? ATTACK_TAU_S : RELEASE_TAU_S;
      const alpha = 1 - Math.exp(-dt / tau);
      let next = cur + (target - cur) * alpha;
      const done = Math.abs(target - next) < 0.002;
      if (done) next = target;
      smoothedLevelRef.current = next;
      const cornerRatio = syncCanvasGeometry();
      surface?.draw(next, { phase: 0, mode, reduced: 1, cornerRatio });
      applyCssVars(containerRef.current, "listening", next, 0, 0, 0, 0, true);
      if (!done) raf = requestAnimationFrame(settle);
    };
    raf = requestAnimationFrame(settle);
    return () => cancelAnimationFrame(raf);
  }, [clampedLevel, state, reducedMotion, hasWebGL, syncCanvasGeometry]);

  // Keep canvas geometry crisp when composer resizes under reduced motion or idle
  useEffect(() => {
    const bead = beadRef.current;
    if (!bead) return;
    const ro = new ResizeObserver(() => {
      const cornerRatio = syncCanvasGeometry();
      const cur = stateRef.current;
      surfaceRef.current?.draw(
        cur === "listening" ? smoothedLevelRef.current : 0,
        {
          phase: flowPhaseRef.current,
          mode: STATE_MODES[cur],
          huePhase: huePhaseRef.current,
          shimmer: shimmerPhaseRef.current,
          reduced: reducedRef.current ? 1 : 0,
          cornerRatio,
        },
      );
    });
    ro.observe(bead);
    return () => ro.disconnect();
  }, [syncCanvasGeometry]);

  const accessibleName = ariaLabelProp ?? DEFAULT_ARIA_LABELS[state];
  const handleStop = onStop ?? onActivate;

  return (
    <div
      ref={containerRef}
      className={`voice-pill voice-pill--${size}${isCovered ? " voice-pill--covered" : ""}${hasWebGL ? "" : " voice-pill--css-fallback"}`}
      data-state={state}
      data-size={size}
      data-covered={isCovered ? "true" : "false"}
      data-level={clampedLevel.toFixed(4)}
      onFocus={() => {
        if (isCovered) hadCoverFocusRef.current = true;
      }}
      onBlur={(event) => {
        if (
          isCovered &&
          event.relatedTarget &&
          !event.currentTarget.contains(event.relatedTarget as Node)
        ) {
          hadCoverFocusRef.current = false;
        }
      }}
    >
      <span ref={bezelRef} className="voice-pill-bezel" aria-hidden="true">
        <span ref={beadRef} className="voice-pill-bead">
          <canvas
            ref={canvasRef}
            width={96}
            height={96}
            aria-hidden="true"
          />
          <span className="voice-pill-sheen" />
          {!isCovered && <StateCue state={state} />}
        </span>
      </span>

      {!isCovered ? (
        <button
          ref={gemButtonRef}
          type="button"
          className="voice-gem-button"
          disabled={disabled}
          aria-label={accessibleName}
          title={accessibleName}
          aria-pressed={state === "speaking"}
          aria-busy={false}
          onClick={onActivate}
        />
      ) : (
        <button
          ref={stopButtonRef}
          type="button"
          className="voice-cover-hit"
          aria-label={state === "transcribing" ? "Cancel transcribing" : "Finish and send"}
          onClick={handleStop}
        />
      )}

      <span className="sr" role="status" aria-live="polite" aria-atomic="true" data-voice-announcement>
        {liveStatus}
      </span>
    </div>
  );
}
