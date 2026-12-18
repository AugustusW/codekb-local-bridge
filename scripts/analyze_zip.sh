#!/usr/bin/env bash
# Analyze a source zip with an unmodified CodeKB container through the bridge, using CodeKB's
# own zip-upload API (no Git URL, no Git credentials). Spends real model tokens: run only within
# an approved budget.
#
#   scripts/analyze_zip.sh <source.zip> <space name> [--no-start]
#
# Starts the stack, runs preflight, starts CodeKB as the container `codekb-bridge` on
# 127.0.0.1:8000, then scripts/zip_upload.py asks for an upload URL, uploads the zip and starts
# the analysis. --no-start stops after the upload and prints the command that starts it later.
# Refuses to run while a container named codekb-bridge exists (it may hold a running analysis);
# remove it with  docker rm -f codekb-bridge
# Make the zip with e.g.  git archive --format=zip -o src.zip <ref>
# Run files: ~/.local/state/codekb-local-bridge/runs/<timestamp>/ (outside the repository: the
# generated CodeKB env file holds the bridge secret).
set -euo pipefail
usage() { echo "usage: analyze_zip.sh <source.zip> <space name> [--no-start]" >&2; exit 2; }
[ $# -ge 2 ] && [ $# -le 3 ] || usage
[ -f "$1" ] || { echo "no such file: $1" >&2; exit 2; }
[ -n "$2" ] || usage
case "${3:-}" in ""|--no-start) ;; *) usage ;; esac
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ZIP="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
NAME="$2"
NO_START="${3:-}"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
CONTAINER=codekb-bridge

if docker container inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "a container named $CONTAINER already exists (it may be running an analysis)." >&2
  echo "remove it first: docker rm -f $CONTAINER" >&2
  exit 1
fi
if curl -s -o /dev/null --max-time 2 http://127.0.0.1:8000/; then
  echo "something already listens on 127.0.0.1:8000 (another CodeKB container?); stop it first" >&2
  exit 1
fi

TAG="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_tag"])' compat/codekb.json)"
IMAGE="${CODEKB_IMAGE:-codekb:$TAG}"
SECRETS_DIR="${BRIDGE_SECRETS_DIR:-$HOME/.config/codekb-bridge}"
ENV_TEMPLATE="${CODEKB_ENV_TEMPLATE:-examples/codekb.env.example}"
BUCKET="$(sed -n 's/^CODEKB_S3_BUCKET=//p' "$ENV_TEMPLATE")"
API="http://127.0.0.1:8000/api"
umask 077
OUT="${RUN_OUT_DIR:-$HOME/.local/state/codekb-local-bridge/runs}/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$OUT/run.log"; }

docker compose up -d >/dev/null
BRIDGE_OK=no
for _ in $(seq 60); do curl -fs 127.0.0.1:8787/healthz >/dev/null && { BRIDGE_OK=yes; break; }; sleep 2; done
[ "$BRIDGE_OK" = yes ] || { log "bridge not healthy at 127.0.0.1:8787/healthz"; exit 1; }

ENV_FILE="$OUT/codekb.env"
CONC_ARGS=()
[ -z "${CODEKB_SUMMARIZATION_CONCURRENCY:-}" ] || CONC_ARGS=(--concurrency "$CODEKB_SUMMARIZATION_CONCURRENCY")
"$PY" scripts/zip_upload.py make-env "$ENV_TEMPLATE" "$SECRETS_DIR/bridge_secret_access_key" "$ENV_FILE" \
  "${CONC_ARGS[@]+"${CONC_ARGS[@]}"}"
log "zip=$(basename "$ZIP") bytes=$(wc -c < "$ZIP" | tr -d ' ') name=$NAME concurrency=$(sed -n 's/^CODEKB_SUMMARIZATION_CONCURRENCY=//p' "$ENV_FILE")"

if ! bash scripts/preflight.sh "$ENV_FILE" 2>&1 | tee -a "$OUT/run.log"; then
  log "preflight failed: not starting CodeKB"; exit 1
fi
"$PY" scripts/e2e_probe.py stats > "$OUT/stats_before.json"

# shellcheck source=compose_network.sh
. scripts/compose_network.sh
NETWORK="$(compose_front_network)" || exit 1
docker run -d --name "$CONTAINER" -p 127.0.0.1:8000:8000 --env-file "$ENV_FILE" --network "$NETWORK" \
  --add-host "$BUCKET.host.docker.internal:host-gateway" "$IMAGE" >/dev/null
HEALTHY=no
for _ in $(seq 150); do
  if curl -fs "$API/health" >/dev/null 2>&1; then HEALTHY=yes; break; fi
  [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" = true ] || break
  sleep 2
done
log "codekb health: $HEALTHY"
[ "$HEALTHY" = yes ] || { docker logs "$CONTAINER" > "$OUT/codekb.log" 2>&1 || true; exit 1; }

# The presigned URL names the storage's container port; upload to the port published on 127.0.0.1.
CODEKB_UPLOAD_PORT="$(docker compose port storage 8333 | sed 's/.*://')"
export CODEKB_UPLOAD_PORT
UPLOAD_ARGS=(upload "$API" "$ZIP" "$NAME")
[ -z "$NO_START" ] || UPLOAD_ARGS+=(--no-start)
if ! "$PY" scripts/zip_upload.py "${UPLOAD_ARGS[@]}" > "$OUT/space_id" 2> >(tee -a "$OUT/run.log" >&2); then
  FAILED_ID="$(cat "$OUT/space_id" 2>/dev/null || true)"
  log "upload failed (space: ${FAILED_ID:-none})"; exit 1
fi
SPACE_ID="$(cat "$OUT/space_id")"
log "space=$SPACE_ID"
[ -n "$NO_START" ] || log "watch: curl -s $API/spaces/$SPACE_ID/status ; stats: $PY scripts/e2e_probe.py stats"
