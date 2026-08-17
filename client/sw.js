// Service worker for the aanya PWA.
//
// Deliberately narrow: this app's entire value is a live connection to
// aanya's real brain (chat, streamed activity, background tasks) — none of
// that is meaningfully usable offline. So the worker only caches the static
// app SHELL (HTML/CSS/JS/icons/manifest) for fast/offline load and iOS
// installability, and never touches API traffic — those always go straight
// to the network so a stale cache can never serve a stale answer or a
// phantom conversation.
const CACHE_NAME = 'aanya-shell-v13';

// Offline fallback only — online loads always hit the network first for
// these so a deployed fix reaches mobile Safari/PWA without waiting for
// the cache to expire.
const SHELL_FILES = [
  '/',
  '/index.html',
  '/styles.css',
  '/app.js',
  '/manifest.webmanifest',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/maskable-512.png',
];

// Any path under one of these is dynamic — always network, never cache.
const API_PREFIXES = [
  '/ask', '/conversations', '/transcribe', '/upload', '/tasks', '/schedules',
  '/device', '/sync', '/health', '/webhook', '/ws', '/settings',
  '/status', '/events', '/projects',
];

// Shell assets that must always be fresh when online (cache is offline-only).
const NETWORK_FIRST = new Set([
  '/', '/index.html', '/app.js', '/styles.css', '/sw.js', '/manifest.webmanifest',
]);

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_FILES))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)),
      ))
      .then(() => self.clients.claim())
  );
});

function isApiPath(pathname) {
  return API_PREFIXES.some((p) => pathname === p || pathname.startsWith(p + '/'));
}

function isNetworkFirstPath(pathname) {
  if (NETWORK_FIRST.has(pathname)) return true;
  return pathname.endsWith('.js') || pathname.endsWith('.css') || pathname.endsWith('.html');
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return; // never intercept POST (/ask, /transcribe, ...)

  const url = new URL(req.url);
  if (url.origin !== self.location.origin || isApiPath(url.pathname)) {
    return; // let the network handle it directly — no respondWith
  }

  if (isNetworkFirstPath(url.pathname)) {
    // Online: network-first so mobile Safari/PWA pick up deployed fixes.
    // Offline: fall back to the last cached shell.
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
          }
          return res;
        })
        .catch(() => caches.match(req)),
    );
    return;
  }

  // Icons and other static assets: cache-first, refresh in background.
  event.respondWith(
    caches.match(req).then((cached) => {
      const network = fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
          }
          return res;
        })
        .catch(() => cached);
      return cached || network;
    }),
  );
});
