/* casa Mail – Service Worker: installierbar + Push. Kein Offline-Cache (Mails immer frisch vom Server). */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});   // Netz wie gehabt; Handler macht die Seite installierbar

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = { titel: 'Mail', text: e.data && e.data.text() }; }
  e.waitUntil(self.registration.showNotification(d.titel || 'Neue wichtige Mail', {
    body: d.text || '', tag: d.tag || 'mail', renotify: true,
    icon: '/icons/mail-192.png', badge: '/icons/mail-192.png',
    data: { url: d.thread ? '/?thread=' + encodeURIComponent(d.thread) : '/' },
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL(e.notification.data?.url || '/', self.location.origin).href;
  e.waitUntil((async () => {
    const offen = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of offen) {
      if (new URL(c.url).origin === self.location.origin) {
        await c.focus();
        c.postMessage({ typ: 'oeffne', url });
        return;
      }
    }
    await self.clients.openWindow(url);
  })());
});
