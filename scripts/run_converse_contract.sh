#!/usr/bin/env bash
# Contract test for chat and overviews: the Strands agent library inside CodeKB's image, with
# CodeKB's own model settings, against bridges on this host that use a fake model. No tokens
# are spent. Needs the codekb image (scripts/fetch_codekb.sh) and Docker Desktop, whose
# host.docker.internal reaches services bound to 127.0.0.1.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_tag"])' "$ROOT/compat/codekb.json")"
IMAGE="${CODEKB_IMAGE:-codekb:$TAG}"
docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "Image $IMAGE not found (run scripts/fetch_codekb.sh)" >&2; exit 1; }

WORK="$(mktemp -d)"
PIDS=()
cleanup() {
  for pid in ${PIDS[@]+"${PIDS[@]}"}; do kill "$pid" 2>/dev/null || true; done
  rm -rf "$WORK"
}
trap cleanup EXIT

umask 077
SECRET="contract-$(openssl rand -hex 8)"
printf '%s\n' "$SECRET" > "$WORK/bridge.secret"
printf 'unused\n' > "$WORK/anthropic.key"
PORTS=($(python3 -c '
import socket
s = [socket.socket() for _ in range(3)]
[x.bind(("127.0.0.1", 0)) for x in s]
print(*(x.getsockname()[1] for x in s))'))

start_bridge() { # name port mode daily-limit
  BRIDGE_ACCESS_KEY_ID=CONTRACTKEY \
  BRIDGE_SECRET_ACCESS_KEY_FILE="$WORK/bridge.secret" \
  BRIDGE_ALLOWED_HOSTS="host.docker.internal:$2" \
  BRIDGE_DATABASE_URL=postgresql://unused/unused \
  BRIDGE_VECTOR_BUCKET=unused-vectors BRIDGE_VECTOR_INDEX=unused-index \
  BRIDGE_EMBED_PRIMARY_URL=http://unused:11434 \
  BRIDGE_ANTHROPIC_KEY_FILE="$WORK/anthropic.key" \
  BRIDGE_MODEL_MAP='{"us.anthropic.claude-opus-4-6-v1":"claude-opus-4-6"}' \
  BRIDGE_USAGE_DB="$WORK/$1.sqlite3" BRIDGE_DAILY_TOKEN_LIMIT="$4" FAKE_LLM_MODE="$3" \
    env -u ANTHROPIC_API_KEY "$ROOT/.venv/bin/uvicorn" --factory tests.fake_bridge:app \
    --app-dir "$ROOT" --host 127.0.0.1 --port "$2" > "$WORK/$1.log" 2>&1 &
  PIDS+=($!)
}
start_bridge normal "${PORTS[0]}" converse 100000000
start_bridge low "${PORTS[1]}" converse 1000
start_bridge broken "${PORTS[2]}" converse_broken 100000000
for port in "${PORTS[@]}"; do
  for _ in $(seq 100); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$port/model/x/converse")" = 403 ] && continue 2
    sleep 0.1
  done
  echo "A bridge did not start:" >&2
  tail -5 "$WORK"/*.log >&2
  exit 1
done

STATUS=0
docker run --rm -v "$ROOT/tests/strands_contract:/contract:ro" --entrypoint python3 \
  -e BRIDGE_URL="http://host.docker.internal:${PORTS[0]}" \
  -e LOW_BUDGET_URL="http://host.docker.internal:${PORTS[1]}" \
  -e BROKEN_URL="http://host.docker.internal:${PORTS[2]}" \
  -e AWS_ACCESS_KEY_ID=CONTRACTKEY -e AWS_SECRET_ACCESS_KEY="$SECRET" -e AWS_REGION=us-east-1 \
  -e CODEKB_BEDROCK_MODEL_ID=us.anthropic.claude-opus-4-6-v1 -e CODEKB_BEDROCK_REGION=us-east-1 \
  -e CODEKB_CHAT_THINKING=adaptive -e CODEKB_BEDROCK_GUARDRAIL_ENABLED=false \
  -e OTEL_LOGS_EXPORTER=none -e PYTHONDONTWRITEBYTECODE=1 \
  "$IMAGE" /contract/run_contract.py || STATUS=$?
if [ "$STATUS" != 0 ]; then
  echo "=== bridge log ===" >&2
  grep -v '" 200' "$WORK/normal.log" | tail -20 >&2
fi
exit "$STATUS"
