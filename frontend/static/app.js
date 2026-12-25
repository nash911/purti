const statusLine = document.getElementById("status");

async function checkHealth() {
  const apiUrl = window.PURTI_CONFIG?.PUBLIC_API_URL;
  if (!apiUrl) {
    statusLine.textContent = "";
    return;
  }
  try {
    const response = await fetch(`${apiUrl.replace(/\/$/, "")}/health`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const health = await response.json();
    statusLine.textContent =
      health.db === "ok" ? "Service is running." : "Service is running with limited memory.";
  } catch {
    statusLine.textContent = "Service is not reachable right now.";
  }
}

checkHealth();
