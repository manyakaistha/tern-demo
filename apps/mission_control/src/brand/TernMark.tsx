import { useId } from "react";
import "./brand.css";

// Tern app mark: a squircle tile in the design.css teal palette carrying two swept wing pairs.
// Geometry mirrors scripts/build_brand_icons.py (variant B), which also generates public/favicon.svg
// and the PNG fallbacks. Keep them in step.

const TEAL = "#15545a";
const TEAL_STRONG = "#0d4247";
const WASH = "#dbece6";

// Continuous-corner tile: superellipse |x|^5 + |y|^5 = 1 in a 100x100 box.
const TILE = (() => {
  const n = 5;
  const pts: string[] = [];
  for (let i = 0; i < 120; i++) {
    const t = (2 * Math.PI * i) / 120;
    const c = Math.cos(t);
    const s = Math.sin(t);
    const x = 50 + 50 * Math.sign(c) * Math.abs(c) ** (2 / n);
    const y = 50 + 50 * Math.sign(s) * Math.abs(s) ** (2 / n);
    pts.push(`${x.toFixed(2)} ${y.toFixed(2)}`);
  }
  return `M${pts.join(" L")}Z`;
})();

const WING_MAIN = "M50 70 C46 46 30 30 8 32 C24 42 34 56 50 70Z";
const WING_MAIN_R = "M50 70 C54 46 70 30 92 32 C76 42 66 56 50 70Z";
const WING_LOW = "M50 82 C48 68 40 58 26 56 C36 64 42 72 50 82Z";
const WING_LOW_R = "M50 82 C52 68 60 58 74 56 C64 64 58 72 50 82Z";

export function TernMark({ size, className, title }: { size?: number; className?: string; title?: string }) {
  const uid = useId().replace(/:/g, "");
  const id = (k: string) => `tern-${k}-${uid}`;
  // A drop shadow turns to mud at favicon sizes; only apply it where it can be seen.
  const shadow = (size ?? 32) >= 28;
  return (
    <span className={`tern-mark${className ? ` ${className}` : ""}`} style={size ? { width: size, height: size } : undefined}>
      <svg viewBox="0 0 100 100" role={title ? "img" : undefined} aria-label={title} aria-hidden={title ? undefined : true} focusable="false">
        <defs>
          <linearGradient id={id("t")} x1="0" y1="0" x2=".7" y2="1">
            <stop offset="0" stopColor="#23777c" />
            <stop offset=".5" stopColor={TEAL} />
            <stop offset="1" stopColor={TEAL_STRONG} />
          </linearGradient>
          <linearGradient id={id("g")} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#fff" stopOpacity=".3" />
            <stop offset=".55" stopColor="#fff" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={id("m")} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#fff" />
            <stop offset="1" stopColor={WASH} />
          </linearGradient>
          <linearGradient id={id("e")} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#fff" stopOpacity=".55" />
            <stop offset=".25" stopColor="#fff" stopOpacity="0" />
            <stop offset=".8" stopColor="#000" stopOpacity="0" />
            <stop offset="1" stopColor="#000" stopOpacity=".28" />
          </linearGradient>
          {shadow && (
            <filter id={id("s")} x="-20%" y="-20%" width="140%" height="150%">
              <feDropShadow dx="0" dy="1.6" stdDeviation="1.3" floodColor="#06292c" floodOpacity=".55" />
            </filter>
          )}
        </defs>
        <path d={TILE} fill={`url(#${id("t")})`} />
        <path d={TILE} fill={`url(#${id("g")})`} />
        <path d={TILE} fill="none" stroke={`url(#${id("e")})`} strokeWidth="1.6" transform="translate(50 50) scale(.984) translate(-50 -50)" />
        <g
          fill={`url(#${id("m")})`}
          stroke={`url(#${id("m")})`}
          strokeWidth="2.6"
          strokeLinejoin="round"
          filter={shadow ? `url(#${id("s")})` : undefined}
          transform="translate(0 -5)"
        >
          <path d={WING_MAIN} />
          <path d={WING_MAIN_R} />
          <path d={WING_LOW} />
          <path d={WING_LOW_R} />
        </g>
      </svg>
    </span>
  );
}

