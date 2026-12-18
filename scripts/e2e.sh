#!/usr/bin/env bash
# End-to-end acceptance (plan Task 11): an unmodified CodeKB container indexes a public repo
# through the bridge. Spends real model tokens: only run within an approved budget.
#
#   bash scripts/e2e.sh                  baseline
#   bash scripts/e2e.sh --drop bedrock   negative control: CodeKB loses one endpoint override
#   (also --drop s3vectors, --drop s3)   and the real AWS host is pointed at 127.0.0.1
#
# Batch backend: E2E_CODEKB_SET="CODEKB_BEDROCK_READ_TIMEOUT=86400 CODEKB_LLM_STARTUP_CHECK=false
# CODEKB_SUMMARIZATION_CONCURRENCY=40" E2E_READY_TIMEOUT_S=14400 bash scripts/e2e.sh
#
# Does not use CodeKB's run-container.sh (it forwards the shell's AWS_* and mounts ~/.aws).
# Results: ~/.local/state/codekb-local-bridge/e2e-runs/<timestamp>-<mode>/ (outside the repository:
# the run directory holds the generated CodeKB env file, which contains the shared secret).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
DROP=""
if [ "${1:-}" = "--drop" ]; then DROP="${2:?--drop needs bedrock, s3vectors or s3}"; fi
case "$DROP" in ""|bedrock|s3vectors|s3) ;; *) echo "unknown --drop $DROP" >&2; exit 2 ;; esac
MODE="${DROP:-baseline}"
TAG="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_tag"])' compat/codekb.json)"
IMAGE="${CODEKB_IMAGE:-codekb:$TAG}"
SECRETS_DIR="${BRIDGE_SECRETS_DIR:-$HOME/.config/codekb-bridge}"
BUCKET="$(sed -n 's/^CODEKB_S3_BUCKET=//p' examples/codekb.env.example)"
READY_TIMEOUT_S="${E2E_READY_TIMEOUT_S:-1800}"
OUT="${E2E_OUT_DIR:-$HOME/.local/state/codekb-local-bridge/e2e-runs}/$(date -u +%Y%m%dT%H%M%SZ)-$MODE"
mkdir -p "$OUT"
API="http://127.0.0.1:8000/api"
log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$OUT/run.log"; }

bash scripts/e2e_reset.sh | tee -a "$OUT/run.log"
docker compose up -d >/dev/null
for _ in $(seq 60); do curl -fs 127.0.0.1:8787/healthz >/dev/null && break; sleep 2; done
"$PY" scripts/e2e_probe.py stats > "$OUT/stats_A.json"

# CodeKB env from the example: the generated secret, and without the dropped override.
umask 077
ENV_FILE="$OUT/codekb.env"
# Removes matching lines (sed -i differs on GNU/BSD). grep exits 1 when no line is left, 2 on error.
drop_line() {
  local rc=0
  grep -v -- "$1" "$ENV_FILE" > "$ENV_FILE.tmp" || rc=$?
  [ "$rc" -le 1 ] || { rm -f "$ENV_FILE.tmp"; echo "drop_line: grep failed on $ENV_FILE" >&2; exit 1; }
  mv "$ENV_FILE.tmp" "$ENV_FILE"
}
sed -e "s|^AWS_SECRET_ACCESS_KEY=.*|AWS_SECRET_ACCESS_KEY=$(tr -d '\n' < "$SECRETS_DIR/bridge_secret_access_key")|" \
    examples/codekb.env.example > "$ENV_FILE"
# E2E_CODEKB_SET="KEY=VALUE KEY=VALUE": replace those CodeKB settings (batch mode needs three).
for kv in ${E2E_CODEKB_SET:-}; do
  key="${kv%%=*}"
  drop_line "^$key="
  echo "$kv" >> "$ENV_FILE"
done
# CodeKB forces virtual-hosted S3 addressing (bucket in the host name), so the bucket's host
# name must resolve to the Docker host; SeaweedFS accepts it through -s3.domainName.
# shellcheck source=compose_network.sh
. scripts/compose_network.sh
NETWORK="$(compose_front_network)" || exit 1
compose_check_bridge_host "$ENV_FILE" || exit 1
ADD_HOSTS=(--network "$NETWORK" --add-host "$BUCKET.host.docker.internal:host-gateway")
case "$DROP" in
  bedrock)   drop_line '^AWS_ENDPOINT_URL_BEDROCK_RUNTIME='
             BLOCKED=(bedrock-runtime.us-east-1.amazonaws.com) ;;
  s3vectors) drop_line '^AWS_ENDPOINT_URL_S3VECTORS='
             # botocore's endpoint rules send S3 Vectors to *.api.aws (client.meta.endpoint_url
             # still prints amazonaws.com); block both.
             BLOCKED=(s3vectors.us-east-1.api.aws s3vectors.us-east-1.amazonaws.com) ;;
  s3)        drop_line '^AWS_ENDPOINT_URL_S3='
             BLOCKED=(s3.amazonaws.com s3.us-east-1.amazonaws.com "$BUCKET.s3.amazonaws.com" "$BUCKET.s3.us-east-1.amazonaws.com") ;;
  *)         BLOCKED=() ;;
