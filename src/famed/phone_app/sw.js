// Offline support for the famed phone viewer (ADR-046).
const CACHE = "famed-phone-v1";
const SHELL = [
  "./",
  "./index.html",
  "./app.js",
  "./bundle-crypto.js",
  "./style.css",
  "./manifest.webmanifest",
  "./icon.svg",
  "./icon-180.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((names) => Promise.all(names.filter((name) => name !== CACHE).map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

// Network first for every file, revalidated past the HTTP cache, so app and
// bundle updates arrive as soon as the phone is online; the cache answers only
// when offline.
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin) return;
  event.respondWith(
    fetch(event.request, { cache: "no-cache" })
      .then((response) => {
        if (response.ok && response.status !== 206) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(event.request, copy));
        }
        return response;
      })
      .catch(() => caches.match(event.request, { ignoreSearch: true })),
  );
});
