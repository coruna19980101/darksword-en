// deploy/edge-proxy-worker.js — corrected transparent edge proxy.
//
// Differences from the currently deployed worker source:
//   1. `new URL(pathname + search, ORIGIN)` instead of `ORIGIN + pathname`.
//      The old code ended ORIGIN with "/" while pathname starts with "/", so
//      every upstream request was "//status", "//api/health". Cloudflare's edge
//      collapses a leading "//" today, so it happens to work, but a non-
//      normalising upstream 404s every path.
//   2. The Authorization header is forwarded. The admin SPA stores the JWT in
//      localStorage and sends `Authorization: Bearer <token>` on every call
//      (no cookies exist). Deleting it makes login succeed but every
//      authenticated route return 401 through the proxy.
//   3. A failed upstream fetch returns 502 instead of throwing, which would
//      surface as a generic Workers 1101 and hide the tunnel being down.
//
// Quick tunnel note: the trycloudflare hostname rotates when cloudflared
// restarts. Update ORIGIN (or move to a named tunnel) when that happens.
//
// Deploy: wrangler deploy deploy/edge-proxy-worker.js --name <worker-name>

const ORIGIN = "https://abroad-newsletter-correspondence-immigrants.trycloudflare.com";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const dest = new URL(url.pathname + url.search, ORIGIN);
    const headers = new Headers(request.headers);
    const init = { method: request.method, headers };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }
    try {
      return await fetch(dest, init);
    } catch (err) {
      return new Response(`upstream unavailable: ${err?.message || err}\n`, {
        status: 502,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
  },
};
