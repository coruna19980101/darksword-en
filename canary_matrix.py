#!/usr/bin/env python3
"""canary_matrix.py - HTTP canary runner for worker-backed targets.

Targets come from a hosts file (one `label = host` or bare host per line) or
--host. Transport is curl: GET $base/status, fall back to /api/health when
/status is the SPA document, then POST $base/open to ask the target to load the
canary page. No idevice, no WDA, no state on the runner.

State parsing is shape-tolerant: ios / ios_version / product_version / version,
ua / user_agent, ready / ok / healthy / status. The full JSON is kept under
st.json, and st.source records which endpoint actually produced it.

ua_ok is tri-state: True/False only when both sides are known, None (skipped in
the verdict) when the target did not publish a UA. A missing field never turns
into a SPOOFED verdict.
"""
import argparse, json, os, secrets, subprocess, sys, threading, time
from datetime import datetime, timezone
from flask import Flask, Response, request

WEIGHTS = {"jsc": 3, "pac": 3, "angle": 2, "kern": 3, "sbx": 2, "mig": 2}
CORE = ["jsc", "pac", "angle", "kern", "sbx"]
MAX = sum(WEIGHTS.values())
TARGET_HOST = os.environ.get(
    "TARGET_HOST", "https://calm-disk-c5ef.ops-alert-414.workers.dev").rstrip("/")

app = Flask(__name__)
TOKENS, RESULTS = {}, {}
STAGE_JS = ""
LAN = "127.0.0.1"

