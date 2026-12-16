/* Minimal PWA Service Worker for ZGRNK Music.
 * Enables native WebAPK installation on Android Chrome while passing all /api/*
 * requests (including HTTP 206 Range audio streams) straight through to the network.
 */
const SHELL_CACHE = 'zgrnk-shell-v1';
const SHELL_URLS = [
  '/player/manifest.webmanifest',
  '/player/icons/icon-192.png',
  '/player/icons/icon-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_URLS)).catch(() => undefined),
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))),
    ),
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Never intercept API calls, auth redirects, or Range audio streams.
  if (url.pathname.startsWith('/api/') || url.pathname === '/player/auth' || req.headers.has('range')) {
    return;
  }
  if (url.pathname.startsWith('/player/icons/') || url.pathname === '/player/manifest.webmanifest') {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req)),
    );
  }
});
