// Service worker for the aanya PWA.
//
// Deliberately narrow: this app's entire value is a live connection to
// aanya's real brain (chat, streamed activity, background tasks) — none of
// that is meaningfully usable offline. So the worker only caches the static
// app SHELL (HTML/CSS/JS/icons/manifest) for fast/offline load and iOS
// installability, and never touches API traffic (/ask, /ask/stream,
// /conversations, /transcribe, /tasks, /schedules, /device/*) — those always
// go straight to the network so a stale cache can never serve a stale
// answer or a phantom conversation.
const CACHE_NAME = 'aanya-shell-v12';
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
  '/device', '/sync', '/health', '/webhook', '/ws',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_FILES)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isApiPath(pathname) {
  return API_PREFIXES.some((p) => pathname === p || pathname.startsWith(p + '/'));
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return; // never intercept POST (/ask, /transcribe, ...)

  const url = new URL(req.url);
  if (url.origin !== self.location.origin || isApiPath(url.pathname)) {
    return; // let the network handle it directly
  }

  // Shell asset: cache-first, falling back to network, refreshing the cache
  // in the background so the next load picks up a deployed change.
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
    })
  );
});
