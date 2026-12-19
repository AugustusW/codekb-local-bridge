#!/usr/bin/env bash
# Contract test: CodeKB v1.2.1's own S3VectorsClient (in CodeKB's uv environment, with its
# pinned boto3) against a real bridge on the host, backed by a throwaway pgvector container.
# The bridge runs with fake model and embedding backends (tests/fake_bridge.py): no tokens are spent.
# Pass FAKE_LLM_MODE=no_content for the summarizer negative control.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_tag"])' "$ROOT/compat/codekb.json")"
CODEKB_DIR="${CODEKB_DIR:-$HOME/.cache/codekb-local-bridge/codekb-$TAG}"
[ -d "$CODEKB_DIR/backend" ] || { echo "CodeKB clone not found: $CODEKB_DIR (run scripts/fetch_codekb.sh)" >&2; exit 1; }

PG_NAME="bridge-contract-pg-$$"
WORK="$(mktemp -d)"
cleanup() {
  kill "${BRIDGE_PID:-}" 2>/dev/null || true
  docker rm -f "$PG_NAME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

docker run -d --rm --name "$PG_NAME" -e POSTGRES_USER=bridge -e POSTGRES_PASSWORD=contract \
  -e POSTGRES_DB=bridge -p 127.0.0.1::5432 pgvector/pgvector:0.8.2-pg17 >/dev/null
PG_PORT="$(docker port "$PG_NAME" 5432/tcp | head -1 | sed 's/.*://')"
for _ in $(seq 60); do
  docker exec "$PG_NAME" pg_isready -U bridge -d bridge >/dev/null 2>&1 && break
  sleep 1
done
sleep 1

PORT="$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')"
SECRET="contract-$(openssl rand -hex 8)"
umask 077
printf '%s\n' "$SECRET" > "$WORK/bridge.secret"
printf 'unused\n' > "$WORK/anthropic.key"
openssl rand -hex 32 > "$WORK/kms.key"
KMS_ARN=arn:aws:kms:us-east-1:000000000000:key/contract
cat > "$WORK/pytest.ini" <<'INI'
[pytest]
markers =
    codekb: runs in CodeKB's environment
addopts = -p no:cacheprovider
INI

BRIDGE_ACCESS_KEY_ID=CONTRACTKEY \
BRIDGE_SECRET_ACCESS_KEY_FILE="$WORK/bridge.secret" \
BRIDGE_ALLOWED_HOSTS="127.0.0.1:$PORT" \
BRIDGE_DATABASE_URL="postgresql://bridge:contract@127.0.0.1:$PG_PORT/bridge" \
BRIDGE_VECTOR_BUCKET=codekb-contract-vectors BRIDGE_VECTOR_INDEX=codekb-index \
BRIDGE_EMBED_PRIMARY_URL=http://unused:11434 \
BRIDGE_ANTHROPIC_KEY_FILE="$WORK/anthropic.key" \
BRIDGE_KMS_KEY_FILE="$WORK/kms.key" BRIDGE_KMS_KEY_ARN="$KMS_ARN" \
BRIDGE_MODEL_MAP='{"us.anthropic.claude-opus-4-6-v1":"claude-opus-4-6"}' \
BRIDGE_USAGE_DB="$WORK/usage.sqlite3" FAKE_LLM_MODE="${FAKE_LLM_MODE:-normal}" \
  env -u ANTHROPIC_API_KEY "$ROOT/.venv/bin/uvicorn" --factory tests.fake_bridge:app \
  --app-dir "$ROOT" --host 127.0.0.1 --port "$PORT" > "$WORK/bridge.log" 2>&1 &
BRIDGE_PID=$!
for _ in $(seq 50); do
  # An unsigned request answers 403 once the bridge is up (and is not an unknown operation).
  [ "$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/GetIndex")" = 403 ] && break
  sleep 0.2
done

# Only what CodeKB needs; nothing from the caller's AWS_* environment or ~/.aws.
set +e
(
  cd "$CODEKB_DIR/backend"
  env -i PATH="$PATH" HOME="$WORK" \
    OTEL_LOGS_EXPORTER=none \
    AWS_ACCESS_KEY_ID=CONTRACTKEY AWS_SECRET_ACCESS_KEY="$SECRET" AWS_REGION=us-east-1 \
    AWS_ENDPOINT_URL_S3VECTORS="http://127.0.0.1:$PORT" \
    AWS_ENDPOINT_URL_BEDROCK_RUNTIME="http://127.0.0.1:$PORT" \
    AWS_ENDPOINT_URL_KMS="http://127.0.0.1:$PORT" CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN="$KMS_ARN" \
    CODEKB_S3_VECTORS_BUCKET=codekb-contract-vectors CODEKB_S3_VECTORS_INDEX=codekb-index \
    CODEKB_S3_VECTORS_REGION=us-east-1 FAKE_LLM_MODE="${FAKE_LLM_MODE:-normal}" \
    CODEKB_BEDROCK_REGION=us-east-1 CODEKB_BEDROCK_GUARDRAIL_ENABLED=false CODEKB_LLM_STARTUP_CHECK=false \
    UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}" \
    uv run --frozen python -m pytest -q -c "$WORK/pytest.ini" --rootdir "$WORK" --noconftest \
      "$ROOT/tests/codekb_contract" "$@"
)
STATUS=$?
set -e
echo "=== bridge: s3vectors requests and unknown operations ==="
grep -oE '"POST /[A-Za-z]* HTTP/1.1" [0-9]+|"POST /model/[^ ]+/invoke HTTP/1.1" [0-9]+' "$WORK/bridge.log" | sort | uniq -c
grep -i "unsupported operation" "$WORK/bridge.log" || echo "(no unsupported operations)"
exit $STATUS
