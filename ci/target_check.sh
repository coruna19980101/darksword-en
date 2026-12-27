#!/usr/bin/env bash
# ci/target_check.sh — reachability + device-state check for the DarkSword control plane.
#
# The control plane is a Cloudflare Worker: TLS only, one hostname, no TCP port
# to dial, so the old socket check is replaced by an HTTP GET via curl against
# $TARGET_HOST$STATUS_PATH. On the current deployment /status is swallowed by
# the SPA catch-all (text/html), so the script detects that and falls back to
# $HEALTH_PATH (JSON). With DS_USER/DS_PASS set it logs in, pulls /api/devices,
# flags every device inside the vulnerable window (18.4 <= iOS < 18.7.7) and
# merges the whole record into $REPORT.json and the marked block of $REPORT.md.
#
# The current edge Worker deletes the Authorization header, and the admin app
# authenticates with `Authorization: Bearer <jwt>` only (no cookies). Login
# still succeeds through the Worker, but every authenticated call is 401 there.
# Set AUTH_HOST to the upstream (origin) when inventory is wanted through that
# Worker; status/health keep probing TARGET_HOST.
#
# Usage:
#   ci/target_check.sh
#   TARGET_HOST=https://host DS_USER=admin DS_PASS=... ci/target_check.sh
#   TARGET_HOST=https://worker AUTH_HOST=https://origin DS_USER=... DS_PASS=... ci/target_check.sh
#
# Exit: 0 up + JSON state captured, 1 reachable but degraded, 2 unreachable.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v curl >/dev/null || { echo "curl required" >&2; exit 2; }
command -v jq   >/dev/null || { echo "jq required"   >&2; exit 2; }

TARGET_HOST="${TARGET_HOST:-${PUBLIC_BASE_URL:-https://calm-disk-c5ef.ops-alert-414.workers.dev}}"
TARGET_HOST="${TARGET_HOST%/}"
AUTH_HOST="${AUTH_HOST:-$TARGET_HOST}"
AUTH_HOST="${AUTH_HOST%/}"
STATUS_PATH="${STATUS_PATH:-/status}"
HEALTH_PATH="${HEALTH_PATH:-/api/health}"
DEVICES_PATH="${DEVICES_PATH:-/api/devices}"
LOGIN_PATH="${LOGIN_PATH:-/api/auth/login}"
REPORT="${REPORT:-canary_report}"
TIMEOUT="${TIMEOUT:-12}"
UA="${DS_CHECK_UA:-darksword-target-check/1.0}"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/dscheck.XXXXXX")" || exit 2
trap 'rm -rf "$tmp"' EXIT

# fetch_on <base> <name> <path> [curl args...]
# writes <name>.code, <name>.time, <name>.ctype, <name>.body, <name>.err
fetch_on() {
  local base="$1" n="$2" p="$3"; shift 3
  local out code time ctype
  : > "$tmp/$n.body"; : > "$tmp/$n.hdr"
  out="$(curl -sS -m "$TIMEOUT" -A "$UA" \
           -o "$tmp/$n.body" -D "$tmp/$n.hdr" \
           -w '%{http_code}\n%{time_total}' \
           "$base$p" "$@" 2>"$tmp/$n.err")" || true
  code="$(printf '%s\n' "$out" | sed -n '1p')"
  time="$(printf '%s\n' "$out" | sed -n '2p')"
  [ -n "$code" ] || code="000"
  [ -n "$time" ] || time="0"
  ctype="$(tr -d '\r' < "$tmp/$n.hdr" \
           | awk 'BEGIN{IGNORECASE=1}/^content-type:/{print $2; exit}' \
           | sed 's/;$//')"
  printf '%s' "$code" > "$tmp/$n.code"
  printf '%s' "$time" > "$tmp/$n.time"
  printf '%s' "$ctype" > "$tmp/$n.ctype"
}

fetch() { fetch_on "$TARGET_HOST" "$@"; }

is_json() {
  [ -s "$1" ] || return 1
  head -c1 "$1" | tr -d '[:space:]' | grep -q '[{\[]'
}

