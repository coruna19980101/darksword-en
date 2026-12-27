#!/usr/bin/env bash
# ci/selftest.sh — offline assertions for ci/merge_report.py.
#
# Runs the merge on ci/tests/ctx_devices.json (no network) and checks the
# verdict, the vulnerable-window scoring (18.4/18.7.2/18.7.6 in, 18.7.7 and
# up out), the device table, and that re-running keeps exactly one marked
# block in the markdown.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/dsself.XXXXXX")" || exit 2
trap 'rm -rf "$tmp"' EXIT

fail=0
check() { # check <label> <expected> <actual>
  if [ "$2" = "$3" ]; then printf '  ok   %s = %s\n' "$1" "$3"
  else printf '  FAIL %s expected %s got %s\n' "$1" "$2" "$3"; fail=1; fi
}

python3 "$here/merge_report.py" --ctx "$here/tests/ctx_devices.json" \
        --report "$tmp/r" >/dev/null
check verdict UP      "$(jq -r .worker.verdict "$tmp/r.json")"
check total   6       "$(jq -r .worker.devices.total "$tmp/r.json")"
check vuln    3       "$(jq -r .worker.devices.vulnerable "$tmp/r.json")"
check v1877   0       "$(jq -r '[.worker.devices.items[]|select(.ios=="18.7.7")][0].vuln|if . then 1 else 0 end' "$tmp/r.json")"
check v1876   1       "$(jq -r '[.worker.devices.items[]|select(.ios=="18.7.6")][0].vuln|if . then 1 else 0 end' "$tmp/r.json")"
check v265    0       "$(jq -r '[.worker.devices.items[]|select(.ios=="26.5")][0].vuln|if . then 1 else 0 end' "$tmp/r.json")"
check state   active  "$(jq -r '.worker.status.json.device.state' "$tmp/r.json")"

python3 "$here/merge_report.py" --ctx "$here/tests/ctx_devices.json" \
        --report "$tmp/r" >/dev/null
check md_blocks 1 "$(grep -c '<!-- ds:worker-check -->' "$tmp/r.md")"
check md_rows   6 "$(grep -c '^| `[a-f]' "$tmp/r.md")"

[ "$fail" = 0 ] && echo "selftest: PASS" || echo "selftest: FAIL"
exit "$fail"
