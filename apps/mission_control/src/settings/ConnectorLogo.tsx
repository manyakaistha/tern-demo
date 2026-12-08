import "./ConnectorLogo.css";
import gmail from "./connector-logos/gmail.svg";
import jira from "./connector-logos/jira.svg";
import linear from "./connector-logos/linear.svg";
import mcp from "./connector-logos/mcp.svg";
import outlook from "./connector-logos/outlook.svg";
import slack from "./connector-logos/slack.svg";

// Official app marks (sources and licences: ./connector-logos/SOURCES.md). Keyed by connector preset id.
const LOGOS: Record<string, string> = { gmail, m365: outlook, slack, jira, linear, custom: mcp };

/** The app's logo on a neutral tile; unknown connectors fall back to their initial. Decorative: the name is always shown next to it. */
export function ConnectorLogo({ id, label, size = "md" }: { id: string; label: string; size?: "md" | "sm" }) {
  const src = LOGOS[id];
  return (
    <span className={`conn-mark${size === "sm" ? " sm" : ""}${src ? "" : " fallback"}`} aria-hidden="true">
      {src ? <img src={src} alt="" draggable={false} /> : label.charAt(0).toUpperCase()}
    </span>
  );
}
