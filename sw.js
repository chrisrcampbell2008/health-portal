// Keeps the app available offline and answers photo, PDF and download addresses by asking an open page.
var CACHE = "health-portal-622973b0de";
var SHELL = ["./", "index.html", "worker.js", "manifest.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png",
  "py/ai.py", "py/analysis.py", "py/export.py", "py/server.py", "py/store.py", "py/boot.py"];
var API = new URL("api/", self.registration.scope).pathname;
self.addEventListener("install", function (e) { e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(SHELL); }).then(function () { return self.skipWaiting(); })); });
self.addEventListener("activate", function (e) {
  e.waitUntil(caches.keys().then(function (ks) { return Promise.all(ks.filter(function (k) { return k.indexOf("health-portal-") === 0 && k !== CACHE && k !== "health-portal-pyodide"; }).map(function (k) { return caches.delete(k); })); }).then(function () { return self.clients.claim(); }));
});
function viaPage(url) {
  return self.clients.matchAll({ type: "window" }).then(function (list) {
    if (!list.length) return new Response("Open the app first.", { status: 503 });
    return new Promise(function (res) {
      // every open page gets asked and the first that owns the portal answers (others ignore it, and these are only reads)
      list.forEach(function (c) {
        var ch = new MessageChannel();
        ch.port1.onmessage = function (e) { res(new Response(e.data.body, { status: e.data.status, headers: e.data.headers })); };
        c.postMessage({ type: "api", method: "GET", path: "/" + url.pathname.slice(API.length) + url.search }, [ch.port2]);
      });
    });
  });
}
self.addEventListener("fetch", function (e) {
  var req = e.request, url = new URL(req.url);
  if (req.method !== "GET") return;
  if (url.origin === location.origin && url.pathname.indexOf(API) === 0) return e.respondWith(viaPage(url));
  if (url.origin === "https://cdn.jsdelivr.net" && url.pathname.indexOf("/pyodide/") === 0) {
    return e.respondWith(caches.open("health-portal-pyodide").then(function (c) { return c.match(req).then(function (hit) { return hit || fetch(req).then(function (r) { if (r.ok) c.put(req, r.clone()); return r; }); }); }));
  }
  if (url.origin === location.origin) {
    e.respondWith(caches.match(req, { ignoreSearch: true }).then(function (hit) { return hit || fetch(req); }));
  }
});
