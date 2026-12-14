'use strict';

const {
  app,
  BrowserWindow,
  ipcMain,
  Menu,
  shell,
  dialog,
  nativeTheme,
  screen,
  powerMonitor,
  globalShortcut,
  systemPreferences,
  protocol,
  desktopCapturer,
  session,
  nativeImage,
} = require('electron');
const path = require('path');
const { deviceWord } = require('./lib/device-word');
const os = require('os');
const fs = require('fs');

const settingsLib = require('./lib/settings');
const profile = require('./lib/profile');
const updaterLib = require('./lib/updater');
const { createDeviceBridge } = require('./lib/device-bridge');
const { createDeviceLink } = require('./lib/device-link');
const { installLearnMode } = require('./lib/learn-window');
const { installListenMode } = require('./lib/listen-window');
const { createElectronEyes } = require('./lib/linux/electron-eyes');
const { bootstrapFromRepoEnv } = require('./lib/dotenv-read');
const { createApiClient, createAuthState, ApiError } = require('./lib/api');
const { streamAsk } = require('./lib/sse');
const { createTurnStreams } = require('./lib/turn-stream');

/** This computer's id on the device link, or '' before the link exists. */
function thisDeviceId() {
  try {
    const st = deviceLink && deviceLink.status ? deviceLink.status() : null;
    return (st && (st.deviceId || st.device_id)) || '';
  } catch { return ''; }
}
const mediaProtocol = require('./lib/media-protocol');

// Inline images/videos in the chat stream through aanya-media:// (see the
// module). Schemes must be declared privileged before the app is ready.
mediaProtocol.registerMediaScheme(protocol);
const { createLogStream } = require('./lib/logs');
const { createWsClient } = require('./lib/wsclient');
const sessionStore = require('./lib/session');
const panelLayout = require('./lib/panel-layout');
const viewerLib = require('./lib/viewer');
const localPaths = require('./lib/local-paths');
const { createBrowserTools } = require('./lib/device-browser');
let userBrowser = null; // only used to open aanya's browser for the person
const walkthroughState = require('./lib/walkthrough-state');
const onboardingState = require('./lib/onboarding-state');
const { createNotchController } = require('./lib/notch-window');
const { createDictation, createAppleHelperLocator, createModelLoader } = require('./lib/dictation');
const { registerDictationIpc } = require('./lib/dictation-ipc');
const { createMoonshine, modelPresent: sttModelPresent } = require('./lib/stt-moonshine');
const { voiceAvailability } = require('./lib/wake-onnx');

// Bundled per-version walkthroughs, generated from website/data/release-notes.json
// by scripts/build-walkthroughs.js. Missing or malformed data degrades to "no
// version has a walkthrough" — it must never stop the app from launching.
let walkthroughBundle = null;
try {
  walkthroughBundle = require('./lib/walkthroughs.json');
} catch (err) {
  console.error('[walkthrough] no bundled walkthroughs:', err && err.message ? err.message : err);
}
const {
  createAuthManager,
  parseAuthDeepLinkParams,
  sameAccount,
  WEBSITE_SIGNUP_URL,
  PROTOCOL_SCHEME,
  LIVE_SERVER_DEFAULT,
} = require('./lib/auth');

// A main-process exception must never put Electron's own error dialog (with a
// stack trace) in front of a user. Log it and keep running; each subsystem
// already degrades on its own.
process.on('uncaughtException', (err) => {
  try { console.error('[main] uncaught exception:', err && err.stack ? err.stack : err); } catch { /* ignore */ }
});
process.on('unhandledRejection', (reason) => {
  try { console.error('[main] unhandled rejection:', reason && reason.stack ? reason.stack : reason); } catch { /* ignore */ }
});

/** System Settings → Privacy & Security → Microphone. */
const MIC_SETTINGS_URL = 'x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone';
/** System Settings → Privacy & Security → Screen & System Audio Recording. */
const SCREEN_SETTINGS_URL = 'x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture';

/** Public release feed — main-process only; never sent to the renderer. */
const UPDATE_FEED_URL =
  'https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop/latest.json';

// macOS overlay scrollbars ignore CSS styling and follow the system (light)
// appearance regardless of nativeTheme.themeSource — disable them so the
// app's styled ::-webkit-scrollbar / scrollbar-color rules always apply.
if (process.platform === 'darwin') {
  app.commandLine.appendSwitch('disable-features', 'OverlayScrollbar');
}
if (process.platform === 'linux') {
  // Run natively on Wayland when the session is Wayland (X11 otherwise), and
  // let desktopCapturer / getDisplayMedia use the PipeWire portal there —
  // that is what screen capture and teach mode need on a Wayland desktop.
  app.commandLine.appendSwitch('ozone-platform-hint', 'auto');
  app.commandLine.appendSwitch('enable-features', 'WebRTCPipeWireCapturer');
}

const DESKTOP_DIR = __dirname;
const ICON_PATH = path.join(DESKTOP_DIR, 'assets', 'icon-1024.png');

const {
  UPLOAD_MAX_BYTES,
  ATTACH_FILE_EXTENSIONS,
  describeUploadErrorBody,
  humanizeUploadError,
  looksLikeImageName,
} = require('./lib/attachments');

let mainWindow = null;
let settings = null;
let saveWindowTimer = null;
let healthTimer = null;
let updater = null;
let deviceBridge = null;
let deviceLink = null;
let learnMode = null; // learn mode (teach by demonstration) — lib/learn-window.js
let listenMode = null; // listening to meetings and conversations — lib/listen-window.js
let notchController = null;
let dictationActive = false;
let quitting = false;
const streams = new Map(); // requestId -> AbortController
const logStreams = new Map(); // streamId -> AbortController (command-log SSE)
const authState = createAuthState();

/** Buffered deep-link URL delivered before the window exists (macOS cold start). */
let pendingDeepLink = null;
let authManager = null;
/**
 * Startup's first auth resolve. The window is shown BEFORE it finishes (a slow
 * or captive network must not leave the app invisible); auth:status and deep
 * links wait on it instead. Null until whenReady starts it.
 * @type {Promise<void>|null}
 */
let authReady = null;
let authResolved = false;
/** IPC, menu and auth manager are wired: a window may be (re)created now. */
let appStarted = false;
/** createWindow() ran and its page has not shown yet. */
let mainWindowLoading = false;
/** Menu actions that arrived with no main window; replayed once it shows. */
const pendingMenuActions = [];
/** "aanya needs your microphone" was shown for the current denial. */
let micDialogShown = false;
let micDialogOpen = false;
/**
 * Why the user is signed out, when it was NOT their own doing: 'expired' when a
 * stored/active session was rejected (401/403). lib/auth.js clears the session
 * silently, so without this the renderer just lands on the sign-in screen with
 * no explanation. Cleared by a successful sign-in, deep-link, a resolve() that
 * finds a session/legacy, and a deliberate sign-out.
 * @type {'expired'|null}
 */
let sessionEndedReason = null;

// Explicit profile dirs BEFORE requestSingleInstanceLock — packaged and
// dev must not share Application Support (SingletonLock collision).
const APP_DATA_DIR = app.getPath('appData');
profile.migrateLegacyDevProfile({
  appDataDir: APP_DATA_DIR,
  isPackaged: app.isPackaged,
});
app.setPath('userData', profile.resolveUserDataPath(APP_DATA_DIR, app.isPackaged));

// Did this profile already exist before this launch? Captured here, BEFORE
// ensureSettings() can create settings.json for a first run: this is what
// separates "freshly downloaded, show nothing" from "already installed, and
// has just updated onto this version". See lib/walkthrough-state.js.
const PROFILE_EXISTED_AT_LAUNCH = fs.existsSync(settingsLib.settingsPath(app.getPath('userData')));

/** Route a deep link: now if the window is up, else after it shows. */
function routeDeepLink(url) {
  if (appStarted && mainWindow && !mainWindow.isDestroyed() && !mainWindowLoading) {
    handleDeepLink(url);
  } else {
    pendingDeepLink = url;
  }
  showMainWindow();
}

// Register open-url at top level BEFORE whenReady — macOS can deliver the URL
// before the app is ready on a cold start via aanya://…
app.on('open-url', (event, url) => {
  event.preventDefault();
  routeDeepLink(url);
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', (_event, argv) => {
    const urlArg = (argv || []).find((a) => typeof a === 'string' && a.startsWith(PROTOCOL_SCHEME + '://'));
    if (urlArg) routeDeepLink(urlArg);
    else showMainWindow();
  });
}

/**
 * Bring the main window to the front, creating it if it was closed.
 *
 * Do NOT decide this with BrowserWindow.getAllWindows(): with voice on, the
 * hidden mic-capture window and the notch window always exist, so "no
 * windows" never happens and a closed main window could never come back.
 */
function showMainWindow() {
  if (!appStarted) return;
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  if (!mainWindowLoading && !mainWindow.isVisible()) mainWindow.show();
  mainWindow.focus();
}

function userDataPath() {
  return app.getPath('userData');
}

function ensureSettings() {
  if (settings) return settings;
  const existing = settingsLib.load(userDataPath(), {
    preferDark: nativeTheme.shouldUseDarkColors,
  });
  const themeMigrated = !!existing.__themeMigrated;
  delete existing.__themeMigrated;
  const file = settingsLib.settingsPath(userDataPath());
  const firstRun = !fs.existsSync(file);
  if (firstRun || !existing.token) {
    const boot = bootstrapFromRepoEnv(DESKTOP_DIR);
    if (!existing.token && boot.token) existing.token = boot.token;
    if (firstRun) {
      // Packaged install handed to a website user → live server.
      // Dev/`electron .` keeps the localhost default from the repo .env port.
      if (app.isPackaged) {
        existing.serverUrl = LIVE_SERVER_DEFAULT;
      } else {
        existing.serverUrl = `http://127.0.0.1:${boot.port}`;
      }
    }
    settingsLib.save(userDataPath(), existing);
  }
  // Packaged builds always pin the live server — a stale/missing value in an
  // existing profile must never point anywhere else.
  if (app.isPackaged && existing.serverUrl !== LIVE_SERVER_DEFAULT) {
    existing.serverUrl = LIVE_SERVER_DEFAULT;
    settingsLib.save(userDataPath(), existing);
  }
  // Persist a one-time resolution of a retired 'system' (or any other
  // non-concrete) theme so the next launch does not migrate again.
  if (themeMigrated) settingsLib.save(userDataPath(), existing);
  settings = existing;
  return settings;
}

function persistSettings() {
  settingsLib.save(userDataPath(), settings);
}

/**
 * Scratch dir for "Open in default app" (files:open). Lives inside THIS
 * profile's userData — not the shared OS temp dir — so two instances (dev +
 * packaged, or a test profile) can never wipe each other's files, and it
 * is cleared at launch so nothing lingers past a session.
 */
function openTempRoot() {
  const dir = path.join(userDataPath(), 'open-tmp');
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return dir;
}
function clearOpenTemp() {
  try {
    fs.rmSync(path.join(userDataPath(), 'open-tmp'), { recursive: true, force: true });
  } catch { /* best-effort */ }
}

