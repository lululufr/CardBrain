// CardBrain service worker: installable app, instant static assets, offline fallback for pages.
const CACHE = "cardbrain-__VERSION__";
const STATIC = ["/static/style.css", "/static/app.js", "/static/icon.svg", "/static/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(STATIC)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);

  // Cross-origin images (Scryfall, Mythic) are left to the browser's HTTP cache: the worker's CSP
  // (connect-src 'self') would block fetching them from here.
  if (url.origin !== self.location.origin) return;

  if (url.pathname.startsWith("/static/")) {
    event.respondWith(caches.match(req).then((hit) => hit || fetch(req)));
    return;
  }
  // Pages and API: network first, last copy when offline.
  if (req.mode === "navigate" || url.pathname.startsWith("/api/")) {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          // Pages only: never keep a downloaded file (e.g. a database backup) in the offline cache.
          const html = (resp.headers.get("Content-Type") || "").startsWith("text/html");
          if (resp.ok && req.mode === "navigate" && html) caches.open(CACHE).then((c) => c.put(req, resp.clone()));
          return resp;
        })
        .catch(() => caches.match(req).then((hit) => hit || new Response(
          "<!doctype html><meta charset=utf-8><title>Hors ligne</title><p style='font-family:system-ui;padding:24px'>CardBrain est injoignable (hors ligne ?).</p>",
          { headers: { "Content-Type": "text/html; charset=utf-8" } },
        ))),
    );
  }
});

// Price alerts pushed by the server.
self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch { data = { title: "CardBrain", body: event.data?.text() }; }
  event.waitUntil(self.registration.showNotification(data.title || "CardBrain", {
    body: data.body || "",
    icon: "/static/icon-192.png",
    badge: "/static/icon-192.png",
    data: { url: data.url || "/prices" },
    tag: data.title,
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = event.notification.data?.url || "/";
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((wins) => {
    const win = wins.find((w) => new URL(w.url).origin === self.location.origin);
    return win ? win.focus().then((w) => w.navigate(url)) : self.clients.openWindow(url);
  }));
});
