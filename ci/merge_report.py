#!/usr/bin/env python3
"""merge_report.py - fold a target_check context into the canary report.

Input is the context JSON written by ci/target_check.sh. The script decides
reachability from the HTTP codes, parses whatever JSON the worker actually
returned, scores each device against the vulnerable window
(18.4 <= iOS < 18.7.7), and rewrites:

    <report>.json   merged under "worker", keeping whatever else lives there
    <report>.md     one marked block, replaced in place on every run

Exit codes mirror the shell wrapper: 0 up, 1 degraded, 2 unreachable.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

MARK_BEGIN = "<!-- ds:worker-check -->"
MARK_END = "<!-- /ds:worker-check -->"
PREVIEW = 240


def jload(body: str):
    body = (body or "").strip()
    if not body or body[0] not in "{[":
        return None
    try:
        return json.loads(body)
    except Exception:
        return None


def as_int(v, default=0):
    try:
        return int(str(v).strip())
    except Exception:
        return default


def as_float(v, default=0.0):
    try:
        return round(float(str(v).strip()), 3)
    except Exception:
        return default


def vulnerable(ios: str | None) -> bool:
    """True inside DarkSword's window: 18.4 through 18.7.6 (patched 18.7.7)."""
    if not ios:
        return False
    parts = str(ios).split(".")
    try:
        major, minor = int(parts[0]), int(parts[1])
        patch = int(parts[2]) if len(parts) > 2 else 0
    except Exception:
        return False
    return major == 18 and 4 <= minor <= 7 and patch < 7


def device_rows(body: str) -> tuple[int, list[dict]]:
    doc = jload(body)
    if doc is None:
        return 0, []
    items = doc.get("items") if isinstance(doc, dict) else doc
    if not isinstance(items, list):
        return 0, []
    total = as_int(doc.get("total")) if isinstance(doc, dict) else len(items)
    rows = []
    for d in items:
        if not isinstance(d, dict):
            continue
        ios = d.get("os_version")
        rows.append({
            "uuid": (d.get("device_uuid") or "")[:12],
            "ip": d.get("ip") or "",
            "ios": ios or "",
            "model": d.get("device_model") or "",
            "status": d.get("status") or "",
            "exploit": d.get("exploit_status") or "",
            "vuln": vulnerable(ios),
        })
    rows.sort(key=lambda r: (not r["vuln"], r["ios"], r["uuid"]))
    return total, rows


def verdict_of(ctx: dict) -> tuple[str, bool]:
    s, h = ctx["status"], ctx["health"]
    scode, hcode = as_int(s["code"]), as_int(h["code"])
    sjson, hjson = jload(s["body"]), jload(h["body"])
    reachable = scode != 0 or hcode != 0
    if not reachable:
        return "DOWN", False
    health_ok = hcode == 200 and isinstance(hjson, dict) and \
        str(hjson.get("status", "")).lower() in ("ok", "healthy", "up")
    if sjson is not None or health_ok:
        return "UP", True
    return "DEGRADED", True


def build_record(ctx: dict) -> dict:
    s, h, d, a = ctx["status"], ctx["health"], ctx["devices"], ctx["auth"]
    v, reachable = verdict_of(ctx)
    total, rows = device_rows(d["body"])
    body = s["body"] or ""
    return {
        "reachable": reachable,
        "verdict": v,
        "status": {
            "path": s["path"], "code": as_int(s["code"]), "ctype": s.get("ctype") or "",
            "latency_s": as_float(s["time"]), "json": jload(body),
            "bytes": len(body), "preview": body[:PREVIEW],
        },
        "health": {
            "path": h["path"], "code": as_int(h["code"]),
            "latency_s": as_float(h["time"]), "json": jload(h["body"]),
        },
        "auth": {"ok": bool(a.get("ok")), "login_code": as_int(a.get("login_code")),
                 "host": a.get("host") or ""},
        "devices": {
            "code": as_int(d["code"]), "total": total, "items": rows,
            "vulnerable": sum(1 for r in rows if r["vuln"]),
        },
    }


