const CACHE_PREFIX = "neogateway-";
const STATIC_ASSET_VERSION = __STATIC_ASSET_VERSION__;
const CACHE_NAME = `neogateway-static-v${STATIC_ASSET_VERSION}`;
// Populate the static cache on demand. Installing an update has no visible
// consumer and must never prefetch resources for a backgrounded application.
self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((cacheNames) =>
        Promise.all(
          cacheNames
            .filter((cacheName) => cacheName.startsWith(CACHE_PREFIX) && cacheName !== CACHE_NAME)
            .map((cacheName) => caches.delete(cacheName))
        )
      )
      .then(() => self.clients.claim())
  );
});

// Only content-addressed public artwork may skip network revalidation.
// WebKit can request the same icon concurrently for several menu surfaces.
const pendingImages = new Map();
function isPublicImage(response, digest) {
  return response && response.status === 200 && response.type === "basic" &&
    !response.redirected && response.headers.get("ETag") === `"${digest}"` &&
    response.headers.get("Content-Type")?.startsWith("image/") &&
    response.headers.get("Cache-Control") === "public, max-age=31536000, immutable";
}

async function publicImage(request, digest) {
  const cache = await caches.open(CACHE_NAME).catch(() => null);
  if (!cache) return fetch(request);
  const hit = await cache.match(request).catch(() => null);
  if (isPublicImage(hit, digest)) return hit;
  const response = await fetch(request);
  if (isPublicImage(response, digest)) {
    await cache.put(request, response.clone()).catch(() => {});
  }
  return response;
}

self.addEventListener("fetch", (event) => {
  const { request } = event;

  if (request.method !== "GET") {
    return;
  }

  const requestUrl = new URL(request.url);
  if (requestUrl.origin !== self.location.origin) {
    return;
  }

  if (request.mode === "navigate") {
    event.respondWith(fetch(request, { cache: "no-store" }));
    return;
  }

  if (!requestUrl.pathname.startsWith("/static/")) {
    return;
  }

  const digest = requestUrl.searchParams.get("v");
  if (request.destination === "image" && requestUrl.pathname.startsWith("/static/images/") &&
      /^[a-f0-9]{64}$/.test(digest) && !request.headers.has("Range") &&
      !["no-store", "reload", "no-cache"].includes(request.cache)) {
    const key = request.url;
    if (!pendingImages.has(key)) {
      pendingImages.set(key, publicImage(request, digest).finally(() => pendingImages.delete(key)));
    }
    event.respondWith(pendingImages.get(key).then(response => response.clone()));
    return;
  }

  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response.ok && response.type === "basic") {
          const responseForCache = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, responseForCache));
        }
        return response;
      })
      .catch(() => caches.match(request))
  );
});
