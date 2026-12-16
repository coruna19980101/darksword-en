# ci/ — control-plane checks

The control plane is a Cloudflare Worker, not a host with an open port, so the
old socket check is replaced by an HTTP probe over curl.

## Files

| file | purpose |
|---|---|
| `target_check.sh` | curl probe of `$TARGET_HOST/status`, JSON fallback to `/api/health`, optional authenticated device inventory |
| `merge_report.py` | parses the responses, scores devices against the vulnerable window, merges into the report |
| `selftest.sh` | offline assertions for the parser and the vulnerable-window scoring |
| `tests/ctx_devices.json` | fixture context used by the selftest |

## Usage

```bash
# reachability only
ci/target_check.sh

# with inventory (admin credentials, never committed)
TARGET_HOST=https://calm-disk-c5ef.ops-alert-414.workers.dev \
DS_USER="$DS_USER" DS_PASS="$DS_PASS" \
ci/target_check.sh

# with inventory through a Worker that strips Authorization:
# probe status/health on the Worker, authenticate against its upstream origin
TARGET_HOST=https://calm-disk-c5ef.ops-alert-414.workers.dev \
AUTH_HOST=https://abroad-newsletter-correspondence-immigrants.trycloudflare.com \
DS_USER="$DS_USER" DS_PASS="$DS_PASS" \
ci/target_check.sh

# parser regression, no network
ci/selftest.sh
```

Outputs `canary_report.json` (record under `.worker`) and `canary_report.md`
(a single marked block, replaced in place on each run). Exit codes: `0` up and
JSON state captured, `1` reachable but degraded, `2` unreachable — safe as a CI
gate.

## Behaviour notes

- `/status` on the current deployment returns the SPA document (`text/html`,
  200) because the frontend catch-all owns every non-`/api/` path. The script
  detects a non-JSON body and falls back to `/api/health`, recording both probes
  so the report shows why.
- If `/status` ever starts returning JSON, that body is parsed and stored under
  `worker.status.json` verbatim; no endpoint change is needed.
- Login is tried as JSON first and retried form-encoded on `422`, because the
  deployed build only parses form bodies.
- The current edge Worker (`calm-disk-c5ef.ops-alert-414.workers.dev`) is a
  transparent proxy to a trycloudflare origin and deletes the `Authorization`
  header. The admin app authenticates with `Authorization: Bearer <jwt>` only
  (no cookies), so login through the Worker returns a token but `/api/devices`
  and `/api/auth/me` answer `401` through it. `AUTH_HOST` moves login and
  inventory to the origin while `TARGET_HOST` still probes the edge; the report
  flags the 401 case with a hint when `AUTH_HOST` was left unset.
- `POST /open` is not implemented by the DarkSword backend: the SPA catch-all
  answers `200 text/html`. `canary_matrix.py` classifies `/open` responses and
  skips the stage wait when it is not a JSON open endpoint, so a row shows
  `NO-DEVICE` with that note instead of blocking for the timeout.
- Inventory is read from `GET /api/devices?limit=500` (`{total, items}`).
  Vulnerable window: iOS 18.4 through 18.7.6 — 18.7.7 and anything newer score
  `vuln=false`.
- Responses are stored as a 240-byte preview plus byte count; the full HTML
  document is never written into the report.

## CI step

```yaml
      - name: Control plane check
        env:
          TARGET_HOST: https://calm-disk-c5ef.ops-alert-414.workers.dev
          DS_USER: ${{ secrets.DS_USER }}
          DS_PASS: ${{ secrets.DS_PASS }}
        run: ci/target_check.sh

      - uses: actions/upload-artifact@v4
        if: always()
        with: {name: canary-report, path: "canary_report.*"}
```

`1` and `2` both fail the step; keep `2` distinct in dashboards — it means the
worker or DNS is down, not that a probe regressed.
