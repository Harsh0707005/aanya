/**
 * Aanya Bridge service worker — keeps a native-messaging port open (which
 * also keeps this MV3 worker alive) and routes commands between the Python
 * tool and either the tabs API or the page content script.
 */

const NATIVE_HOST = "com.aanya.browse_chrome";

let nativePort = null;
let connecting = false;
/** True only after the host has delivered at least one message on this port. */
let hostConfirmed = false;

function setStatus({ connected, connecting: isConnecting, lastError } = {}) {
  const patch = { lastChange: Date.now() };
  if (connected !== undefined) patch.connected = !!connected;
  if (isConnecting !== undefined) patch.connecting = !!isConnecting;
  if (lastError !== undefined) patch.lastError = lastError || "";
  chrome.storage.local.set(patch);
}

function connectNative() {
  if (nativePort || connecting) return;
  connecting = true;
  hostConfirmed = false;
  setStatus({ connected: false, connecting: true, lastError: "" });
  try {
    nativePort = chrome.runtime.connectNative(NATIVE_HOST);
  } catch (e) {
    connecting = false;
    nativePort = null;
    hostConfirmed = false;
    const msg = String(e && e.message ? e.message : e);
    setStatus({ connected: false, connecting: false, lastError: msg });
    console.error("connectNative failed", e);
    scheduleReconnect();
    return;
  }

  // Do NOT mark connected yet — connectNative() succeeds even when the host
  // manifest is missing; onDisconnect fires almost immediately with lastError
  // in that case. Wait for the first host message (or a clean disconnect).

  nativePort.onMessage.addListener((msg) => {
    if (!hostConfirmed) {
      hostConfirmed = true;
      connecting = false;
      setStatus({ connected: true, connecting: false, lastError: "" });
    }
    handleNativeMessage(msg).catch((err) => {
      try {
        nativePort.postMessage({
          id: msg && msg.id,
          ok: false,
          error: String(err && err.message ? err.message : err),
        });
      } catch (_) {
        /* port gone */
      }
    });
  });

  nativePort.onDisconnect.addListener(() => {
    const err =
      (chrome.runtime.lastError && chrome.runtime.lastError.message) || "";
    nativePort = null;
    connecting = false;
    hostConfirmed = false;
    setStatus({
      connected: false,
      connecting: false,
      lastError: err || "native host disconnected",
    });
    scheduleReconnect();
  });
}

let reconnectTimer = null;
function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectNative();
  }, 1500);
}

/** Wake a suspended MV3 service worker so native reconnect can run. */
function ensureReconnectAlarm() {
  try {
    chrome.alarms.create("aanya-reconnect", { periodInMinutes: 0.5 });
  } catch (e) {
    console.warn("alarms.create failed", e);
  }
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (!alarm || alarm.name !== "aanya-reconnect") return;
  if (!nativePort && !connecting) {
    connectNative();
  }
});

function postBack(msg) {
  if (!nativePort) return;
  try {
    nativePort.postMessage(msg);
  } catch (e) {
    console.error("postMessage failed", e);
  }
}

function isNormalTab(tab) {
  if (!tab || !tab.url) return false;
  const u = tab.url;
  return (
    !u.startsWith("chrome://") &&
    !u.startsWith("chrome-extension://") &&
    !u.startsWith("devtools://") &&
    !u.startsWith("about:")
  );
}

function waitTabComplete(tabId, timeoutMs) {
  return new Promise((resolve, reject) => {
    const start = Date.now();
    function check() {
      chrome.tabs.get(tabId, (tab) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
          return;
        }
        if (tab.status === "complete") {
          resolve(tab);
          return;
        }
        if (Date.now() - start > timeoutMs) {
          reject(new Error("timed out waiting for tab " + tabId + " to load"));
          return;
        }
        setTimeout(check, 150);
      });
    }
    check();
  });
}

async function ensureContentScript(tabId) {
  try {
    await chrome.tabs.sendMessage(tabId, { id: "__ping__", action: "ping", params: {} });
    return;
  } catch (_) {
    /* not injected yet */
  }
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["content.js"],
  });
}

async function sendToContent(tabId, msg) {
  await ensureContentScript(tabId);
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tabId, msg, (res) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      resolve(res);
    });
  });
}

async function activeTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tabs.length) throw new Error("no active tab");
  return tabs[0];
}

