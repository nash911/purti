export const voiceUrl = (window.PURTI_CONFIG?.PUBLIC_VOICE_WS_URL || "ws://localhost:8001").replace(/\/$/, "");

// Kept in this browser, so Purti remembers a returning visitor and nobody else can see it.
export function sessionId() {
  let id = localStorage.getItem("purti-session");
  if (!id) {
    id = crypto.randomUUID();
    localStorage.setItem("purti-session", id);
  }
  return id;
}

export function visitorRequest(path = "", options = {}) {
  return fetch(`${voiceUrl.replace(/^ws/, "http")}/visitors/${sessionId()}${path}`, options);
}
