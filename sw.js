/* Zynk offline PWA.
 * Caches the controller shell (HTML/CSS/JS are one inline file, plus the
 * manifest, QR-scanner lib and icons) so the gamepad opens with no Wi-Fi.
 * The pairing socket (/ws) and per-session QR/PIN pages are never cached.
 *
 * The cache name is the update mechanism: index.html is served no-store,
 * so a phone keeps serving the cached shell until the version changes.
 * Bump it whenever the shell changes (UI polish: one-tap clipboard, compact quick-search pill, OpenCode toggle, full-width list cards with icon refresh + auto-load on open, live seekable Now Playing progress).
 */
const CACHE = 'zynk-v23';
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
  if (url.pathname.startsWith('/transfer')) return;      // live file transfer
  if (url.pathname.startsWith('/notifications')) return; // live PC notifications
  if (url.pathname.startsWith('/push')) return;          // push key / subscriptions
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

/* ---- Real phone push -------------------------------------------------
 * The PC sends an encrypted Web Push message (RFC 8291) signed with the
 * install's VAPID key. This handler decrypts it with the browser's
 * PushManager subscription keys and shows a native phone notification -
 * which works even when the Zynk page is closed.
 */
self.addEventListener('push', (e) => {
  let data = {};
  try {
    data = e.data ? e.data.json() : {};
  } catch (err) {
    try { data = { title: 'PC notification', body: e.data ? e.data.text() : '' }; }
    catch (err2) { data = { title: 'PC notification' }; }
  }
  const title = String(data.title || 'PC notification').slice(0, 120);
  const body = String(data.body || '').slice(0, 300);
  const tag = String(data.tag || 'zynk-notify').slice(0, 80);
  const url = String(data.url || '/');
  e.waitUntil(
    self.registration.showNotification(title, {
      body,
      tag,
      icon: '/icons/icon-192.png',
      badge: '/icons/icon-192.png',
      data: { url },
    })
  );
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const target = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true })
      .then((list) => {
        for (const client of list) {
          if ('focus' in client) {
            client.navigate(target);
            return client.focus();
          }
        }
        return self.clients.openWindow(target);
      })
  );
});
