import { PRODUCT_NAME } from "../brand";
import { ConnectionsPanel } from "../panels/Inboxes";
import { Onboarding } from "../panels/Onboarding";
import { ConnectorsPage } from "./Connectors";
import { UnrestrictedMode } from "./UnrestrictedMode";
import { VoiceSettings } from "./VoiceSettings";
import { Icon } from "../shell/Icon";
import { UsagePage } from "../panels/Usage";
import { ModelConnections } from "./ModelConnections";
import "./settings.css";

export type SettingsSection = "connectors" | "connections" | "usage" | "models" | "autonomy" | "voice" | "setup";
export const SETTINGS_SECTIONS: SettingsSection[] = ["connectors", "connections", "usage", "models", "autonomy", "voice", "setup"];

const SECTIONS: { id: SettingsSection; label: string; icon: string; hint: string }[] = [
  { id: "connectors", label: "Connectors", icon: "plug", hint: "Gmail, Slack and more" },
  { id: "connections", label: "Service health", icon: "connect", hint: "Services Tern uses" },
  { id: "usage", label: "Usage & spend", icon: "chart", hint: "Model tokens and cost" },
  { id: "models", label: "Model connections", icon: "model", hint: "The model chat uses" },
  { id: "autonomy", label: "Unrestricted mode", icon: "bolt", hint: "Act without approvals" },
  { id: "voice", label: "Voice", icon: "speaker", hint: "How Tern talks back" },
  { id: "setup", label: "Workspace setup", icon: "settings", hint: "Project and synthetic demo data" },
];

export function Settings({
  section,
  onSection,
  onJobCreated,
  project,
  setProject,
}: {
  section: SettingsSection;
  onSection: (section: SettingsSection) => void;
  onJobCreated: (jobId: string) => void;
  project: string;
  setProject: (project: string) => void;
}) {
  return (
    <>
      <div className="page-heading">
        <h1 tabIndex={-1}>Settings</h1>
      </div>
      <div className="settings-layout">
        <nav className="settings-sections" aria-label="Settings sections">
          {SECTIONS.map((item) => (
            <button
              key={item.id}
              type="button"
              aria-current={section === item.id ? "page" : undefined}
              onClick={() => onSection(item.id)}
            >
              <Icon name={item.icon} />
              <span>
                {item.label}
                <small>{item.hint}</small>
              </span>
            </button>
          ))}
        </nav>
        <div className="settings-body">
          {section === "connectors" && (
            <section aria-labelledby="settings-connectors">
              <h2 id="settings-connectors" className="settings-title">Connectors</h2>
              <p className="settings-intro">
                Connect the apps you work in. {PRODUCT_NAME} can read from them when you ask, and use them to act for
                you. Anything that sends or changes something asks for your approval first, unless Unrestricted mode is on.
              </p>
              <ConnectorsPage project={project} />
            </section>
          )}
          {section === "autonomy" && (
            <section aria-labelledby="settings-autonomy">
              <h2 id="settings-autonomy" className="settings-title">Unrestricted mode</h2>
              <p className="settings-intro">
                Let {PRODUCT_NAME} work without asking for approvals. It is off by default and applies to this whole workspace.
              </p>
              <UnrestrictedMode />
            </section>
          )}
          {section === "connections" && (
            <section aria-labelledby="settings-connections">
              <h2 id="settings-connections" className="settings-title">Service health</h2>
              <p className="settings-intro">
                Connections are the outside services {PRODUCT_NAME} reads from and works in for you, such as your work
                email, project tracker, and supplier or document systems, and whether each one is connected.
              </p>
              <ConnectionsPanel />
            </section>
          )}
          {section === "usage" && (
            <section aria-labelledby="settings-usage">
              <UsagePage embedded />
            </section>
          )}
          {section === "models" && (
            <section aria-labelledby="settings-models">
              <h2 id="settings-models" className="settings-title">Model connections</h2>
              <p className="settings-intro">
                Choose the model {PRODUCT_NAME} uses to answer in chat. Test a connection first, then choose Use for chat.
                The change applies to the next message; no restart needed.
              </p>
              <ModelConnections />
            </section>
          )}
          {section === "voice" && (
            <section aria-labelledby="settings-voice">
              <h2 id="settings-voice" className="settings-title">Voice</h2>
              <p className="settings-intro">
                Choose whether {PRODUCT_NAME} talks back after you speak to it, and which voice it uses. Typed
                questions are never read aloud.
              </p>
              <VoiceSettings />
            </section>
          )}
          {section === "setup" && (
            <section aria-labelledby="settings-setup">
              <h2 id="settings-setup" className="settings-title">Workspace setup</h2>
              <Onboarding onJobCreated={onJobCreated} project={project} setProject={setProject} />
            </section>
          )}
        </div>
      </div>
    </>
  );
}
