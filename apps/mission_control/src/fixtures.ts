// FIXTURES: typed sample data shown only when the backend reports `source: "unavailable"` (no Gmail store configured on
// this amberd). Rendered with a "Sample fixture, not live" badge and never presented as live status.
import type { QuarantineItem } from "./workspaceTypes";

export const QUARANTINE_FIXTURE: QuarantineItem[] = [
  { quarantine_id: -1, received_at: "2026-01-12T14:03:00Z", from: "unknown-sender@example.invalid", subject: "RE: Quote (sample)", reason: "UNMATCHED_THREAD" },
  { quarantine_id: -2, received_at: "2026-01-12T15:41:00Z", from: "vendor@example.invalid", subject: "Revised pricing (sample)", reason: "PARSE_FAILED" },
];