echo "[*] GET $TARGET_HOST$STATUS_PATH"
fetch status "$STATUS_PATH" -H 'Accept: application/json'
scode="$(cat "$tmp/status.code")"
sctype="$(cat "$tmp/status.ctype")"
printf '    -> %s %s %ss%s\n' "$scode" "${sctype:-no-content-type}" \
       "$(cat "$tmp/status.time")" \
       "$(is_json "$tmp/status.body" && echo ' (json)' || echo ' (not json -> health fallback)')"

fetch health "$HEALTH_PATH" -H 'Accept: application/json'
hcode="$(cat "$tmp/health.code")"
printf '    -> %s %s %ss\n' "$hcode" "$(cat "$tmp/health.ctype")" "$(cat "$tmp/health.time")"

# --- optional authenticated inventory -------------------------------------
auth=0; lcode=000; token=""
if [ -n "${DS_USER:-}" ] && [ -n "${DS_PASS:-}" ]; then
  fetch_on "$AUTH_HOST" login "$LOGIN_PATH" -X POST -H 'Content-Type: application/json' \
        --data-binary "$(jq -nc --arg u "$DS_USER" --arg p "$DS_PASS" \
                          '{username:$u,password:$p}')"
  lcode="$(cat "$tmp/login.code")"
  if [ "$lcode" = "422" ]; then          # deployed build only parses form bodies
    fetch_on "$AUTH_HOST" login "$LOGIN_PATH" -X POST \
          --data-urlencode "username=$DS_USER" --data-urlencode "password=$DS_PASS"
    lcode="$(cat "$tmp/login.code")"
  fi
  token="$(jq -r '.access_token // empty' "$tmp/login.body" 2>/dev/null)"
  [ -n "$token" ] && auth=1
  printf '    -> login %s%s (%s)\n' "$lcode" "$([ "$auth" = 1 ] && echo ' (token ok)' || echo ' (no token)')" "$AUTH_HOST"
fi

if [ "$auth" = 1 ]; then
  fetch_on "$AUTH_HOST" devices "$DEVICES_PATH?limit=500" -H "Authorization: Bearer $token"
  dcode="$(cat "$tmp/devices.code")"
  if [ "$dcode" = "401" ] && [ "$AUTH_HOST" = "$TARGET_HOST" ]; then
    printf '    -> /api/devices 401 via %s: Authorization stripped by the Worker? set AUTH_HOST=<origin>\n' "$TARGET_HOST"
  fi
else
  : > "$tmp/devices.body"; : > "$tmp/devices.hdr"; : > "$tmp/devices.err"
  printf '000' > "$tmp/devices.code"; printf '0' > "$tmp/devices.time"; : > "$tmp/devices.ctype"
fi

jq -n \
  --arg  host "$TARGET_HOST" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --arg  sp "$STATUS_PATH"  --arg sc "$scode" --arg sct "$sctype" \
  --arg  st "$(cat "$tmp/status.time")" --rawfile sb "$tmp/status.body" \
  --arg  hp "$HEALTH_PATH"  --arg hc "$hcode" --arg ht "$(cat "$tmp/health.time")" \
  --rawfile hb "$tmp/health.body" \
  --arg  dp "$DEVICES_PATH" --arg dc "$(cat "$tmp/devices.code")" \
  --rawfile db "$tmp/devices.body" \
  --arg  lc "$lcode" --argjson auth "$auth" --arg ah "$AUTH_HOST" \
  '{host:$host, checked_at:$at,
    status:  {path:$sp, code:$sc, ctype:$sct, time:$st, body:$sb},
    health:  {path:$hp, code:$hc, time:$ht, body:$hb},
    devices: {path:$dp, code:$dc, body:$db},
    auth:    {ok:($auth==1), login_code:$lc, host:$ah}}' > "$tmp/ctx.json" \
  || { echo "failed to assemble context" >&2; exit 2; }

python3 "$here/merge_report.py" --ctx "$tmp/ctx.json" --report "$REPORT"
rc=$?
exit "$rc"
