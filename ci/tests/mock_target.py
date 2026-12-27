#!/usr/bin/env python3
"""mock_target.py - local stand-in for a worker-backed target.

Used by ci/selftest.sh (offline) to drive canary_matrix.py end to end without a
phone or the real worker:

  /status          JSON ready + ios/model/ua        -> proves the normal path
  /spa/status      HTML (SPA catch-all)             -> proves the /api/health fallback
  /spa/api/health  {"status":"ok"}
  /down/status     {"ready": false}                 -> proves an explicit not-ready
  /down/api/health {"status":"ok"}                     is not overridden by health
  POST /open       plays the device: loads the canary page, posts stage results
                   and the UA back to the matrix runner.

Usage: mock_target.py [port]
"""
import json
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1")
STAGES = ("jsc", "pac", "angle", "kern", "sbx", "mig")


def play_device(canary_url: str) -> None:
    """Emulate a browser that loaded the canary page and ran the stage probes."""
    try:
        with urllib.request.urlopen(canary_url, timeout=5) as r:
            html = r.read().decode()
            if "/stage_canary.js" not in html:
                return
        u = urllib.parse.urlparse(canary_url)
        root = f"{u.scheme}://{u.netloc}"
        token = u.path.rstrip("/").rsplit("/", 1)[-1]

        def post(stage, ok, x=""):
            q = f"{root}/r?t={token}&stage={stage}&ok={int(ok)}&x={urllib.parse.quote(x)}"
            urllib.request.urlopen(q, timeout=5).read()

        post("start", True)
        for s in STAGES:
            post(s, True)
        post("build", True, UA)
    except Exception as exc:
        print(f"  mock device error: {exc}", file=sys.stderr)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, code=200):
        body = b"<!doctype html><html><head><title>SPA</title></head><body></body></html>"
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/status":
            return self.send_json({"ready": True, "ios": "18.6", "model": "iPhone15,3", "ua": UA})
        if p == "/api/health":
            return self.send_json({"status": "ok"})
        if p == "/spa/status":
            return self.send_html()                       # SPA catch-all
        if p == "/spa/api/health":
            return self.send_json({"status": "ok"})
        if p == "/down/status":
            return self.send_json({"ready": False})
        if p == "/down/api/health":
            return self.send_json({"status": "ok"})
        return self.send_html(404)

    def do_POST(self):
        p = self.path.split("?")[0]
        if p in ("/open", "/spa/open"):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                url = json.loads(self.rfile.read(n) or b"{}").get("url", "")
            except Exception:
                url = ""
            if url:
                threading.Thread(target=play_device, args=(url,), daemon=True).start()
            return self.send_json({"opened": bool(url)})
        return self.send_json({"detail": "Not Found"}, 404)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"mock target on http://127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()
