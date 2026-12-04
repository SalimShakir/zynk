/* Zynk offline PWA.
 * Caches the controller shell (HTML/CSS/JS are one inline file, plus the
 * manifest, QR-scanner lib and icons) so the gamepad opens with no Wi-Fi.
 * The pairing socket (/ws) and per-session QR/PIN pages are never cached.
 */
const CACHE = 'zynk-v1';
const SHELL = [
  '/',
  '/index.html',
  '/manifest.json',
  '/jsqr.min.js',
  '/icons/icon-180.png',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/icon-maskable-512.png',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE)
      .then((c) => c.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;   // never touch cross-origin
  if (url.pathname.startsWith('/ws')) return;   // live pairing socket
  if (url.pathname.startsWith('/qr')) return;   // session QR image + PIN page
  // Cache-first shell, refreshed in the background (stale-while-revalidate).
  e.respondWith(
    caches.match(req).then((hit) => {
      const net = fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(req, copy));
          }
          return res;
        })
        .catch(() => hit);
      return hit || net;
    })
  );
});
