/* Service worker только для уведомлений: запросы и кэш не трогает, поэтому на работу сайта не влияет. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) {}
  e.waitUntil(self.registration.showNotification(d.title || "Куратор +", {
    body: d.body || "",
    tag: d.tag,
    icon: "/static/apple-touch-icon.png",
    badge: "/static/favicon.png",
    data: { url: d.url || "/" },
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(list => {
    const open = list.find(c => new URL(c.url).origin === self.location.origin);
    if (!open) return self.clients.openWindow(url);
    open.postMessage({ type: "push-open" });
    return open.focus();
  }));
});
