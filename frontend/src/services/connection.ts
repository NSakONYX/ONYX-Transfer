import type { BackendView, EcosystemState, RemoteAccess } from "../types/backend";

const notices: Partial<Record<BackendView["status"], string>> = {
  starting: "Starting the local backend\u2026",
  reconnecting: "The connection to the local backend was lost. Reconnecting\u2026",
  disconnected: "The local backend is not running.",
  error: "The local backend stopped working.",
};

/** Why nothing reaches another device now, and what the user can do about it. */
export function closedNotice({ reason }: RemoteAccess, state: EcosystemState["state"] | undefined): string | null {
  if (reason === "locked") {
    return "All remote access is locked in ONYX Hub. Nothing is sent or received until you unlock it there. "
      + "Transfers that were stopped wait until you resume them.";
  }
  if (reason === null) return null;
  if (state === "waiting_for_approval") {
    return "ONYX Hub asks whether ONYX Transfer may take part. Until you decide there, nothing is sent or received.";
  }
  if (state === undefined) {
    return "ONYX Transfer is connected with ONYX Hub, but the part for it is missing or too old. Until that is repaired, nothing is "
      + "sent or received. You can also end the connection in the settings.";
  }
  return "ONYX Core does not answer, so ONYX Transfer cannot know whether remote access is locked. Until then nothing is sent "
    + "or received. Start ONYX Hub, or end the connection in the settings.";
}

/** The status shown above every page. A working connection needs none. */
export function connectionNotice(view: Pick<BackendView, "status" | "message">) {
  const text = view.status === "connected" ? null : view.message ?? notices[view.status];
  return text ? { text, failed: view.status === "error" } : null;
}