/**
 * Effective settings for API/WS/SSE clients: session token wins over the
 * legacy master token in settings.json. lib/api.js, lib/wsclient.js and
 * lib/sse.js need NO changes — they already read getSettings().token.
 */
function getSettings() {
  const s = ensureSettings();
  const sessionTok = authManager ? authManager.getSessionToken() : null;
  if (sessionTok) {
    return { ...s, token: sessionTok };
  }
  return s;
}

function getLegacyToken() {
  ensureSettings();
  return String((settings && settings.token) || '').trim();
}

/** The bundled tour for a version, or null when that version has none. */
function walkthroughFor(version) {
  const versions = walkthroughBundle && walkthroughBundle.versions;
  if (!versions || typeof versions !== 'object') return null;
  const tour = versions[version];
  if (!tour || !Array.isArray(tour.steps) || !tour.steps.length) return null;
  return tour;
}

let walkthroughLaunch = null;

/**
 * Decide once per launch whether THIS profile gets the current version's
 * walkthrough, and record the visit.
 *
 * The state file is written here and now: a version is marked seen the moment
 * we decide to show it, so quitting or crashing mid-tour can never make the
 * tour come back on its own. A launch that shows nothing still records the
 * version, so the next launch reads it as "same version".
 */
function prepareWalkthrough() {
  let decision = { show: false, reason: 'unavailable', previousVersion: null };
  try {
    const currentVersion = app.getVersion();
    const tour = walkthroughFor(currentVersion);
    const state = walkthroughState.loadState(userDataPath());
    const result = walkthroughState.decide({
      currentVersion,
      state,
      hasWalkthrough: !!tour,
      profileExisted: PROFILE_EXISTED_AT_LAUNCH,
    });
    walkthroughState.saveState(userDataPath(), result.nextState);
    decision = {
      show: !!tour && result.show,
      reason: result.reason,
      previousVersion: result.previousVersion,
    };
    console.error(
      `[walkthrough] ${currentVersion}: show=${decision.show} reason=${result.reason} ` +
      `previous=${result.previousVersion || 'none'} profileExisted=${PROFILE_EXISTED_AT_LAUNCH}`
    );
  } catch (err) {
    console.error('[walkthrough] could not prepare:', err && err.message ? err.message : err);
  }
  walkthroughLaunch = decision;
  return decision;
}

const api = createApiClient({
  getSettings,
  authState,
});

let wsClient = null;

function sendToRenderer(channel, payload) {
  const ready = mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents;
  if (channel === 'menu:action') {
    // A menu item (Settings…, New Chat, Sign Out…) must still work after the
    // main window was closed: bring it back and deliver once it has loaded.
    if (ready && !mainWindowLoading) {
      mainWindow.webContents.send(channel, payload);
      showMainWindow();
    } else {
      pendingMenuActions.push(payload);
      showMainWindow();
    }
    return;
  }
  if (ready) {
    mainWindow.webContents.send(channel, payload);
  }
}

/** Auth status as the renderer sees it: lib/auth's payload + why-signed-out. */
function authPayload(status) {
  const st = status || { mode: 'none' };
  // The reason only means something while signed out; any signed-in payload
  // (fresh login, deep link, resolved session/legacy) carries none.
  return { ...st, reason: st.mode === 'none' ? sessionEndedReason : null };
}

/** The session token currently stored on disk (null if none / unreadable). */
function storedSessionToken() {
  try {
    const stored = sessionStore.load(userDataPath());
    return stored && stored.token ? stored.token : null;
  } catch {
    return null;
  }
}

/**
 * authManager.resolve() that also records WHY we ended up signed out. resolve()
 * clears a stored session on a 401 and falls through to legacy/none, so "there
 * was a stored session before, and now mode is none" is exactly "it expired".
 */
async function resolveAuthTracked() {
  // A session file the keychain would not open (typically after an update
  // changed the app's signature) also counts: the user was signed in, and is
  // now asked to sign in again with an explanation, not a silent blank form.
  let unreadable = false;
  try { unreadable = sessionStore.hasUnreadable(userDataPath()); } catch { unreadable = false; }
  const hadStoredSession = !!storedSessionToken() || unreadable;
  const st = await authManager.resolve();
  if (st.mode === 'none') {
    if (hadStoredSession) sessionEndedReason = 'expired';
  } else {
    sessionEndedReason = null;
  }
  return st;
}

function onAuthChanged(status) {
  // The token and/or admin bit may have changed: a running log stream is
  // now authenticated as the wrong person. The renderer restarts it.
  abortAllLogStreams();
  sendToRenderer('auth:changed', authPayload(status));
  buildMenu();
  syncWsForAuth(status);
  syncDeviceLinkForAuth(status);
  syncDeviceBridgeForAuth(status);
  syncVoiceForAuth();
}

/**
 * Voice talks to the brain with the account's token. On sign-in, sign-out,
 * expiry or a renewed token the engine is stopped and (if voice is on and
 * someone is signed in) started again — never left running on a stale token,
 * and never listening while signed out.
 */
function syncVoiceForAuth() {
  try {
    if (notchController) notchController.syncAuth();
  } catch (err) {
    try { console.error('[voice] auth sync failed:', err && err.message); } catch { /* ignore */ }
  }
}

/** What the voice engine signs its requests with (see getNotch). */
function voiceAuth() {
  const st = authManager ? authManager.status() : { mode: 'none' };
  const signedIn = authResolved && !!st && st.mode !== 'none';
  let token = '';
  if (signedIn && st.mode === 'session') token = authManager.getSessionToken() || '';
  else if (signedIn && st.mode === 'legacy') token = getLegacyToken();
  return {
    signedIn,
    token: String(token || '').trim(),
    serverUrl: String((ensureSettings() && settings.serverUrl) || '').replace(/\/+$/, ''),
  };
}

/**
 * macOS has the microphone off for aanya. Said once per denial, in plain
 * words, with a way to fix it; voice starts by itself once it is allowed
 * (recheckMic on app focus).
 */
function onMicDenied(info) {
  if (micDialogShown || micDialogOpen || quitting) return;
  micDialogShown = true;
  micDialogOpen = true;
  const restricted = info && info.status === 'restricted';
  const opts = {
    type: 'warning',
    message: 'aanya needs your microphone to hear you',
    detail: restricted
      ? `Voice is on, but this ${deviceWord()} does not allow aanya to use the microphone (it may be managed by your organization or Screen Time).`
      : 'Voice is on, but the microphone is turned off for aanya. Click Open Settings, turn on aanya in the list, then come back. aanya will start listening by itself.',
    buttons: restricted ? ['OK'] : ['Open Settings', 'Not Now'],
    defaultId: 0,
    cancelId: restricted ? 0 : 1,
    noLink: true,
  };
  const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
  const shown = parent ? dialog.showMessageBox(parent, opts) : dialog.showMessageBox(opts);
  Promise.resolve(shown).then((res) => {
    if (!restricted && res && res.response === 0) {
      shell.openExternal(MIC_SETTINGS_URL).catch(() => {});
    }
  }).catch(() => {}).finally(() => {
    micDialogOpen = false;
  });
}

/** Coming back to the app: maybe the microphone was just allowed. */
function recheckVoiceMic() {
  try {
    if (notchController && notchController.recheckMic()) micDialogShown = false;
  } catch { /* ignore */ }
}

/**
 * Legacy SSH reverse-tunnel bridge — OPT-IN only.
 *
 * The SSH path requires a hand-enrolled public key on aanya-server plus
 * Remote Login on the Mac, so it must NEVER be on a normal user's critical
 * path. It stays for already-enrolled setups and debugging.
 *
 *   AANYA_DESKTOP_BRIDGE_SSH=1  → allow the SSH tunnel (when signed in)
 *   AANYA_DESKTOP_BRIDGE=0      → hard off for BOTH the SSH tunnel and the
 *                                 app-native WebSocket device link
 *
 * The default transport is the app-native WebSocket link (device-link.js),
 * which needs no env var and no setup beyond signing in.
 */
function deviceBridgeAllowed() {
  if (String(process.env.AANYA_DESKTOP_BRIDGE || '').trim() === '0') return false;
  return String(process.env.AANYA_DESKTOP_BRIDGE_SSH || '').trim() === '1';
}

/** App-native WS link — default path; no env-var prerequisite. */
function deviceLinkAllowed() {
  return String(process.env.AANYA_DESKTOP_BRIDGE || '').trim() !== '0';
}

function syncDeviceLinkForAuth(status) {
  if (!deviceLink) return;
  try {
    const signedIn = status && status.mode && status.mode !== 'none';
    if (deviceLinkAllowed() && signedIn) {
      try {
        deviceLink.start();
      } catch (err) {
        try {
          console.error('[device-link] start failed:', err && err.message);
        } catch { /* ignore */ }
      }
    } else {
      try {
        deviceLink.stop();
      } catch { /* ignore */ }
    }
  } catch (err) {
    try {
      console.error('[device-link] sync failed:', err && err.message);
    } catch { /* ignore */ }
  }
}

function syncDeviceBridgeForAuth(status) {
  if (!deviceBridge) return;
  try {
    const signedIn = status && status.mode && status.mode !== 'none';
    if (deviceBridgeAllowed() && signedIn) {
      Promise.resolve(deviceBridge.start()).catch((err) => {
        try {
          console.error('[device-bridge] start failed:', err && err.message);
        } catch { /* ignore */ }
      });
    } else {
      Promise.resolve(deviceBridge.stop({ unregister: true })).catch(() => {});
    }
  } catch (err) {
    try {
      console.error('[device-bridge] sync failed:', err && err.message);
    } catch { /* ignore */ }
  }
}

/** Bounded flush on quit — never hang shutdown waiting on unregister/ssh/ws. */
function stopDeviceBridgeOnQuit() {
  // App-native link first — terminate the socket synchronously so it cannot
  // outlive the process (same orphan standard as the SSH tunnel).
  try {
    if (deviceLink && typeof deviceLink.stopNow === 'function') {
      deviceLink.stopNow();
    } else if (deviceLink) {
      deviceLink.stop();
    }
  } catch {
    /* ignore */
  }
  if (!deviceBridge) return;
  // Sync SIGKILL of the reverse tunnel first: Electron's before-quit path is
  // not reliable under SIGTERM, and the async stop() below can be raced by
  // process exit. device-bridge also installs its own signal handlers; this
  // is belt-and-suspenders for the graceful-quit path.
  try {
    if (deviceBridge._internals && typeof deviceBridge._internals.killTunnelNow === 'function') {
      deviceBridge._internals.killTunnelNow();
    }
  } catch {
    /* ignore */
  }
  try {
    const p = Promise.resolve(deviceBridge.stop({ unregister: true }));
    const timeout = new Promise((resolve) => setTimeout(resolve, 1500));
    Promise.race([p, timeout]).catch(() => {});
  } catch {
    /* ignore */
  }
}