def md_block(host: str, at: str, rec: dict) -> str:
    s, h, dv = rec["status"], rec["health"], rec["devices"]
    out = [MARK_BEGIN, f"## Worker check — `{host}`", "",
           f"_{at}_", "",
           "| probe | code | type | latency | note |", "|---|---|---|---|---|"]
    s_note = "json" if s["json"] is not None else "SPA fallback (not json)"
    out.append(f"| `{s['path']}` | {s['code'] or '—'} | {s['ctype'] or '—'} | "
               f"{s['latency_s']}s | {s_note} |")
    h_note = "json" if h["json"] is not None else "no json"
    out.append(f"| `{h['path']}` | {h['code'] or '—'} | json | {h['latency_s']}s | {h_note} |")
    out.append("")
    if rec["auth"]["ok"] and dv["code"] == 401:
        auth_line = (f"login ok but `/api/devices` 401 via "
                     f"`{rec['auth'].get('host') or host}` "
                     f"(worker/proxy strips Authorization; set AUTH_HOST to the upstream)")
    elif rec["auth"]["ok"]:
        auth_line = f"token ok ({rec['auth'].get('host') or host})"
    elif rec["auth"]["login_code"]:
        auth_line = f"login failed ({rec['auth']['login_code']})"
    else:
        auth_line = "not attempted (no DS_USER/DS_PASS)"
    out.append(f"- verdict: **{rec['verdict']}**")
    out.append(f"- inventory: {auth_line}; "
               f"{dv['total']} device(s), {dv['vulnerable']} in window")
    if rec["status"]["json"] is not None:
        out.append(f"- state: `{json.dumps(rec['status']['json'])[:400]}`")
    if dv["items"]:
        out += ["", "| device | ip | ios | model | status | exploit | vuln |",
                "|---|---|---|---|---|---|---|"]
        for r in dv["items"][:50]:
            out.append(f"| `{r['uuid']}` | {r['ip']} | {r['ios']} | {r['model']} | "
                       f"{r['status']} | {r['exploit']} | "
                       f"{'**yes**' if r['vuln'] else 'no'} |")
        if len(dv["items"]) > 50:
            out.append(f"| … | | | | | | +{len(dv['items']) - 50} more |")
    out += ["", MARK_END]
    return "\n".join(out)


def merge_md(path: Path, block: str) -> None:
    text = path.read_text() if path.exists() else "# Canary report\n"
    if MARK_BEGIN in text and MARK_END in text:
        head, rest = text.split(MARK_BEGIN, 1)
        _, tail = rest.split(MARK_END, 1)
        text = head.rstrip() + "\n\n" + block + tail
    else:
        text = text.rstrip() + "\n\n" + block + "\n"
    path.write_text(text.rstrip() + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ctx", required=True)
    ap.add_argument("--report", default="canary_report")
    args = ap.parse_args()

    ctx = json.loads(Path(args.ctx).read_text())
    rec = build_record(ctx)
    at = ctx.get("checked_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    host = ctx.get("host", "")

    jpath = Path(args.report + ".json")
    doc = {}
    if jpath.exists():
        try:
            doc = json.loads(jpath.read_text())
            if not isinstance(doc, dict):
                doc = {"previous": doc}
        except Exception:
            doc = {}
    doc["updated_at"] = at
    doc["target_host"] = host
    doc["worker"] = rec
    jpath.write_text(json.dumps(doc, indent=1) + "\n")

    merge_md(Path(args.report + ".md"), md_block(host, at, rec))

    s, h, dv = rec["status"], rec["health"], rec["devices"]
    print(f"[=] {host} -> {rec['verdict']}")
    print(f"    /status  {s['code']} {s['ctype'] or '?'} "
          f"({s['latency_s']}s, {'json' if s['json'] is not None else 'html'})")
    print(f"    /health  {h['code']} ({h['latency_s']}s)")
    if dv["total"]:
        print(f"    devices  {dv['total']} total, {dv['vulnerable']} in 18.4-18.7 window")
    print(f"[+] wrote {jpath} and {args.report}.md")

    return {"UP": 0, "DEGRADED": 1}.get(rec["verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