esac
for h in "${BLOCKED[@]+"${BLOCKED[@]}"}"; do ADD_HOSTS+=(--add-host "$h:127.0.0.1"); done
OVERRIDES="$(grep -c '^AWS_ENDPOINT_URL_' "$ENV_FILE" || true)"
log "mode=$MODE endpoint overrides=$OVERRIDES blocked=${BLOCKED[*]+${BLOCKED[*]}}"
OBJECTS_A="$("$PY" scripts/e2e_probe.py objects "$BUCKET")"

if [ -n "$DROP" ]; then
  # Prove the block holds from inside the same image before CodeKB starts.
  if ! docker run --rm --entrypoint python3 -v "$ROOT/scripts/e2e_block_check.py:/tmp/block_check.py:ro" \
      "${ADD_HOSTS[@]}" "$IMAGE" /tmp/block_check.py "$DROP" "$BUCKET" 2>&1 \
      | { grep -v '^WARNING: The requested image' || true; } | tee -a "$OUT/run.log"; then
    log "block check failed: not running CodeKB"; exit 1
  fi
fi
docker rm -f codekb-e2e >/dev/null 2>&1 || true
docker run -d --name codekb-e2e -p 127.0.0.1:8000:8000 --env-file "$ENV_FILE" \
  "${ADD_HOSTS[@]+"${ADD_HOSTS[@]}"}" "$IMAGE" >/dev/null
log "codekb-e2e started ($IMAGE)"
HEALTHY=no
for _ in $(seq 150); do
  if curl -fs "$API/health" >/dev/null 2>&1; then HEALTHY=yes; break; fi
  [ "$(docker inspect -f '{{.State.Running}}' codekb-e2e)" = true ] || break
  sleep 2
done
log "codekb health: $HEALTHY"
"$PY" scripts/e2e_probe.py stats > "$OUT/stats_B.json"

SPACE_ID=""; STATUS="NOT_STARTED"
if [ "$HEALTHY" = yes ]; then
  BODY="$("$PY" -c 'import json;r=json.load(open("tests/e2e/expected.json"))["repo"];print(json.dumps({**r,"summarize":True,"space_name":"bridge-e2e"}))')"
  curl -s -X POST "$API/spaces" -H 'Content-Type: application/json' -d "$BODY" > "$OUT/create.json" || true
  SPACE_ID="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("space_id",""))' "$OUT/create.json" 2>/dev/null || true)"
  log "create space: $(head -c 300 "$OUT/create.json")"
  START=$(date +%s)
  while [ -n "$SPACE_ID" ]; do
    curl -s "$API/spaces/$SPACE_ID/status" > "$OUT/status.json" || true
    STATUS="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("status","?"))' "$OUT/status.json" 2>/dev/null || echo '?')"
    case "$STATUS" in READY|FAILED|REFRESH_FAILED|NOT_FOUND) break ;; esac
    [ $(( $(date +%s) - START )) -lt "$READY_TIMEOUT_S" ] || { STATUS="TIMEOUT($STATUS)"; break; }
    sleep 30
  done
fi
log "space=$SPACE_ID status=$STATUS"

if [ "$STATUS" = READY ]; then
  "$PY" - "$API" "$SPACE_ID" "$OUT/search.json" <<'PY'
import json, sys, urllib.parse, urllib.request
api, space, out = sys.argv[1:4]
spec = json.load(open("tests/e2e/expected.json"))
results = {}
for q in [x["q"] for x in spec["queries"]] + [spec["unrelated"]["q"]]:
    url = f"{api}/spaces/{space}/search?" + urllib.parse.urlencode({"q": q, "limit": 5})
    results[q] = json.load(urllib.request.urlopen(url, timeout=120))
json.dump(results, open(out, "w"), indent=2)
PY
fi
"$PY" scripts/e2e_probe.py stats > "$OUT/stats_C.json"
OBJECTS_C="$("$PY" scripts/e2e_probe.py objects "$BUCKET")"
docker logs codekb-e2e > "$OUT/codekb.log" 2>&1 || true
"$PY" scripts/e2e_report.py "$OUT" "$MODE" "$OBJECTS_A" "$OBJECTS_C" "${BLOCKED[@]+"${BLOCKED[@]}"}" | tee -a "$OUT/run.log"
echo "--- codekb log (last 50 lines) ---"; tail -50 "$OUT/codekb.log"
