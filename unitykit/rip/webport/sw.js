// Web Port file joiner (service worker).
// Large build files are stored as name.part0001, name.part0002, ... so every file stays under the size limit
// of hosts like GitHub Pages. split-files.json lists them; when the Unity loader asks for the original name,
// this worker streams the parts back together so the loader sees one normal file.
var manifestPromise = null;

function loadManifest() {
  if (!manifestPromise) {
    manifestPromise = fetch(new URL('split-files.json', self.registration.scope).href, { cache: 'no-cache' })
      .then(function (r) { return r.ok ? r.json() : {}; })
      .catch(function () { return {}; });
  }
  return manifestPromise;
}

self.addEventListener('install', function (e) { e.waitUntil(self.skipWaiting()); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('message', function (e) { if (e.data === 'claim') { self.clients.claim(); } });

function partUrl(base, i) {
  var n = String(i);
  while (n.length < 4) { n = '0' + n; }
  return base + '.part' + n;
}

function joinedResponse(base, info) {
  var next = 1;
  var stream = new ReadableStream({
    pull: function (controller) {
      if (next > info.parts) { controller.close(); return; }
      var url = partUrl(base, next++);
      return fetch(url).then(function (r) {
        if (!r.ok) { throw new Error('Could not download ' + url + ' (HTTP ' + r.status + ')'); }
        var reader = r.body.getReader();
        function pump() {
          return reader.read().then(function (step) {
            if (step.done) { return; }
            controller.enqueue(step.value);
            return pump();
          });
        }
        return pump();
      }).catch(function (err) { controller.error(err); });
    }
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': info.type || 'application/octet-stream', 'Content-Length': String(info.size) }
  });
}

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET' || req.mode === 'navigate') { return; }
  var url = new URL(req.url);
  var scope = new URL(self.registration.scope);
  if (url.origin !== scope.origin || url.pathname.indexOf(scope.pathname) !== 0) { return; }
  var rel = decodeURIComponent(url.pathname.substring(scope.pathname.length));
  if (rel === 'split-files.json' || /\.part\d{4}$/.test(rel)) { return; }
  e.respondWith(loadManifest().then(function (manifest) {
    var info = manifest[rel];
    return info ? joinedResponse(url.origin + url.pathname, info) : fetch(req);
  }));
});