function syncWsForAuth(status) {
  if (!wsClient) return;
  if (!status || status.mode === 'none') {
    wsClient.disconnect();
    sendToRenderer('ws:state', { state: 'disabled' });
    return;
  }
  if (status.reachable === false) {
    // Keep disconnected while offline with a stored session; UI offers retry.
    wsClient.disconnect();
    return;
  }
  api.resetAuth();
  wsClient.reconnectNow();
}

function handleSessionExpired() {
  if (!authManager) return;
  if (authManager.status().mode !== 'session') return;
  // Set BEFORE clearing: clearSessionIfSession() emits auth:changed
  // synchronously, and that payload must already carry the reason.
  sessionEndedReason = 'expired';
  authManager.clearSessionIfSession();
  // clearSessionIfSession already emits via onChanged
}

function bgForTheme(theme) {
  const effective = resolveTheme(theme);
  return effective === 'light' ? '#ffffff' : '#0b0c0e';
}

function resolveTheme(theme) {
  const t = theme || (settings && settings.theme) || 'light';
  if (t === 'dark') return 'dark';
  if (t === 'light') return 'light';
  // Legacy 'system' (or anything else) must never reach the renderer as
  // undefined. Map it to whatever the OS is using right now.
  return nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
}

function emitEffectiveTheme() {
  sendToRenderer('theme:effective', { effective: resolveTheme(settings && settings.theme) });
}

function validateBounds(bounds) {
  if (!bounds || typeof bounds !== 'object') return null;
  const { x, y, width, height } = bounds;
  if (![width, height].every((n) => typeof n === 'number' && n > 0)) return null;
  const displays = screen.getAllDisplays();
  const w = Math.max(720, Math.round(width));
  const h = Math.max(480, Math.round(height));
  if (typeof x !== 'number' || typeof y !== 'number') {
    return { width: w, height: h };
  }
  const rect = { x: Math.round(x), y: Math.round(y), width: w, height: h };
  const intersects = displays.some((d) => {
    const b = d.bounds;
    return (
      rect.x < b.x + b.width &&
      rect.x + rect.width > b.x &&
      rect.y < b.y + b.height &&
      rect.y + rect.height > b.y
    );
  });
  return intersects ? rect : { width: w, height: h };
}

function scheduleSaveWindow() {
  if (saveWindowTimer) clearTimeout(saveWindowTimer);
  saveWindowTimer = setTimeout(() => {
    saveWindowTimer = null;
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const b = mainWindow.getBounds();
    settings.window = { x: b.x, y: b.y, width: b.width, height: b.height };
    persistSettings();
  }, 300);
}

function createWindow() {
  ensureSettings();
  const bounds = validateBounds(settings.window) || { width: 1180, height: 760 };
  const winOpts = {
    width: bounds.width,
    height: bounds.height,
    minWidth: 720,
    minHeight: 480,
    titleBarStyle: 'hiddenInset',
    // y 16 puts the buttons' centre on the 48px header's centre line (24px),
    // level with the header's own icons. Measured at y 14: buttons 21.75, icons 23.75.
    trafficLightPosition: { x: 14, y: 16 },
    backgroundColor: bgForTheme(settings.theme),
    show: false,
    webPreferences: {
      preload: path.join(DESKTOP_DIR, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: true,
    },
  };
  if (typeof bounds.x === 'number' && typeof bounds.y === 'number') {
    winOpts.x = bounds.x;
    winOpts.y = bounds.y;
  }

  mainWindow = new BrowserWindow(winOpts);
  mainWindowLoading = true;
  mainWindow.loadFile(path.join(DESKTOP_DIR, 'renderer', 'index.html'));

  mainWindow.once('ready-to-show', () => {
    mainWindowLoading = false;
    if (!mainWindow || mainWindow.isDestroyed()) return;
    mainWindow.show();
    mainWindow.focus();
    emitEffectiveTheme();
    pushHealth();
    if (pendingDeepLink) {
      const url = pendingDeepLink;
      pendingDeepLink = null;
      handleDeepLink(url);
    }
    while (pendingMenuActions.length) {
      sendToRenderer('menu:action', pendingMenuActions.shift());
    }
  });

  mainWindow.on('resize', scheduleSaveWindow);
  mainWindow.on('move', scheduleSaveWindow);
  // Coming back to the app is a good moment to look for a release. Wired here
  // (not once after updater.start()) so a window re-created via `activate`
  // keeps it; `updater` is null-safe and the check is throttled inside it.
  mainWindow.on('focus', () => {
    try { if (updater) updater.notifyActive(); } catch { /* best-effort */ }
  });
  mainWindow.on('closed', () => {
    mainWindow = null;
    mainWindowLoading = false;
    // A second (notch) window would otherwise keep window-all-closed from
    // firing under AANYA_DESKTOP_QUIT_ON_CLOSE=1, leaving the app unquittable.
    if (process.platform !== 'darwin' || process.env.AANYA_DESKTOP_QUIT_ON_CLOSE === '1') {
      app.quit();
    }
  });

  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (e) => {
    e.preventDefault();
  });
}

