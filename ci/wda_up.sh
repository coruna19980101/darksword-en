#!/usr/bin/env bash
# ci/wda_up.sh LABEL [TIMEOUT] — block until the target's worker reports ready.
#
# Replaces the old "start WebDriverAgent and wait for a port" gate. The runner
# is stateless now, so the only readiness signal is HTTP: poll $base/status and
# fall back to $base/api/health when /status is the SPA document. An explicit
# not-ready in /status is honoured (no health fallback) so a draining target
# cannot pass on the liveness endpoint alone.
#
# Entry resolution mirrors canary_matrix.py:
#   http(s)://...  -> as-is
#   host.tld       -> https://host.tld
#   /path          -> $TARGET_HOST + /path
set -euo pipefail
L=${1:?label}; T=${2:-90}
HOSTS=${HOSTS:-hosts.txt}
TARGET_HOST=${TARGET_HOST:-https://calm-disk-c5ef.ops-alert-414.workers.dev}
TARGET_HOST=${TARGET_HOST%/}

ENTRY=$(awk -F= -v l="$L" '
  { line=$0; sub(/#.*/, "", line) }
  { split(line, p, "="); lab=p[1]; gsub(/^[ \t]+|[ \t]+$/, "", lab) }
  lab==l { v=substr(line, index(line,"=")+1); gsub(/^[ \t]+|[ \t]+$/, "", v); print v; exit }
' "$HOSTS")
[ -n "$ENTRY" ] || { echo "!! $L not in $HOSTS"; exit 1; }

case "$ENTRY" in
  http*) URL=${ENTRY%/} ;;
  /*)    URL="$TARGET_HOST$ENTRY" ;;
  *.*)   URL="https://${ENTRY%/}" ;;
  *)     URL="$TARGET_HOST/$ENTRY" ;;
esac

# state_of <json> -> ready | notready | unknown
state_of() {
  local s
  s=$(printf '%s' "$1" | jq -r '
    if type != "object" or length == 0 then "unknown"
    elif has("ready") then (.ready|tostring)
    elif has("ok") then (.ok|tostring)
    elif has("healthy") then (.healthy|tostring)
    elif has("status") then (.status|tostring)
    elif has("state") then (.state|tostring)
    else "unknown" end' 2>/dev/null) || s="unknown"
  case "${s,,}" in
    true|1|ok|ready|healthy|up|active|online)              echo ready ;;
    false|0|no|offline|down|error|degraded|notready|not-ready|draining) echo notready ;;
    *)                                                     echo unknown ;;
  esac
}

# status_body <url> -> prints body+state on one line "state<TAB>body"; empty if not JSON
probe_json() {
  local out code body
  out=$(curl -sS --max-time 5 -w '\n%{http_code}' "$1" 2>/dev/null || true)
  code=${out##*$'\n'}; body=${out%$'\n'*}
  [ "${code:-0}" -ge 200 ] && [ "${code:-0}" -lt 300 ] || return 0
  printf '%s' "$body" | jq -e 'type=="object" and length>0' >/dev/null 2>&1 || return 0
  printf '%s\t%s' "$(state_of "$body")" "$body"
}

last=0
for _ in $(seq "$T"); do
  p=$(probe_json "$URL/status")
  if [ -n "$p" ]; then
    st=${p%%$'\t'*}; body=${p#*$'\t'}
    case "$st" in
      ready|unknown) echo "$body"; exit 0 ;;
      notready)      sleep 1; continue ;;
    esac
  fi
  last=${code:-$last}

  # /status is HTML on the current worker (SPA catch-all): ask the JSON endpoint.
  p=$(probe_json "$URL/api/health")
  if [ -n "$p" ]; then
    st=${p%%$'\t'*}; body=${p#*$'\t'}
    case "$st" in
      ready|unknown) echo "$body"; exit 0 ;;
    esac
  fi
  sleep 1
done

echo "!! $L not ready after ${T}s (last http=${last:-0})"
exit 1
