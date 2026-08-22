const statusEl = document.getElementById("status");
const btn = document.getElementById("connect");

function render(res) {
  const connected = !!(res && res.connected);
  const connecting = !!(res && res.connecting);
  const lastError = (res && res.lastError) || "";

  if (connected) {
    statusEl.textContent = "Connected to aanya native host";
    statusEl.className = "ok";
    return;
  }
  if (connecting) {
    statusEl.textContent = "Connecting…";
    statusEl.className = "pending";
    return;
  }
  if (lastError) {
    statusEl.textContent = "Not connected — " + lastError;
    statusEl.className = "bad";
    return;
  }
  statusEl.textContent = "Not connected — click Connect";
  statusEl.className = "bad";
}

function refresh() {
  chrome.runtime.sendMessage({ type: "status" }, (res) => {
    if (chrome.runtime.lastError) {
      render({ connected: false, connecting: false, lastError: chrome.runtime.lastError.message });
      return;
    }
    render(res);
  });
  // Also mirror storage so a disconnect that happened while the popup was
  // closed still surfaces lastError even if the SW was restarted.
  chrome.storage.local.get(["connected", "connecting", "lastError"], (stored) => {
    if (!stored) return;
    // Prefer live SW status (refresh above); this is a fallback paint.
  });
}

btn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "connect" }, () => refresh());
});

refresh();
setInterval(refresh, 1500);
