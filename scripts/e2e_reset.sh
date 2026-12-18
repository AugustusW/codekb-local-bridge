#!/usr/bin/env bash
# Reset state between end-to-end runs: vector rows, the file bucket's objects and the CodeKB
# container. The usage ledger (bridge_state volume) is never touched, and this script never
# runs `docker compose down -v`. Prints the ledger's grand_total before and after: they must match.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
BUCKET="${E2E_BUCKET:-codekb-files}"
grand() { "$PY" scripts/e2e_probe.py stats | "$PY" -c 'import json,sys;print(json.load(sys.stdin)["usage"]["grand_total"])'; }

BEFORE="$(grand)"
docker rm -f codekb-e2e >/dev/null 2>&1 || true
docker compose exec -T pgvector psql -q -U bridge -d bridge -c "TRUNCATE vectors" >/dev/null
REMOVED="$("$PY" scripts/e2e_probe.py empty "$BUCKET")"
AFTER="$(grand)"
echo "reset: vectors truncated, $REMOVED objects removed from $BUCKET, codekb-e2e removed"
echo "ledger grand_total before=$BEFORE after=$AFTER"
[ "$BEFORE" = "$AFTER" ] || { echo "ledger changed during reset" >&2; exit 1; }