async function handleNativeMessage(msg) {
  if (!msg || typeof msg !== "object") return;
  const id = msg.id;
  const action = msg.action;
  const params = msg.params || {};

  try {
    let result;
    switch (action) {
      case "ping":
        result = { pong: true, extension: "Aanya Bridge" };
        break;

      case "open_tab": {
        const url = params.url;
        if (!url) throw new Error("url is required");
        const tab = await chrome.tabs.create({ url, active: true });
        const loaded = await waitTabComplete(tab.id, (params.timeout_seconds || 30) * 1000);
        result = { title: loaded.title || "", url: loaded.url || url, tabId: loaded.id };
        break;
      }

      case "navigate": {
        const url = params.url;
        if (!url) throw new Error("url is required");
        const tab = await activeTab();
        await chrome.tabs.update(tab.id, { url });
        const loaded = await waitTabComplete(tab.id, (params.timeout_seconds || 30) * 1000);
        result = { title: loaded.title || "", url: loaded.url || url, tabId: loaded.id };
        break;
      }

      case "list_tabs": {
        const tabs = (await chrome.tabs.query({})).filter(isNormalTab);
        result = {
          tabs: tabs.map((t, i) => ({
            index: i,
            tabId: t.id,
            title: t.title || "",
            url: t.url || "",
            active: !!t.active,
          })),
        };
        break;
      }

      case "switch_tab": {
        const tabs = (await chrome.tabs.query({})).filter(isNormalTab);
        let target = null;
        if (typeof params.index === "number") {
          target = tabs[params.index];
          if (!target) throw new Error("no tab at index " + params.index);
        } else if (params.url_substring) {
          const sub = String(params.url_substring).toLowerCase();
          target = tabs.find((t) => (t.url || "").toLowerCase().includes(sub));
          if (!target) throw new Error("no tab matching url substring: " + params.url_substring);
        } else {
          throw new Error("switch_tab requires index or url_substring");
        }
        await chrome.tabs.update(target.id, { active: true });
        if (target.windowId != null) {
          await chrome.windows.update(target.windowId, { focused: true });
        }
        result = { title: target.title || "", url: target.url || "", tabId: target.id };
        break;
      }

      case "close_tab": {
        const tabs = (await chrome.tabs.query({})).filter(isNormalTab);
        const idx = typeof params.index === "number" ? params.index : -1;
        const target = tabs[idx];
        if (!target) throw new Error("no tab at index " + params.index);
        await chrome.tabs.remove(target.id);
        result = { closed: true, tabId: target.id };
        break;
      }

      case "screenshot": {
        const dataUrl = await chrome.tabs.captureVisibleTab(null, { format: "png" });
        const base64 = (dataUrl || "").replace(/^data:image\/png;base64,/, "");
        result = { png_base64: base64, mime: "image/png" };
        break;
      }

      case "go_back": {
        const tab = await activeTab();
        await chrome.tabs.goBack(tab.id);
        result = { went_back: true, tabId: tab.id };
        break;
      }

      case "reload": {
        const tab = await activeTab();
        await chrome.tabs.reload(tab.id);
        const loaded = await waitTabComplete(tab.id, (params.timeout_seconds || 30) * 1000);
        result = { title: loaded.title || "", url: loaded.url || "", tabId: loaded.id };
        break;
      }

      case "get_url":
      case "get_title":
      case "click":
      case "type":
      case "press_key":
      case "extract_text":
      case "get_html":
      case "scroll":
      case "scroll_to":
      case "eval_js":
      case "wait_for": {
        const tab = await activeTab();
        if (!isNormalTab(tab)) {
          throw new Error(
            "active tab is not a normal web page (chrome:// and extension pages cannot be scripted)"
          );
        }
        const res = await sendToContent(tab.id, { id, action, params });
        if (!res) throw new Error("no response from content script (page may have navigated away)");
        if (!res.ok) {
          postBack({ id, ok: false, error: res.error || "content script error" });
          return;
        }
        result = res.result;
        break;
      }

      default:
        throw new Error("unknown action: " + action);
    }
    postBack({ id, ok: true, result });
  } catch (e) {
    postBack({
      id,
      ok: false,
      error: String(e && e.message ? e.message : e),
    });
  }
}

function currentStatus() {
  return {
    connected: !!(nativePort && hostConfirmed),
    connecting: !!(connecting || (nativePort && !hostConfirmed)),
  };
}

chrome.runtime.onInstalled.addListener(() => {
  ensureReconnectAlarm();
  chrome.tabs.create({ url: chrome.runtime.getURL("connect.html") });
});

chrome.runtime.onStartup.addListener(() => {
  ensureReconnectAlarm();
  connectNative();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "connect") {
    connectNative();
    chrome.storage.local.get(["lastError"], (stored) => {
      const st = currentStatus();
      sendResponse({
        ok: true,
        connected: st.connected,
        connecting: st.connecting,
        lastError: (stored && stored.lastError) || "",
      });
    });
    return true;
  }
  if (msg && msg.type === "status") {
    chrome.storage.local.get(["lastError", "connected", "connecting"], (stored) => {
      const st = currentStatus();
      sendResponse({
        connected: st.connected,
        connecting: st.connecting,
        lastError: (stored && stored.lastError) || "",
      });
    });
    return true;
  }
});

ensureReconnectAlarm();
connectNative();
