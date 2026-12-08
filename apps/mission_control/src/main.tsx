import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { SessionGate } from "./SessionGate";
import "./design.css";
import "./pages.css";
import "./shell/shell.css";
import "./conversation/chat.css";
import "./activity/activity.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <SessionGate><App /></SessionGate>
  </StrictMode>,
);