BOOT = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>canary</title><h3>canary :: %s</h3><pre id=o>running…</pre>
<script>window.CANARY={token:"%s",label:"%s"};</script><script src="/stage_canary.js"></script>"""


@app.get("/t/<token>")
def page(token):
    if token not in TOKENS:
        return Response("unknown token", 404)
    return BOOT % (TOKENS[token], token, TOKENS[token])


@app.get("/stage_canary.js")
def js():
    return Response(STAGE_JS, mimetype="application/javascript")


@app.get("/r")
def record():
    label = TOKENS.get(request.args.get("t", ""))
    if not label:
        return Response("unknown token", 404)
    r = RESULTS.setdefault(label, {})
    s = request.args.get("stage", "?")
    if s == "build":
        r["ua"] = request.args.get("x", "")
    elif s == "start":
        r["started"] = time.time()
    else:
        r[s] = request.args.get("ok") == "1"
        r.setdefault("seen", time.time())
    return Response("ok")


def resolve(entry):
    if entry.startswith(("http://", "https://")):
        return entry.rstrip("/")
    if "." in entry and "/" not in entry:
        return "https://" + entry.rstrip("/")
    return TARGET_HOST + "/" + entry.strip("/")


def load_hosts(path):
    out = []
    for line in open(path):
        line = line.split("#")[0].strip()
        if not line:
            continue
        label, _, entry = line.partition("=")
        if not entry:
            label, entry = "", line
        entry = entry.strip()
        out.append({"label": label.strip() or entry.replace(".", "_").replace("/", "_"),
                    "entry": entry})
    return out


def curl_json(url, timeout):
    """GET url with curl -> (http_code:int, parsed_json|None, body:str, err:str)."""
    p = subprocess.run(["curl", "-sS", "--max-time", str(timeout),
                        "-w", "\n%{http_code}", url],
                       capture_output=True, text=True)
    body, _, code = p.stdout.rpartition("\n")
    try:
        http = int(code)
    except Exception:
        http = 0
    if p.returncode != 0 and http == 0:
        return 0, None, body, p.stderr.strip()[:200]
    stripped = body.strip()
    j = None
    if stripped[:1] in "{[":
        try:
            j = json.loads(stripped)
        except Exception:
            j = None
    return http, j, body, ""


def readiness(j):
    """True/False if the object carries a recognisable readiness field, else None."""
    if not isinstance(j, dict) or not j:
        return None
    for k in ("ready", "ok", "healthy", "status", "state"):
        if k in j:
            v = j[k]
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return bool(v)
            if isinstance(v, str):
                return v.strip().lower() in (
                    "ok", "ready", "healthy", "up", "active", "online", "true")
    return None


def status(base, timeout):
    http, j, body, err = curl_json(base + "/status", timeout)
    out = {"http": http, "source": "/status", "json": j,
           "body_kind": "json" if j is not None else
                        ("html" if body.lstrip()[:1] == "<" else "empty")}
    if err:
        out["error"] = err
    if j is None and http:
        # /status is owned by the SPA catch-all on some deployments; the JSON
        # liveness endpoint is /api/health.
        h, hj, _, _ = curl_json(base + "/api/health", timeout)
        if hj is not None:
            out["source"] = "/api/health"
            out["json"] = hj
            out["health_http"] = h
    j = out["json"] if isinstance(out["json"], dict) else {}
    pick = lambda *ks: next((str(j[k]) for k in ks if j.get(k) not in (None, "")), "")
    out["ios"] = pick("ios", "ios_version", "product_version", "version")
    out["model"] = pick("model", "product_type", "device")
    out["ua"] = pick("ua", "user_agent")
    out["ready"] = readiness(j)
    return out


def open_page(base, url, timeout):
    """Ask the target to open the canary page.

    Returns {http, kind, ctype, supported}. A target that only has the SPA
    catch-all answers POST /open with text/html 200; that is not an open
    endpoint, so the caller must not sit out the timeout waiting for a device
    that was never asked to load anything.
    """
    p = subprocess.run(["curl", "-sS", "--max-time", str(timeout), "-X", "POST",
                        "-H", "Content-Type: application/json",
                        "-d", json.dumps({"url": url}),
                        "-w", "\n%{http_code}\n%{content_type}",
                        base + "/open"], capture_output=True, text=True)
    head, _, ctype = p.stdout.rpartition("\n")
    body, _, code_s = head.rpartition("\n")
    try:
        code = int(code_s)
    except Exception:
        code = 0
    ctype = ctype.strip()
    kind, supported = "text", False
    stripped = body.strip()
    if stripped[:1] in "{[":
        try:
            json.loads(stripped)
            kind, supported = "json", 200 <= code < 300
        except Exception:
            kind = "text"
    elif stripped[:1] == "<":
        kind = "html"
    elif ctype.split(";")[0].strip() == "application/json":
        kind, supported = "json", 200 <= code < 300
    elif 200 <= code < 300:
        kind, supported = "empty", True
    return {"http": code, "kind": kind, "ctype": ctype, "supported": supported}


def ua_check(got, expected):
    """None = skip (nothing to compare), True/False = actual comparison."""
    if not expected or not got:
        return None
    return expected in got or got == expected


def score(r):
    st = r["st"]
    got = sum(w for s, w in WEIGHTS.items() if r.get(s))
    missing = [s for s in CORE if not r.get(s)]
    if st["http"] == 0:
        v = "NO-CONTACT"
    elif st["json"] is None:
        v = "NO-STATE"
    elif st["ready"] is False:
        v = "NOT-READY"
    elif not r.get("seen"):
        v = "NO-DEVICE"
    elif r.get("ua_ok") is False:
        v = "SPOOFED"
    elif not missing:
        v = "CHAIN-READY"
    elif got:
        v = "PARTIAL"
    else:
        v = "BROKEN"
    return got, v, missing


def run(t, args):
    r = RESULTS[t["label"]]
    r["st"] = status(t["base"], args.timeout)
    r["ua_expected"] = r["st"]["ua"]
    if r["st"]["http"] == 0 or r["st"]["ready"] is False:
        r["score"], r["verdict"], r["missing"] = score(r)
        return
    url = f"http://{LAN}:{args.port}/t/{t['token']}"
    r["canary_url"] = url
    op = open_page(t["base"], url, args.timeout)
    r["open_http"] = op["http"]
    r["open_kind"] = op["kind"]
    r["open_supported"] = op["supported"]
    if op["supported"]:
        deadline = time.time() + args.timeout
        while time.time() < deadline and not all(s in r for s in WEIGHTS):
            time.sleep(1)
    r["ua_ok"] = ua_check(r.get("ua", ""), r["ua_expected"])
    r["score"], r["verdict"], r["missing"] = score(r)


def dispatch(targets, args):
    if args.sequential:
        for t in targets:
            run(t, args)
        return
    ths = [threading.Thread(target=run, args=(t, args)) for t in targets]
    for th in ths:
        th.start()
    for th in ths:
        th.join()


def main():
    global STAGE_JS, LAN
    a = argparse.ArgumentParser()
    a.add_argument("--hosts")
    a.add_argument("--host")
    a.add_argument("--stages", required=True)
    a.add_argument("--lan", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8088)
    a.add_argument("--timeout", type=int, default=20)
    a.add_argument("--out", default="canary_report")
    a.add_argument("--sequential", action="store_true")
    args = a.parse_args()
    LAN = args.lan

    STAGE_JS = open(f"{args.stages}/stage_canary.js").read()
    if "window.CANARY" not in STAGE_JS:
        STAGE_JS = ("const T=(window.CANARY||{}).token;const R=(s,ok,x)=>"
                    "fetch(`/r?t=${T}&stage=${s}&ok=${+ok}&x=${encodeURIComponent(x||'')}`);"
                    + STAGE_JS)

    targets = load_hosts(args.hosts) if args.hosts else []
    if args.host:
        m = [t for t in targets if t["label"] == args.host]
        targets = m or [{"label": args.host.replace(".", "_"), "entry": args.host}]
    if not targets:
        sys.exit("no targets")
    for t in targets:
        t["token"] = secrets.token_hex(6)
        t["base"] = resolve(t["entry"])
        TOKENS[t["token"]] = t["label"]
        RESULTS[t["label"]] = {}

    threading.Thread(target=lambda: app.run(host="0.0.0.0", port=args.port,
                                            threaded=True), daemon=True).start()
    time.sleep(0.5)

    dispatch(targets, args)

    rows, bad = [], 0
    for t in targets:
        r = RESULTS[t["label"]]
        st = r["st"]
        marks = " ".join(f"{s}:{'P' if r.get(s) else 'F'}" for s in WEIGHTS)
        ua = "–" if r.get("ua_ok") is None else ("P" if r["ua_ok"] else "F")
        rows.append(f"| {t['label']} | {st['http']} | {st['source']} | "
                    f"{st.get('ios') or '-'} | {ua} | {marks} | "
                    f"{r.get('score', 0)}/{MAX} | {r.get('verdict')} |")
        if r.get("verdict") != "CHAIN-READY":
            bad += 1

    md = ["# Canary matrix", f"_{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}_", "",
          f"TARGET_HOST: `{TARGET_HOST}`", "",
          "| target | http | src | ios | ua | stages | score | verdict |",
          "|---|---|---|---|---|---|---|---|"] + rows
    notes = []
    for t in targets:
        r = RESULTS[t["label"]]
        if r["st"].get("body_kind") == "html":
            notes.append(f"- **{t['label']}**: `/status` returned HTML (SPA catch-all); "
                         f"state read from `{r['st']['source']}`")
        if r.get("ua_ok") is None:
            notes.append(f"- **{t['label']}**: UA check skipped (no expected UA published)")
        if r.get("open_http") and not r.get("open_supported"):
            notes.append(f"- **{t['label']}**: `POST /open` answered {r['open_http']} "
                         f"({r.get('open_kind')}) — no remote-open endpoint "
                         f"(SPA catch-all); no device can be driven, NO-DEVICE")
    if notes:
        md += ["", "## Notes"] + notes
    json.dump(RESULTS, open(f"{args.out}.json", "w"), indent=1)
    open(f"{args.out}.md", "w").write("\n".join(md) + "\n")
    print("\n".join(md))
    sys.exit(0 if bad == 0 else
             2 if any(v["verdict"] == "NO-CONTACT" for v in RESULTS.values()) else 1)


if __name__ == "__main__":
    main()