function buildMenu() {
  const isMac = process.platform === 'darwin';
  const theme = resolveTheme(settings && settings.theme);
  const auth = authManager ? authManager.status() : { mode: 'none' };
  const signedIn = auth.mode === 'session' || auth.mode === 'legacy';
  const emailLabel = (auth.user && (auth.user.email || auth.user.display_name)) || '';

  const accountItems = [];
  if (signedIn) {
    if (emailLabel) {
      accountItems.push({ label: emailLabel, enabled: false });
    }
    accountItems.push({
      label: 'Sign Out',
      click: () => sendToRenderer('menu:action', 'sign-out'),
    });
    accountItems.push({ type: 'separator' });
  }

  const template = [
    ...(isMac
      ? [{
          label: app.name,
          submenu: [
            { role: 'about' },
            {
              label: 'Check for Updates…',
              click: () => sendToRenderer('menu:action', 'check-updates'),
            },
            {
              label: "What's New…",
              click: () => sendToRenderer('menu:action', 'whats-new'),
            },
            {
              label: 'Set Up aanya…',
              enabled: signedIn,
              click: () => sendToRenderer('menu:action', 'setup'),
            },
            { type: 'separator' },
            ...accountItems,
            {
              label: 'Settings…',
              accelerator: 'CmdOrCtrl+,',
              click: () => sendToRenderer('menu:action', 'settings'),
            },
            { type: 'separator' },
            { role: 'services' },
            { type: 'separator' },
            { role: 'hide' },
            { role: 'hideOthers' },
            { role: 'unhide' },
            { type: 'separator' },
            { role: 'quit' },
          ],
        }]
      : []),
    {
      label: 'File',
      submenu: [
        ...(!isMac
          ? [
              ...accountItems,
              {
                label: 'Check for Updates…',
                click: () => sendToRenderer('menu:action', 'check-updates'),
              },
              {
                label: "What's New…",
                click: () => sendToRenderer('menu:action', 'whats-new'),
              },
              {
                label: 'Set Up aanya…',
                enabled: signedIn,
                click: () => sendToRenderer('menu:action', 'setup'),
              },
              {
                label: 'Settings…',
                accelerator: 'CmdOrCtrl+,',
                click: () => sendToRenderer('menu:action', 'settings'),
              },
              { type: 'separator' },
            ]
          : []),
        // aanya's own browser (her Chrome/Edge profile) exists on every platform.
        {
          label: 'Open aanya’s Browser',
          click: () => sendToRenderer('menu:action', 'open-browser'),
        },
        {
          label: 'Start or Stop Listening',
          accelerator: 'Shift+CmdOrCtrl+Y',
          registerAccelerator: false,   // lib/listen-window.js owns the key itself
          click: () => { if (listenMode) listenMode.toggle().catch(() => {}); },
        },
        { type: 'separator' },
        isMac ? { role: 'close' } : { role: 'quit' },
      ],
    },
    { role: 'editMenu' },
    {
      label: 'View',
      submenu: [
        {
          label: 'Toggle Sidebar',
          accelerator: 'CmdOrCtrl+\\',
          click: () => sendToRenderer('menu:action', 'toggle-sidebar'),
        },
        {
          label: 'Toggle Activity',
          accelerator: 'Shift+CmdOrCtrl+A',
          click: () => sendToRenderer('menu:action', 'toggle-activity'),
        },
        {
          label: 'Toggle Office',
          accelerator: 'Shift+CmdOrCtrl+O',
          click: () => sendToRenderer('menu:action', 'toggle-office'),
        },
        { type: 'separator' },
        {
          label: 'Theme',
          submenu: [
            {
              label: 'Dark',
              type: 'radio',
              checked: theme === 'dark',
              click: () => applyThemeSetting('dark'),
            },
            {
              label: 'Light',
              type: 'radio',
              checked: theme === 'light',
              click: () => applyThemeSetting('light'),
            },
          ],
        },
        { type: 'separator' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { role: 'resetZoom' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
        ...(!app.isPackaged
          ? [{ type: 'separator' }, { role: 'toggleDevTools' }]
          : []),
      ],
    },
    {
      label: 'Chat',
      submenu: [
        {
          label: 'New Chat',
          accelerator: 'CmdOrCtrl+N',
          click: () => sendToRenderer('menu:action', 'new-chat'),
        },
        {
          label: 'Rename…',
          accelerator: 'Shift+CmdOrCtrl+R',
          click: () => sendToRenderer('menu:action', 'rename-current'),
        },
        {
          label: 'Delete…',
          accelerator: 'CmdOrCtrl+Backspace',
          click: () => sendToRenderer('menu:action', 'delete-current'),
        },
        { type: 'separator' },
        {
          label: 'Focus Search',
          accelerator: 'CmdOrCtrl+K',
          click: () => sendToRenderer('menu:action', 'focus-search'),
        },
        {
          label: 'Focus Composer',
          accelerator: 'CmdOrCtrl+L',
          click: () => sendToRenderer('menu:action', 'focus-composer'),
        },
      ],
    },
    { role: 'windowMenu' },
    {
      role: 'help',
      submenu: [
        {
          label: 'aanya Website',
          click: async () => {
            await shell.openExternal('https://doitaanya.com');
          },
        },
      ],
    },
  ];

  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function applyThemeSetting(theme) {
  const concrete = resolveTheme(theme);
  nativeTheme.themeSource = concrete;
  settings.theme = concrete;
  persistSettings();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(bgForTheme(concrete));
  }
  emitEffectiveTheme();
  buildMenu();
  sendToRenderer('settings:changed', settingsForRenderer());
}

// Reconnect the two live sockets right now instead of waiting out their
// backoff / dead-watch. The same thing the wake-from-sleep hook does; a
// network coming back (a hotspot reassigning its address, Retry pressed)
// is the same situation.
function nudgeSockets(reason) {
  try { if (wsClient && authManager && authManager.status().mode !== 'none') wsClient.nudge(); } catch { /* ignore */ }
  try { if (deviceLink) deviceLink.nudge(reason); } catch { /* ignore */ }
}

async function pushHealth() {
  const h = await api.health();
  sendToRenderer('server:health', h);
  if (!h.ok) {
    if (!healthTimer) {
      healthTimer = setInterval(() => {
        pushHealth();
      }, 10000);
    }
  } else if (healthTimer) {
    // The server is reachable again after a stretch when it was not: the
    // sockets that dropped meanwhile may be mid-backoff or half-open.
    clearInterval(healthTimer);
    healthTimer = null;
    nudgeSockets('server reachable again');
  }
  return h;
}

function registerIpc() {
  ipcMain.handle('api:request', async (_e, payload) => {
    if (!payload || typeof payload !== 'object') throw serializeErr(new ApiError({ kind: 'http', message: 'bad payload', raw: '' }));
    const { method, path: p, query, body } = payload;
    const allowed = new Set(['method', 'path', 'query', 'body']);
    for (const k of Object.keys(payload)) {
      if (!allowed.has(k)) throw serializeErr(new ApiError({ kind: 'http', message: `unknown field: ${k}`, raw: '' }));
    }
    try {
      return await api.request({ method, path: p, query, body });
    } catch (err) {
      if (err instanceof ApiError && err.kind === 'auth' && authManager
          && authManager.status().mode === 'session') {
        handleSessionExpired();
      }
      throw serializeErr(err);
    }
  });

  ipcMain.handle('stream:start', async (_e, payload) => {
    if (!payload || typeof payload !== 'object') throw new Error('bad payload');
    const { requestId, conversationId, text, attachments, editOf } = payload;
    if (typeof requestId !== 'string' || !requestId) throw new Error('requestId required');
    if (typeof conversationId !== 'string') throw new Error('conversationId required');
    if (typeof text !== 'string') throw new Error('text required');

    if (streams.has(requestId)) {
      streams.get(requestId).abort();
      streams.delete(requestId);
    }
    const ac = new AbortController();
    streams.set(requestId, ac);

    const body = { text, conversation_id: conversationId };
    try { body.tz = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (_) { /* optional */ }
    if (attachments) body.attachments = attachments;
    if (Number.isFinite(Number(editOf)) && Number(editOf) > 0) body.edit_of = Number(editOf);

    // Fire and forget — events pushed via stream:event. The turn travels
    // over the app's one socket when it is open (lib/turn-stream.js), and
    // over its own HTTP stream otherwise; the events are the same either way.
    (async () => {
      await chatTurns().start({
        requestId,
        conversationId,
        body,
        signal: ac.signal,
        onEvent: (event) => {
          sendToRenderer('stream:event', { requestId, conversationId, event });
          if (event && (event.type === 'done' || event.type === 'closed')) {
            streams.delete(requestId);
          }
          if (event && event.type === 'error' && event.status === 401) {
            if (authManager && authManager.status().mode === 'session') {
              handleSessionExpired();
            } else {
              authState.status = 'auth-failed';
              if (wsClient) wsClient.disconnect();
              sendToRenderer('ws:state', { state: 'auth-failed' });
            }
          }
        },
      });
      streams.delete(requestId);
    })();

    return { started: true };
  });

  // Command-log stream (GET /logs/stream). Goes through lib/logs.js, NOT
  // api.request(): a 403 here is the normal answer to scope=server for a
  // non-admin and must never mark the session as failed.
  ipcMain.handle('logs:start', async (_e, payload) => {
    if (!payload || typeof payload !== 'object') throw new Error('bad payload');
    const { streamId, scope } = payload;
    if (typeof streamId !== 'string' || !streamId) throw new Error('streamId required');
    if (scope !== 'device' && scope !== 'server') throw new Error("scope must be 'device' or 'server'");
    const st = authManager ? authManager.status() : { mode: 'none' };
    if (!st || st.mode === 'none') return { started: false, status: 401 };
    if (scope === 'server' && !isAdminStatus(st)) return { started: false, status: 403 };

    const prev = logStreams.get(streamId);
    if (prev) { try { prev.abort(); } catch { /* ignore */ } }
    const ac = new AbortController();
    logStreams.set(streamId, ac);

    (async () => {
      await createLogStream({
        baseUrl: api.baseUrl(),
        token: api.token(),
        scope,
        signal: ac.signal,
        onEvent: (frame) => {
          if (ac.signal.aborted) return;
          sendToRenderer('logs:event', { streamId, scope, frame });
        },
      });
      if (logStreams.get(streamId) === ac) logStreams.delete(streamId);
    })();

    return { started: true };
  });

  ipcMain.handle('logs:stop', async (_e, payload) => {
    const streamId = payload && payload.streamId;
    if (typeof streamId !== 'string') return { stopped: false };
    const ac = logStreams.get(streamId);
    if (!ac) return { stopped: false };
    ac.abort();
    logStreams.delete(streamId);
    return { stopped: true };
  });

  ipcMain.handle('stream:abort', async (_e, payload) => {
    const requestId = payload && payload.requestId;
    if (typeof requestId !== 'string') return { aborted: false };
    const ac = streams.get(requestId);
    if (!ac) return { aborted: false };
    ac.abort();
    streams.delete(requestId);
    return { aborted: true };
  });

  ipcMain.handle('ws:reconnect', async () => {
    // Retry in the app: both sockets, not just the chat one.
    nudgeSockets('retry pressed');
    return { ok: true };
  });

  ipcMain.handle('settings:get', async () => {
    return settingsForRenderer();
  });

  ipcMain.handle('settings:set', async (_e, patch) => {
    if (!patch || typeof patch !== 'object') throw new Error('bad payload');
    const allowed = [
      'theme', 'fontSize', 'sidebarOpen',
      'activityOpen', 'sidebarWidth', 'activityWidth', 'lastConversationId', 'mode',
      'voiceNotch', 'devMode',
    ];
    for (const k of Object.keys(patch)) {
      if (!allowed.includes(k)) throw new Error(`unknown field: ${k}`);
    }
    if (patch.theme !== undefined) {
      if (patch.theme !== 'light' && patch.theme !== 'dark') throw new Error('bad theme');
      settings.theme = patch.theme;
      nativeTheme.themeSource = patch.theme;
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.setBackgroundColor(bgForTheme(settings.theme));
      }
      emitEffectiveTheme();
      buildMenu();
    }
    if (patch.fontSize !== undefined) {
      const n = Number(patch.fontSize);
      if (!Number.isFinite(n) || n < 13 || n > 18) throw new Error('fontSize 13–18');
      settings.fontSize = Math.round(n);
    }
    if (patch.sidebarOpen !== undefined) settings.sidebarOpen = !!patch.sidebarOpen;
    if (patch.activityOpen !== undefined) settings.activityOpen = !!patch.activityOpen;
    // Whole-pixel widths inside each sidebar's absolute [min,max]; anything
    // non-numeric falls back to the default. The window-dependent clamp (chat
    // column minimum) is the renderer's job — it needs the live window width.
    if (patch.sidebarWidth !== undefined) {
      settings.sidebarWidth = panelLayout.sanitizeWidth('sidebar', patch.sidebarWidth);
    }
    if (patch.activityWidth !== undefined) {
      settings.activityWidth = panelLayout.sanitizeWidth('activity', patch.activityWidth);
    }
    if (patch.lastConversationId !== undefined) {
      settings.lastConversationId = patch.lastConversationId;
    }
    if (patch.mode !== undefined) {
      if (!['chat', 'office'].includes(patch.mode)) throw new Error('bad mode');
      settings.mode = patch.mode;
    }
    if (patch.voiceNotch !== undefined) {
      if (typeof patch.voiceNotch !== 'boolean') throw new Error('voiceNotch must be boolean');
      // Turning voice on again is a fresh request: explain a denied mic again.
      if (patch.voiceNotch && !settings.voiceNotch) micDialogShown = false;
      settings.voiceNotch = patch.voiceNotch;
      // Voice/notch is macOS-only for now; never start the surface off macOS.
      if (process.platform === 'darwin') {
        try { getNotch().refresh(); } catch { /* best-effort */ }
      }
    }
    if (patch.devMode !== undefined) {
      if (typeof patch.devMode !== 'boolean') throw new Error('devMode must be boolean');
      settings.devMode = patch.devMode;
    }
    persistSettings();
    return settingsForRenderer();
  });

  ipcMain.handle('notch:status', async () => {
    try {
      const st = getNotch().status();
      return {
        ...st,
        available: st.engine === 'connected',
      };
    } catch (err) {
      return {
        enabled: !!(settings && settings.voiceNotch),
        engine: 'unavailable',
        available: false,
        reason: err && err.message ? err.message : 'status failed',
        windowOpen: false,
        display: { notched: false, reason: 'status failed' },
      };
    }
  });

  ipcMain.handle('notch:probe', async () => {
    try {
      return voiceAvailability();
    } catch (err) {
      return {
        available: false,
        reason: err && err.message ? err.message : 'probe failed',
      };
    }
  });

  ipcMain.handle('notch:ready', async () => {
    try {
      const st = getNotch().status();
      return {
        ...st,
        available: st.engine === 'connected',
      };
    } catch (err) {
      return {
        enabled: !!(settings && settings.voiceNotch),
        engine: 'unavailable',
        available: false,
        reason: err && err.message ? err.message : 'not ready',
        windowOpen: false,
        display: { notched: false },
      };
    }
  });

  ipcMain.handle('server:health', async () => pushHealth());

  ipcMain.handle('auth:status', async () => {
    if (!authManager) return { mode: 'none', user: null, reachable: true, persisted: true, serverUrl: '' };
    // The window shows before startup's auth check finishes; answer with the
    // real status, not a premature "signed out" that would flash sign-in.
    if (authReady) {
      try { await authReady; } catch { /* resolve never throws */ }
    }
    return authPayload(authManager.status());
  });

  ipcMain.handle('auth:login', async (_e, payload) => {
    if (!authManager) throw new Error('auth not ready');
    const email = payload && payload.email;
    const password = payload && payload.password;
    try {
      const result = await authManager.login(email, password);
      sessionEndedReason = null;
      syncWsForAuth(authManager.status());
      return result;
    } catch (err) {
      // Do NOT flip authState to auth-failed — that would block retries.
      throw serializeErr(err);
    }
  });

  // Create an account from the app. A new account usually waits for approval;
  // when the server approves it at once, the person is signed in straight away.
  ipcMain.handle('auth:signup', async (_e, payload) => {
    if (!authManager) throw new Error('auth not ready');
    const email = payload && payload.email;
    const password = payload && payload.password;
    const name = payload && payload.name;
    try {
      const made = await authManager.signup(email, password, name);
      if (made.status === 'active') {
        try {
          await authManager.login(email, password);
          sessionEndedReason = null;
          syncWsForAuth(authManager.status());
          return { status: 'active', signedIn: true, message: made.message };
        } catch {
          return { status: 'active', signedIn: false, message: made.message };
        }
      }
      return { status: 'pending', signedIn: false, message: made.message };
    } catch (err) {
      throw serializeErr(err);
    }
  });

  ipcMain.handle('auth:logout', async () => {
    if (!authManager) return { ok: true, mode: 'none' };
    abortAllStreams();
    abortAllLogStreams();
    sessionEndedReason = null; // deliberate sign-out is not an expiry
    const result = await authManager.logout();
    sessionEndedReason = null; // logout() re-resolves internally; keep it clear
    syncWsForAuth(authManager.status());
    buildMenu();
    return result;
  });

  ipcMain.handle('auth:openSignup', async () => {
    // A one-time state the website can hand back in aanya://auth?…&state=…,
    // which marks the returning link as one THIS app asked for.
    let url = WEBSITE_SIGNUP_URL;
    try {
      const state = authManager ? authManager.beginBrowserSignIn() : '';
      if (state) url = `${WEBSITE_SIGNUP_URL}?desktop_state=${encodeURIComponent(state)}`;
    } catch { /* plain signup URL */ }
    await shell.openExternal(url);
    return { ok: true };
  });

  ipcMain.handle('auth:retry', async () => {
    if (!authManager) return { mode: 'none' };
    const st = await resolveAuthTracked();
    onAuthChanged(st);
    return authPayload(st);
  });

  /**
   * GET /files/:id with the app's own credentials → { buf, contentType,
   * filename }. Shared by files:fetch (preview), files:save and files:open so
   * they can never disagree about auth, error mapping or filename parsing.
   * `filename` is only the server's Content-Disposition name, or 'file'.
   */
  async function downloadFile(fileId) {
    let res;
    try {
      res = await fetch(api.baseUrl() + `/files/${encodeURIComponent(fileId)}`, {
        headers: { Authorization: `Bearer ${api.token()}` },
      });
    } catch (err) {
      throw serializeErr(new ApiError({
        kind: 'unreachable',
        message: api.humanizeError(err.message),
        raw: err.message,
      }));
    }
    if (!res.ok) {
      const text = await res.text().catch(() => '');
      if (res.status === 401 && authManager && authManager.status().mode === 'session') {
        handleSessionExpired();
      }
      throw serializeErr(new ApiError({
        kind: res.status === 401 ? 'auth' : 'http',
        status: res.status,
        message: api.humanizeError(text || res.statusText),
        raw: text,
      }));
    }
    const contentType = res.headers.get('content-type') || 'application/octet-stream';
    const disposition = res.headers.get('content-disposition') || '';
    let filename = 'file';
    const m = disposition.match(/filename\*?=(?:UTF-8''|")?([^\";]+)/i);
    if (m) {
      try { filename = decodeURIComponent(m[1].replace(/"/g, '')); } catch { filename = m[1].replace(/"/g, ''); }
    }
    const buf = Buffer.from(await res.arrayBuffer());
    return { buf, contentType, filename };
  }

  /**
   * Read a LOCAL file for a path-opened preview tab (renderer's
   * AanyaFiles.openPath). Unlike downloadFile there is no server here: we stat
   * and read the exact path the renderer asked for, so every failure mode gets a
   * clear, human message the panel can show instead of a blank pane.
   */
  const LOCAL_PREVIEW_MAX = 25 * 1024 * 1024;

  function localPathError(message, raw) {
    return serializeErr(new ApiError({ kind: 'http', message, raw: raw || '' }));
  }

  /** Stat a path the renderer asked to open, refusing dirs/specials with a clear reason. */
  function statLocalPath(absPath) {
    if (typeof absPath !== 'string' || !absPath) throw localPathError('No file path was given.', 'bad-path');
    if (absPath.indexOf('\u0000') !== -1) throw localPathError('That path isn\u2019t valid.', 'bad-path');
    let st;
    try {
      st = fs.statSync(absPath);
    } catch (err) {
      const code = err && err.code;
      if (code === 'ENOENT') throw localPathError('That file doesn\u2019t exist any more.', code);
      if (code === 'ENOTDIR') throw localPathError('Part of that path isn\u2019t a folder.', code);
      if (code === 'EACCES' || code === 'EPERM') throw localPathError('That file can\u2019t be read (permission denied).', code);
      throw localPathError(`Couldn\u2019t open that path${code ? ` (${code})` : ''}.`, code || (err && err.message));
    }
    if (st.isDirectory()) throw localPathError('That path is a folder, not a file.', 'EISDIR');
    if (!st.isFile()) throw localPathError('That path isn\u2019t a regular file.', 'not-a-file');
    return st;
  }

  ipcMain.handle('files:fetch', async (_e, payload) => {
    if (payload && typeof payload.path === 'string' && payload.path) {
      const st = await statLocalPath(payload.path);
      const filename = path.basename(payload.path) || 'file';
      // A big local file is never read into memory just to preview it.
      if (st.size > LOCAL_PREVIEW_MAX) return { tooLarge: true, filename, size: st.size, local: true };
      let buf;
      try {
        buf = fs.readFileSync(payload.path);
      } catch (err) {
        const code = err && err.code;
        throw localPathError('That file can\u2019t be read (permission denied).', code || String(err && err.message));
      }
      const contentType = viewerLib.mimeForName(filename);
      return {
        dataUrl: `data:${contentType};base64,${buf.toString('base64')}`,
        filename, contentType, size: buf.length, local: true,
      };
    }
    if (!payload || typeof payload.fileId !== 'string') throw new Error('fileId required');
    const MAX = 25 * 1024 * 1024;
    const { buf, contentType, filename } = await downloadFile(payload.fileId);
    if (buf.length > MAX) {
      const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
        defaultPath: viewerLib.safeFilename(payload.filename || filename),
      });
      if (!canceled && filePath) {
        fs.writeFileSync(filePath, buf);
      }
      return { tooLarge: true, filename, size: buf.length };
    }
    const dataUrl = `data:${contentType};base64,${buf.toString('base64')}`;
    return { dataUrl, filename, contentType, size: buf.length };
  });

  // "Save as…" for any attachment — the escape hatch for a type the viewer
  // cannot show. `filename` is only a suggestion for the dialog's default.
  ipcMain.handle('files:save', async (_e, payload) => {
    if (!payload || typeof payload.fileId !== 'string') throw new Error('fileId required');
    const { buf, filename } = await downloadFile(payload.fileId);
    const suggested = viewerLib.safeFilename(payload.filename || filename);
    const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, { defaultPath: suggested });
    if (canceled || !filePath) return { canceled: true };
    fs.writeFileSync(filePath, buf);
    return { saved: true, path: filePath, size: buf.length };
  });

  // "Open in default app" — writes to an app-owned temp dir and hands the file
  // to the OS. Only for passive document/image types (see
  // viewerLib.canOpenExternally): opening an arbitrary file with whatever the
  // OS maps its extension to can run code, so everything else stays Save-only.
  // The allowlist is enforced HERE, not trusted from the renderer.
  ipcMain.handle('files:open', async (_e, payload) => {
    if (payload && typeof payload.path === 'string' && payload.path) {
      await statLocalPath(payload.path);
      // Judge the file that will actually be opened — its own name — never a
      // display name sent alongside it ("report.pdf" for /x/tool.command).
      const name = viewerLib.safeFilename(path.basename(payload.path));
      if (!viewerLib.canOpenExternally(name)) return { opened: false, reason: 'not-allowed' };
      const err = await shell.openPath(payload.path);
      if (err) return { opened: false, reason: 'os-error', message: err };
      return { opened: true, path: payload.path };
    }
    if (!payload || typeof payload.fileId !== 'string') throw new Error('fileId required');
    const { buf, filename } = await downloadFile(payload.fileId);
    const name = viewerLib.safeFilename(payload.filename || filename);
    if (!viewerLib.canOpenExternally(name)) {
      return { opened: false, reason: 'not-allowed' };
    }
    const dir = fs.mkdtempSync(path.join(openTempRoot(), 'f-'));
    const filePath = path.join(dir, name);
    fs.writeFileSync(filePath, buf, { mode: 0o600 });
    const err = await shell.openPath(filePath);
    if (err) return { opened: false, reason: 'os-error', message: err };
    return { opened: true, path: filePath };
  });

  // Memory import: pick an export file, and send it to the server. An export
  // zip can be hundreds of megabytes, so it is streamed from disk
  // (fs.openAsBlob), never read into memory like a chat attachment.
  ipcMain.handle('memimport:pick', async () => {
    if (!mainWindow) return { canceled: true };
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      title: 'Choose your export',
      properties: ['openFile'],
      filters: [
        { name: 'Export (zip, json, txt, md)', extensions: ['zip', 'json', 'txt', 'md'] },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
    if (canceled || !filePaths || !filePaths.length) return { canceled: true };
    let size = 0;
    try { size = fs.statSync(filePaths[0]).size; } catch { /* reported on upload */ }
    return { canceled: false, path: filePaths[0], name: path.basename(filePaths[0]), size };
  });

  ipcMain.handle('memimport:upload', async (_e, payload) => {
    const fail = (message, raw) => { throw serializeErr(new ApiError({ kind: 'http', message, raw: raw || '' })); };
    if (!payload || typeof payload.path !== 'string' || !payload.path) fail('Choose a file first.');
    const filename = path.basename(payload.path);
    if (!/\.(zip|json|txt|md)$/i.test(filename)) fail('Choose the export as a .zip, or a .json, .txt or .md file.');
    let blob;
    try {
      blob = await fs.openAsBlob(payload.path);
    } catch (err) {
      fail("Couldn't read that file.", err && err.message);
    }
    if (!blob.size) fail('That file is empty.');
    const form = new FormData();
    form.append('source', String(payload.source || 'other'));
    form.append('label', String(payload.label || ''));
    form.append('file', blob, filename);
    let res;
    try {
      res = await fetch(api.baseUrl() + '/memory/imports', {
        method: 'POST',
        headers: { Authorization: `Bearer ${api.token()}` },
        body: form,
      });
    } catch (err) {
      throw serializeErr(new ApiError({ kind: 'unreachable', message: api.humanizeError(err.message), raw: err.message }));
    }
    const text = await res.text().catch(() => '');
    if (!res.ok) {
      let detail = '';
      try { detail = JSON.parse(text).detail || ''; } catch { /* not json */ }
      fail(typeof detail === 'string' && detail ? detail : "Couldn't send that file. Please try again.", `${res.status} ${text.slice(0, 300)}`);
    }
    try { return JSON.parse(text); } catch { return {}; }
  });

  ipcMain.handle('dialog:pickFiles', async () => {
    if (!mainWindow) return { canceled: true, files: [] };
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      title: 'Attach files',
      properties: ['openFile', 'multiSelections'],
      filters: [
        { name: 'Attachable files', extensions: ATTACH_FILE_EXTENSIONS },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
    if (canceled || !filePaths || !filePaths.length) return { canceled: true, files: [] };
    const files = [];
    for (const p of filePaths) {
      try {
        const st = fs.statSync(p);
        if (!st.isFile()) continue;
        files.push({ path: p, name: path.basename(p), size: st.size });
      } catch {
        /* unreadable path — skip rather than fail the whole picker */
      }
    }
    return { canceled: false, files };
  });

  // Pasted from the clipboard: a screenshot (or a copied file) has no path on
  // disk, so write its bytes to a temp file that the normal upload can read.
  ipcMain.handle('files:stagePasted', async (_e, payload) => {
    const bytes = payload && payload.bytes;
    if (!(bytes instanceof Uint8Array) && !(bytes instanceof ArrayBuffer)) throw new Error('bytes required');
    const buf = Buffer.from(bytes);
    if (!buf.length) throw new Error('Empty file — nothing to attach.');
    if (buf.length > UPLOAD_MAX_BYTES) throw new Error(`File too large — max ${UPLOAD_MAX_BYTES / (1024 * 1024)} MB.`);
    const safe = (String((payload && payload.name) || 'pasted').replace(/[^\w.\- ]+/g, '_').slice(-80)) || 'pasted';
    const dir = path.join(os.tmpdir(), 'aanya-paste');
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, `${Date.now().toString(36)}-${safe}`);
    fs.writeFileSync(file, buf, { mode: 0o600 });
    return { path: file };
  });

  ipcMain.handle('files:upload', async (_e, payload) => {
    if (!payload || typeof payload.path !== 'string' || !payload.path) {
      throw new Error('path required');
    }
    const filename = (payload.filename && String(payload.filename).trim())
      || path.basename(payload.path) || 'upload';
    const isImg = looksLikeImageName(filename);

    let data;
    try {
      data = fs.readFileSync(payload.path);
    } catch {
      throw serializeErr(new ApiError({
        kind: 'http',
        message: "Couldn't read that file.",
        raw: '',
      }));
    }
    if (!data.length) {
      throw serializeErr(new ApiError({
        kind: 'http',
        message: 'Empty file — nothing to attach.',
        raw: '',
      }));
    }
    if (data.length > UPLOAD_MAX_BYTES) {
      throw serializeErr(new ApiError({
        kind: 'http',
        message: `File too large — max ${UPLOAD_MAX_BYTES / (1024 * 1024)} MB.`,
        raw: '',
      }));
    }

    const form = new FormData();
    form.append('file', new Blob([data]), filename);

    let res;
    try {
      res = await fetch(api.baseUrl() + '/upload', {
        method: 'POST',
        headers: { Authorization: `Bearer ${api.token()}` },
        body: form,
      });
    } catch (err) {
      throw serializeErr(new ApiError({
        kind: 'unreachable',
        message: api.humanizeError(err.message),
        raw: err.message,
      }));
    }
    if (!res.ok) {
      const text = await res.text().catch(() => '');
      if (res.status === 401 && authManager && authManager.status().mode === 'session') {
        handleSessionExpired();
      }
      throw serializeErr(new ApiError({
        kind: res.status === 401 ? 'auth' : 'http',
        status: res.status,
        message: humanizeUploadError(describeUploadErrorBody(text, res.status), isImg),
        raw: text,
      }));
    }
    return res.json().catch(() => {
      throw serializeErr(new ApiError({ kind: 'http', message: 'File upload failed', raw: '' }));
    });
  });

  // Paths named in a reply: which exist on this computer, and show one in
  // Finder / Explorer. Only a path that resolves to something real is acted
  // on; a folder opens, anything else (files, app bundles) is selected in its
  // folder — nothing is ever launched.
  // Open aanya's own browser so the person can sign in to sites ahead of
  // time; logins made there are the ones aanya uses.
  ipcMain.handle('browser:openForUser', async (_e, payload) => {
    if (!userBrowser) userBrowser = createBrowserTools();
    const url = payload && typeof payload.url === 'string' ? payload.url : '';
    const res = await userBrowser.open_for_user({ url });
    return res.ok ? { ok: true, ...res.payload } : { ok: false, error: res.error };
  });

  ipcMain.handle('paths:resolve', async (_e, payload) => {
    const list = payload && Array.isArray(payload.paths) ? payload.paths.filter((p) => typeof p === 'string') : [];
    return { resolved: localPaths.resolveMany(list) };
  });

  ipcMain.handle('paths:reveal', async (_e, payload) => {
    const raw = payload && typeof payload.path === 'string' ? payload.path : '';
    const abs = raw ? localPaths.resolveOne(raw) : null;
    const action = abs ? localPaths.revealAction(abs) : null;
    if (!abs || !action) return { ok: false, reason: 'not-found' };
    if (action === 'open') {
      const err = await shell.openPath(abs);
      if (err) return { ok: false, reason: 'os-error', message: err };
    } else {
      shell.showItemInFolder(abs);
    }
    return { ok: true, path: abs, action };
  });

  ipcMain.handle('shell:openExternal', async (_e, payload) => {
    const url = payload && payload.url;
    if (typeof url !== 'string') throw new Error('url required');
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      throw new Error('invalid url');
    }
    if (!['http:', 'https:', 'mailto:'].includes(parsed.protocol)) {
      throw new Error('scheme not allowed');
    }
    await shell.openExternal(url);
    return { ok: true };
  });

  ipcMain.handle('update:get', async () => {
    if (!updater) {
      return {
        phase: app.isPackaged ? 'idle' : 'disabled',
        currentVersion: app.getVersion(),
        latestVersion: null,
        progress: null,
        message: null,
        error: null,
        supported: !!app.isPackaged,
      };
    }
    return updater.getState();
  });

  ipcMain.handle('update:check', async () => {
    if (!updater) {
      return {
        phase: 'disabled',
        currentVersion: app.getVersion(),
        latestVersion: null,
        progress: null,
        message: "You're up to date.",
        error: null,
        supported: false,
      };
    }
    return updater.check({ manual: true });
  });

  // ── First-run-after-update walkthrough ──
  // The renderer draws; main decides. get() is the launch decision (show at
  // most once per version, only after an update); get({force:true}) is the
  // "user asked" path behind the aanya menu's what's new item, and ignores
  // what has already been seen. Nothing here talks to a server.
  ipcMain.handle('walkthrough:get', async (_e, payload) => {
    const force = !!(payload && payload.force);
    const currentVersion = app.getVersion();
    const tour = walkthroughFor(currentVersion);
    const decision = walkthroughLaunch || { show: false, reason: 'not-prepared', previousVersion: null };
    const include = (force || decision.show) && !!tour;
    return {
      supported: true,
      currentVersion,
      show: !force && !!decision.show && !!tour,
      reason: force ? 'requested' : decision.reason,
      previousVersion: decision.previousVersion || null,
      version: include ? currentVersion : null,
      title: include ? tour.title : null,
      steps: include ? tour.steps : [],
    };
  });

  ipcMain.handle('walkthrough:mark', async (_e, payload) => {
    const version = payload && typeof payload.version === 'string' ? payload.version.trim() : '';
    const outcome = payload && typeof payload.outcome === 'string' ? payload.outcome.trim() : '';
    if (!version) return { ok: false, reason: 'no-version' };
    try {
      const state = walkthroughState.loadState(userDataPath());
      const next = walkthroughState.markOutcome(state, version, outcome);
      walkthroughState.saveState(userDataPath(), next);
      return { ok: true, outcome: next.seen[version] || null };
    } catch (err) {
      return { ok: false, reason: (err && err.message) || 'failed' };
    }
  });

  // ── First-run setup (onboarding) ──
  // Keyed by the signed-in PERSON (lib/onboarding-state.js), not the version:
  // a fresh install shows it, and so does a new account on an old profile.
  // get() decides and counts the show; get({force:true}) is the aanya menu's
  // "Set Up aanya…" and ignores what was recorded. Nothing here talks to a
  // server; the renderer draws.
  function onboardingUserKey() {
    try {
      return onboardingState.userKeyFor(authManager ? authManager.status() : null);
    } catch {
      return null;
    }
  }

  ipcMain.handle('onboarding:get', async (_e, payload) => {
    const force = !!(payload && payload.force);
    const userKey = onboardingUserKey();
    let interests = [];
    try {
      const state = onboardingState.loadState(userDataPath());
      if (force) {
        const entry = userKey && state.users[userKey];
        return { supported: true, show: !!userKey, reason: 'requested', resume: false, userKey, interests: entry ? entry.interests || [] : [] };
      }
      const result = onboardingState.decide({ userKey, state });
      // Always save: the file then also says why setup did or did not show at
      // the last launch (user key, reason, app version) — the one thing a
      // "it showed again" report needs.
      onboardingState.saveState(userDataPath(), onboardingState.withDecision(result.show ? result.nextState : state,
        { userKey, show: result.show, reason: result.reason, version: app.getVersion() }));
      interests = result.interests || [];
      console.error(`[onboarding] user=${userKey || 'none'} show=${result.show} reason=${result.reason}`);
      return { supported: true, show: result.show, reason: result.reason, resume: result.resume, userKey, interests };
    } catch (err) {
      console.error('[onboarding] could not decide:', err && err.message ? err.message : err);
      return { supported: true, show: false, reason: 'unavailable', resume: false, userKey, interests };
    }
  });

  ipcMain.handle('onboarding:mark', async (_e, payload) => {
    const outcome = payload && typeof payload.outcome === 'string' ? payload.outcome.trim() : '';
    const userKey = (payload && typeof payload.userKey === 'string' && payload.userKey.trim()) || onboardingUserKey();
    if (!userKey) return { ok: false, reason: 'no-user' };
    try {
      const state = onboardingState.loadState(userDataPath());
      const next = onboardingState.markOutcome(state, userKey, outcome, {
        interests: payload && Array.isArray(payload.interests) ? payload.interests : undefined,
      });
      onboardingState.saveState(userDataPath(), next);
      return { ok: true, status: next.users[userKey] ? next.users[userKey].status : null };
    } catch (err) {
      return { ok: false, reason: (err && err.message) || 'failed' };
    }
  });

  // Dictation in the composer: on this computer first (Apple's recogniser on
  // macOS, the bundled ONNX model elsewhere), the server with the same
  // recording when that is unavailable or fails.
  // registerIpc() runs before (and outside) the function that builds
  // sharedDeviceAuth, so dictation reads the server and token itself.
  const dictAuth = {
    serverUrl: () => String((ensureSettings() && settings.serverUrl) || '').replace(/\/+$/, ''),
    token: () => {
      const sessionTok = authManager ? authManager.getSessionToken() : null;
      return sessionTok ? String(sessionTok).trim() : getLegacyToken();
    },
    log: (msg) => { try { console.error(msg); } catch { /* ignore */ } },
  };
  const sttModelDir = () => (app.isPackaged
    ? path.join(process.resourcesPath, 'stt')
    : path.join(__dirname, 'resources', 'stt'));
  const dictation = createDictation({
    platform: process.platform,
    locale: (() => { try { return app.getLocale(); } catch { return ''; } })(),
    spawn: require('child_process').spawn,
    locateAppleHelper: process.platform === 'darwin'
      ? createAppleHelperLocator({
        resourcesPath: app.isPackaged ? process.resourcesPath : '',
        sourceDir: app.isPackaged ? '' : path.join(__dirname, 'native', 'dictate'),
        spawn: require('child_process').spawn,
        log: dictAuth.log,
      })
      : null,
    loadModel: createModelLoader({ modelDir: sttModelDir, create: createMoonshine, present: sttModelPresent }),
    transcribeServer: async (wav) => {
      const form = new FormData();
      form.append('file', new Blob([wav], { type: 'audio/wav' }), 'dictation.wav');
      const res = await fetch(`${dictAuth.serverUrl()}/transcribe`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${dictAuth.token()}` },
        body: form,
        signal: AbortSignal.timeout(90000),
      });
      if (!res.ok) throw new Error(`/transcribe ${res.status}`);
      const j = await res.json();
      return String((j && j.text) || '');
    },
    log: dictAuth.log,
  });
  registerDictationIpc({
    ipcMain,
    dictation,
    log: dictAuth.log,
    askMic: async () => {
      if (process.platform !== 'darwin') return { granted: true };
      try { return { granted: await systemPreferences.askForMediaAccess('microphone') }; } catch { return { granted: false }; }
    },
    onActiveChange: (on) => {
      dictationActive = !!on;
      try { if (notchController) notchController.refresh(); } catch { /* ignore */ }
    },
  });

  // macOS privacy status for what setup offers to turn on. Never prompts on
  // its own: `permissions:askMic` is the only call that shows a system dialog
  // (there is no programmatic prompt for Screen Recording — the pane opens).
  function mediaStatus(kind) {
    if (process.platform !== 'darwin') return 'unknown';
    try { return systemPreferences.getMediaAccessStatus(kind); } catch { return 'unknown'; }
  }

  ipcMain.handle('permissions:get', async () => ({
    platform: process.platform,
    microphone: mediaStatus('microphone'),
    screen: mediaStatus('screen'),
  }));

  ipcMain.handle('permissions:askMic', async () => {
    if (process.platform !== 'darwin') return { granted: false, status: 'unknown' };
    let granted = false;
    try { granted = await systemPreferences.askForMediaAccess('microphone'); } catch { granted = false; }
    if (granted) micDialogShown = false;
    return { granted, status: mediaStatus('microphone') };
  });

  ipcMain.handle('permissions:openSettings', async (_e, payload) => {
    const pane = payload && payload.pane === 'screen' ? 'screen' : 'microphone';
    // Each system has its own settings page; Linux has no common one.
    const url = process.platform === 'win32'
      ? (pane === 'screen' ? 'ms-settings:privacy-broadfilesystemaccess' : 'ms-settings:privacy-microphone')
      : process.platform === 'darwin' ? (pane === 'screen' ? SCREEN_SETTINGS_URL : MIC_SETTINGS_URL) : null;
    if (!url) return { ok: false, reason: 'not available on this system' };
    try { await shell.openExternal(url); return { ok: true }; } catch (err) {
      return { ok: false, reason: (err && err.message) || 'failed' };
    }
  });

  ipcMain.handle('device:status', async () => {
    // Prefer the app-native link status; keep legacy SSH bridge keys so
    // anything already reading this shape does not break. Never return tokens.
    const link = deviceLink ? deviceLink.status() : null;
    const bridge = deviceBridge ? deviceBridge.status() : null;
    const base = bridge || {
      enabled: false,
      running: false,
      phase: 'disabled',
      localPort: null,
      remotePort: null,
      deviceId: null,
      lastError: null,
      lastRegisterAt: null,
      tunnelAttempts: 0,
    };
    if (!link) {
      return { ...base, link: null, transport: bridge ? 'ssh' : null };
    }
    return {
      ...base,
      // Link fields win for the user-facing connection state.
      enabled: link.enabled,
      running: link.running,
      phase: link.phase,
      deviceId: link.deviceId || base.deviceId,
      lastError: link.lastError || base.lastError,
      transport: 'ws',
      connectedAt: link.connectedAt,
      link: {
        transport: 'ws',
        phase: link.phase,
        deviceId: link.deviceId,
        lastError: link.lastError,
        connectedAt: link.connectedAt,
        running: link.running,
      },
      bridge: bridge
        ? {
            phase: bridge.phase,
            running: bridge.running,
            deviceId: bridge.deviceId,
            lastError: bridge.lastError,
            localPort: bridge.localPort,
            remotePort: bridge.remotePort,
          }
        : null,
    };
  });

  ipcMain.handle('update:install', async () => {
    if (!updater) return { ok: false, reason: 'disabled' };
    const result = updater.install({ relaunch: true });
    if (result && result.ok) {
      // Helper waits for this process to exit, then swaps the .app.
      setImmediate(() => {
        try { app.quit(); } catch { /* ignore */ }
      });
    }
    return result || { ok: false, reason: 'failed' };
  });
}

function serializeErr(err) {
  // Electron's invoke rejection often keeps only `message`. Encode the full
  // ApiError as a JSON prefix so the renderer can always recover kind/status/raw.
  if (err instanceof ApiError) {
    const payload = err.toJSON();
    const e = new Error('AANYA_API_ERROR:' + JSON.stringify(payload));
    e.name = 'ApiError';
    Object.assign(e, payload);
    return e;
  }
  return err;
}

// Chat turns over the socket, with the HTTP stream as the fallback.
// AANYA_TURN_TRANSPORT=http keeps every turn on the HTTP stream.
let _chatTurns = null;
function chatTurns() {
  if (_chatTurns) return _chatTurns;
  const httpOnly = String(process.env.AANYA_TURN_TRANSPORT || '').trim().toLowerCase() === 'http';
  _chatTurns = createTurnStreams({
    startTurn: async (body) => {
      try {
        const token = api.token();
        const deviceId = thisDeviceId();
        const res = await fetch(`${api.baseUrl()}/ask/start`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
            ...(deviceId ? { 'X-Aanya-Device': String(deviceId) } : {}),
          },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(20000),
        });
        const text = await res.text().catch(() => '');
        return { ok: res.ok, status: res.status, text };
      } catch (err) {
        return { ok: false, status: 0, text: err && err.message ? err.message : String(err) };
      }
    },
    sendWs: (msg) => !!(wsClient && wsClient.send(msg)),
    wsOpen: () => !httpOnly && !!(wsClient && wsClient.isOpen()),
    fallback: ({ body, signal, onEvent }) => streamAsk({
      url: `${api.baseUrl()}/ask/stream`,
      token: api.token(),
      body,
      signal,
      deviceId: thisDeviceId(),
      onEvent,
    }),
  });
  return _chatTurns;
}

function startWs() {
  wsClient = createWsClient({
    getSettings,
    authState,
    onState: (s) => {
      try { chatTurns().onWsState(s && s.state); } catch { /* ignore */ }
      sendToRenderer('ws:state', s);
      if (s.state === 'auth-failed' && authManager && authManager.status().mode === 'session') {
        handleSessionExpired();
      }
    },
    onEvent: (ev) => {
      // A chat turn's own events: handled here and handed to the chat as
      // stream events, never shown as a general socket event.
      try { if (chatTurns().onWsEvent(ev)) return; } catch { /* fall through */ }
      sendToRenderer('ws:event', ev);
      // The notch is a separate renderer. /ws task lifecycle has to reach
      // the voice engine (which owns /speak), not only the chat window.
      try {
        if (notchController && typeof notchController.ingestWs === 'function') {
          notchController.ingestWs(ev);
        }
      } catch {
        /* ignore */
      }
    },
  });
  const st = authManager ? authManager.status() : { mode: 'none' };
  if (st.mode !== 'none' && st.reachable !== false) {
    wsClient.connect();
  }
}

function abortAllLogStreams() {
  for (const [, ac] of logStreams) {
    try { ac.abort(); } catch { /* ignore */ }
  }
  logStreams.clear();
}

/** Whether the signed-in user may read the server-scope command log. The
 * server enforces this too (403); checking here avoids the request at all. */
function isAdminStatus(st) {
  return !!(st && (st.mode === 'session' || st.mode === 'legacy') && st.user && st.user.is_admin);
}

/**
 * Local-dev-only: AANYA_DEV_LOGS=1|true|yes|on restores the unified Live tab
 * (brain activity + command-log rows, no scope toggle).
 *
 * AUTHZ: this flag is read CLIENT-SIDE and only chooses which view the LOCAL
 * app renders. It must NEVER add a scope/parameter that bypasses the server —
 * the unified view does not request scope=server. /ws activity+task_log stay
 * admin-gated by ws_hub._ADMIN_ONLY_EVENTS; /logs/stream still runs through
 * logs._authorize. A non-admin on a remote brain still gets 401/403 and no
 * activity events, so this flag cannot become an authz bypass.
 */
function isDevLogsEnv() {
  const v = String(process.env.AANYA_DEV_LOGS || '').trim().toLowerCase();
  return v === '1' || v === 'true' || v === 'yes' || v === 'on';
}

function settingsForRenderer() {
  ensureSettings();
  const masked = settingsLib.maskForRenderer(settings);
  masked.devLogs = isDevLogsEnv();
  return masked;
}

/** Lazy notch controller — created once after app is ready. */
function getNotch() {
  if (!notchController) {
    notchController = createNotchController({
      // Voice mode steps aside while the composer's mic is in use: one
      // microphone, and a dictated "aanya" must not start a voice turn.
      getEnabled: () => !!(settings && settings.voiceNotch) && !dictationActive,
      isQuitting: () => quitting,
      getAuth: voiceAuth,
      onMicDenied,
      micAccess: {
        status: () => {
          try { return systemPreferences.getMediaAccessStatus('microphone'); } catch { return 'unknown'; }
        },
        ask: async () => {
          try { return await systemPreferences.askForMediaAccess('microphone'); } catch { return false; }
        },
      },
    });
  }
  return notchController;
}

function abortAllStreams() {
  for (const [, ac] of streams) {
    try { ac.abort(); } catch { /* ignore */ }
  }
  streams.clear();
}

/** "name@example.com" (or a display name) for a user object, or null. */
function accountLabel(u) {
  const label = u && (u.email || u.display_name);
  return label ? String(label) : null;
}

/**
 * Ask before an aanya://auth link this app did not start signs it in. Any web
 * page can open such a link; signing in silently would let a stranger's
 * account take over this Mac's aanya (and the device tools that come with it).
 */
async function confirmDeepLinkSignIn(current, newUser) {
  const next = accountLabel(newUser) || 'another account';
  const switching = !!(current && current.mode && current.mode !== 'none');
  const now = switching ? (accountLabel(current.user) || 'your current account') : null;
  const opts = {
    type: 'question',
    message: switching ? `Switch aanya to ${next}?` : `Sign in to aanya as ${next}?`,
    detail: (switching ? `You're signed in as ${now}. ` : '')
      + 'A link asked to sign this app in to that account. Only continue if you '
      + 'just signed in on the aanya website yourself. That account would be '
      + `able to use aanya on this ${deviceWord()}.`,
    buttons: ['Cancel', switching ? 'Switch Account' : 'Sign In'],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  };
  try {
    const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
    const res = parent ? await dialog.showMessageBox(parent, opts) : await dialog.showMessageBox(opts);
    return !!(res && res.response === 1);
  } catch {
    return false;
  }
}

async function handleDeepLink(urlString) {
  const link = parseAuthDeepLinkParams(urlString);
  if (!link) return; // ignore non-auth URLs

  if (mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  }

  if (authReady) {
    try { await authReady; } catch { /* resolve never throws */ }
  }

  if (!authManager) {
    sendToRenderer('auth:deep-link-error', {
      message: 'That sign-in link is invalid or has expired.',
    });
    return;
  }

  let info;
  try {
    // Validate first, without signing in: we need to know whose account it is.
    info = await authManager.inspectToken(link.token);
  } catch (err) {
    const message = (err && err.message) || 'That sign-in link is invalid or has expired.';
    sendToRenderer('auth:deep-link-error', { message });
    return;
  }

  // A link that carries the one-time state from a sign-in THIS app opened is
  // trusted. So is a link for the account already signed in (a renewal).
  // Anything else switches accounts only after the user says so.
  const requested = authManager.consumeBrowserSignIn(link.state);
  const current = authManager.status();
  const sameUser = current.mode !== 'none' && sameAccount(current.user, info.user);
  if (!requested && !sameUser) {
    const ok = await confirmDeepLinkSignIn(current, info.user);
    if (!ok) return;
  }

  try {
    authManager.acceptToken(link.token, info);
    sessionEndedReason = null;
    syncWsForAuth(authManager.status());
    buildMenu();
    // acceptToken already emitted auth:changed
  } catch (err) {
    console.error('[auth] deep-link sign-in failed:', err && err.message ? err.message : err);
    sendToRenderer('auth:deep-link-error', {
      message: "Couldn't sign in with that link. Please try again.",
    });
  }
}

function registerProtocolClient() {
  try {
    if (process.defaultApp) {
      // Unpackaged: electron . — need execPath + script path
      if (process.argv.length >= 2) {
        app.setAsDefaultProtocolClient(
          PROTOCOL_SCHEME,
          process.execPath,
          [path.resolve(process.argv[1])],
        );
      }
    } else {
      app.setAsDefaultProtocolClient(PROTOCOL_SCHEME);
    }
  } catch {
    /* never crash on registration failure */
  }

  // Cold-start deep link on Windows/Linux may arrive as a process argv.
  const argvUrl = process.argv.find((a) => typeof a === 'string' && a.startsWith(PROTOCOL_SCHEME + '://'));
  if (argvUrl) pendingDeepLink = argvUrl;
}

app.whenReady().then(async () => {
  app.setName('aanya');
  protocol.handle(mediaProtocol.SCHEME, mediaProtocol.createMediaHandler({
    baseUrl: () => api.baseUrl(),
    token: () => api.token(),
    onAuthFailed: () => {
      if (authManager && authManager.status().mode === 'session') handleSessionExpired();
    },
  }));
  registerProtocolClient();
  ensureSettings();
  clearOpenTemp();

  // After ensureSettings — a first run creates settings.json, and we want the
  // decision to be able to see the file either way (it does not read it).
  prepareWalkthrough();

  authManager = createAuthManager({
    getServerUrl: () => ensureSettings().serverUrl,
    getLegacyToken,
    userDataPath: userDataPath(),
    session: sessionStore,
    authState,
    onChanged: onAuthChanged,
  });

  const sharedDeviceAuth = {
    getServerUrl: () => {
      const s = ensureSettings();
      return String((s && s.serverUrl) || '').replace(/\/+$/, '');
    },
    // Prefer live session token; fall back to legacy master token in settings.
    getToken: () => {
      const sessionTok = authManager ? authManager.getSessionToken() : null;
      if (sessionTok) return String(sessionTok).trim();
      return getLegacyToken();
    },
    isSignedIn: () => {
      if (!authManager) return false;
      return authManager.status().mode !== 'none';
    },
    log: (msg) => {
      try { console.error(msg); } catch { /* ignore */ }
    },
    logError: (msg) => {
      try { console.error(msg); } catch { /* ignore */ }
    },
  };

  try {
    // Learn mode: the recorder, its on-screen pill, ⌘⇧L and learn:* IPC. Created
    // before the device link so the link can advertise the learn_mode tool.
    learnMode = installLearnMode({
      ipcMain, BrowserWindow, globalShortcut, screen,
      // Linux records through Electron itself (lib/linux/learn-recorder.js).
      desktopCapturer, session,
      getAuth: () => ({ baseUrl: sharedDeviceAuth.getServerUrl(), token: sharedDeviceAuth.getToken() }),
      sendToRenderer,
      desktopDir: __dirname,
      appVersion: app.getVersion(),
      isEnabled: () => false,   // Teach aanya is hidden for now, for everyone
    });
  } catch (err) {
    console.error('[learn] failed to install:', err && err.message ? err.message : err);
    learnMode = null;
  }

  try {
    // Listening: the recorder, its on-screen pill, ⌘⇧Y and listen:* IPC.
    // Created before the device link so the link can advertise the tool.
    listenMode = installListenMode({
      ipcMain, BrowserWindow, globalShortcut, screen, desktopCapturer, session, systemPreferences,
      getAuth: () => ({ baseUrl: sharedDeviceAuth.getServerUrl(), token: sharedDeviceAuth.getToken() }),
      sendToRenderer,
      desktopDir: __dirname,
      userDataDir: userDataPath(),
      electronApp: app,
    });
  } catch (err) {
    console.error('[listen] failed to install:', err && err.message ? err.message : err);
    listenMode = null;
  }

  try {
    // Default path: outbound WS /device/ws — starts on sign-in (incl. cold
    // start with a restored session). No SSH / key / Remote Login required.
    // Linux: screenshots and image ops come from Electron (desktopCapturer /
    // nativeImage) so no screenshot tool or ImageMagick is needed on the box.
    let linuxEyes = null;
    if (process.platform === 'linux') {
      try { linuxEyes = createElectronEyes({ desktopCapturer, screen, nativeImage }); } catch (err) {
        console.error('[device-link] linux eyes unavailable:', err && err.message ? err.message : err);
      }
    }
    deviceLink = createDeviceLink({
      ...sharedDeviceAuth,
      userDataDir: userDataPath(),
      appVersion: app.getVersion(),
      learnImpl: learnMode ? learnMode.controller : null,
      listenImpl: listenMode ? listenMode.controller : null,
      ...(linuxEyes ? { linuxCapture: linuxEyes.capture, imageOps: linuxEyes.imageOps } : {}),
    });
  } catch (err) {
    console.error('[device-link] failed to create:', err && err.message ? err.message : err);
    deviceLink = null;
  }

  try {
    // Legacy SSH tunnel — only started when AANYA_DESKTOP_BRIDGE_SSH=1.
    deviceBridge = createDeviceBridge(sharedDeviceAuth);
  } catch (err) {
    console.error('[device-bridge] failed to create:', err && err.message ? err.message : err);
    deviceBridge = null;
  }

  nativeTheme.themeSource = resolveTheme(settings && settings.theme);
  if (process.platform === 'darwin' && fs.existsSync(ICON_PATH)) {
    try {
      app.dock.setIcon(ICON_PATH);
    } catch {
      /* ignore */
    }
  }
  registerIpc();
  buildMenu();
  appStarted = true;
  // Window first: checking the stored session can take up to the auth
  // timeout on a bad network, and the app must not sit invisible meanwhile.
  // auth:status waits for the check, so the renderer never sees a premature
  // "signed out".
  createWindow();
  startWs();

  authReady = (async () => {
    try {
      await resolveAuthTracked();
    } catch {
      /* resolve never throws in practice; belt-and-suspenders */
    }
    authResolved = true;
    // resolve() does not emit; push the result to the renderer, ws, device
    // link, bridge and voice once (cold start with a restored session).
    try {
      onAuthChanged(authManager.status());
    } catch (err) {
      console.error('[auth] startup sync failed:', err && err.message ? err.message : err);
    }
    // Voice notch surface — only when the setting is on, and only now that we
    // know who is signed in. refresh() is idempotent.
    try {
      if (process.platform === 'darwin' && settings && settings.voiceNotch) {
        getNotch().refresh();
      }
    } catch {
      /* best-effort */
    }
  })();

  // Back from sleep / a network change: sockets that looked open may be dead
  // (half-open). Reconnect them now instead of waiting for a watchdog.
  try {
    powerMonitor.on('resume', () => nudgeSockets('woke from sleep'));
  } catch (err) {
    console.error('[power] resume hook:', err && err.message ? err.message : err);
  }

  // The user may have just turned the microphone on in System Settings.
  app.on('did-become-active', recheckVoiceMic);
  app.on('browser-window-focus', recheckVoiceMic);

  try {
    updater = updaterLib.createUpdater({
      isPackaged: app.isPackaged,
      currentVersion: app.getVersion(),
      exePath: app.getPath('exe'),
      userDataDir: userDataPath(),
      // Each platform has its own manifest beside the macOS one (latest.json →
      // latest-win.json / latest-linux.json); the updater picks by platform.
      feedUrl: updaterLib.feedUrlFor(UPDATE_FEED_URL, process.platform),
      platform: process.platform,
      appImagePath: process.env.APPIMAGE || null,
      log: (msg) => {
        try { console.error('[updater]', msg); } catch { /* ignore */ }
      },
    });
    updater.onStatus((st) => {
      sendToRenderer('update:status', st);
    });
    if (app.isPackaged) {
      updater.start();
      // Also check on wake / unlock (window focus is wired in createWindow).
      // Throttled inside the updater. A check only downloads + stages;
      // nothing installs or restarts without the user clicking
      // "Restart & install".
      const nudge = () => {
        try { if (updater) updater.notifyActive(); } catch { /* best-effort */ }
      };
      try {
        powerMonitor.on('resume', nudge);
        powerMonitor.on('unlock-screen', nudge);
      } catch (err) {
        console.error('[updater] powerMonitor:', err && err.message ? err.message : err);
      }
    }
  } catch (err) {
    console.error('[updater] failed to start:', err && err.message ? err.message : err);
    updater = null;
  }

});

app.on('window-all-closed', () => {
  // macOS convention is to keep the app alive with no windows. When we were
  // started by `aanya-desktop` (which also owns the backend and tears both
  // down together), closing the window is the user closing the app.
  if (process.platform !== 'darwin' || process.env.AANYA_DESKTOP_QUIT_ON_CLOSE === '1') {
    stopDeviceBridgeOnQuit();
    app.quit();
  }
});

app.on('activate', () => {
  // Dock icon click: bring back the main window even though the (hidden)
  // voice windows still exist — see showMainWindow.
  showMainWindow();
  recheckVoiceMic();
});

app.on('before-quit', () => {
  quitting = true;
  try {
    getNotch().destroy();
  } catch { /* ignore */ }
  try {
    if (updater) updater.applyOnQuit();
  } catch (err) {
    try { console.error('[updater] applyOnQuit:', err && err.message); } catch { /* ignore */ }
  }
  try {
    if (updater) updater.stop();
  } catch { /* ignore */ }
  stopDeviceBridgeOnQuit();
  try { if (learnMode) learnMode.dispose(); } catch { /* ignore */ }
  try { if (listenMode) listenMode.dispose(); } catch { /* ignore */ }
  abortAllStreams();
  abortAllLogStreams();
  if (wsClient) wsClient.disconnect();
  if (settings) persistSettings();
  if (healthTimer) clearInterval(healthTimer);
});
