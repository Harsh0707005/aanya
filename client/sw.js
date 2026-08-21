// Service worker for the aanya PWA.
//
// Network-only: no CacheStorage, no offline shell, no stale assets.
// Every request goes straight to the network so deployed fixes and API
// responses are always fresh.
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

// GET only — and even then this is a plain pass-through that exists purely
// so the app still registers as installable (some browsers want a fetch
// handler present). It caches nothing.
//
// Non-GET requests are deliberately NOT intercepted: returning without
// calling respondWith() hands them straight to the browser's own network
// stack, untouched. `event.respondWith(fetch(event.request))` re-issues the
// request from the Request object, and on iOS Safari a multipart/form-data
// body does not reliably survive that round trip — the server then sees a
// POST with no parsable body at all, which is exactly the
// "body.file: Field required" failure that made every PWA file upload fail
// while the identical curl upload (no service worker in the path) succeeded.
// A network-only worker gains nothing from intercepting anyway, so this is
// removing pure risk, not trading a feature away.
self.addEventListener('fetch', (event) => {
  if (event.request.method !== 'GET') return;
  event.respondWith(fetch(event.request));
});
