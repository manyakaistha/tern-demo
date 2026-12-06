import type { ButtonHTMLAttributes, ReactNode } from "react";

/**
 * The one circular icon button for the assistant surface. Rail, jump, send and
 * stop all render through this component so they share a single recessed
 * material, focus ring and hover feel (see `.circle-btn` in chat.css). The
 * voice gem uses the same tokens in VoicePill.css.
 */
export type CircleSize = "rail" | "jump" | "send";
export type CircleButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> & {
  size: CircleSize;
  tone?: "neutral" | "primary";
  /** Tooltip text; the accessible name stays on aria-label. */
  tip?: string;
  children: ReactNode;
};

export function CircleButton({ size, tone = "neutral", tip, className, type = "button", children, ...rest }: CircleButtonProps) {
  return (
    <button {...rest} type={type} data-size={size} data-tone={tone} data-tip={tip}
      className={`circle-btn${className ? ` ${className}` : ""}`}>
      {children}
    </button>
  );
}

const glyph = { width: 19, height: 19, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true } as const;

export const ArrowDownGlyph = () => <svg {...glyph}><path d="M12 5v14M6 13l6 6 6-6" /></svg>;
export const StopGlyph = () => <svg {...glyph}><rect x="6" y="6" width="12" height="12" rx="3" fill="currentColor" stroke="none" /></svg>;
