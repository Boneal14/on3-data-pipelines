#!/usr/bin/env bash
# Backfill revenue + downloads through the deployed function.
#   bigpond/scripts/backfill.sh find [SINCE]      # find the earliest date with data (default since 2020-01-01)
#   bigpond/scripts/backfill.sh START [END]       # load START..END (END defaults to yesterday)
# Each call loads 30-day chunks and stops after ~40 minutes; this script keeps
# calling with next_start until the range is done. Safe to re-run: loads MERGE.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ "${1:-}" = "find" ]; then
  exec "$HERE/invoke.sh" "{\"mode\":\"find_earliest\",\"since\":\"${2:-2020-01-01}\"}"
fi

read -r -d '' SUMMARIZE <<'PY' || true
import json, sys
r = json.load(sys.stdin)
for c in r["chunks"]:
    print("    %s..%s  revenue=%5d  positions=%5d  downloads=%5d"
          % (c["start"], c["end"], c["revenue_rows"], c["position_rows"], c["downloads_rows"]), file=sys.stderr)
print("    call total: revenue=%s downloads=%s api_requests=%s seconds=%s done=%s"
      % (r["revenue_rows"], r["downloads_rows"], r["api_requests"], r["seconds"], r["done"]), file=sys.stderr)
print(r["next_start"] or "")
PY

START="${1:?usage: backfill.sh START [END] | backfill.sh find [SINCE]}"
END="${2:-}"
CALL=0
while [ -n "$START" ]; do
  CALL=$((CALL + 1))
  BODY="{\"mode\":\"backfill\",\"start\":\"${START}\"${END:+,\"end\":\"${END}\"}}"
  echo "[call ${CALL}] $(date '+%H:%M:%S') ${BODY}"
  RESP="$("$HERE/invoke.sh" "$BODY")" || { echo "$RESP"; echo "Backfill call failed; rerun with START=${START}"; exit 1; }
  START="$(printf '%s' "$RESP" | python3 -c "$SUMMARIZE")"
done
echo "Backfill complete."
