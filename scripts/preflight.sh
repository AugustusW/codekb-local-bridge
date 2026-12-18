#!/usr/bin/env bash
# Check, before creating a space, that CodeKB's own AWS calls reach the bridge and the storage.
# Runs scripts/preflight.py inside the CodeKB image with the same env file, network and
# --add-host that CodeKB is started with (so both env wirings work: service names on the compose
# network, or host.docker.internal on Docker Desktop). No Claude call is made (embeddings go to your Ollama).
#
#   scripts/preflight.sh [ENV_FILE]      (default: ./codekb.env; image: $CODEKB_IMAGE or codekb:<compat tag>)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${1:-$ROOT/codekb.env}"
[ -f "$ENV_FILE" ] || { echo "env file not found: $ENV_FILE" >&2; exit 2; }
ENV_FILE="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"  # before the cd below
TAG="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["codekb_tag"])' "$ROOT/compat/codekb.json")"
IMAGE="${CODEKB_IMAGE:-codekb:$TAG}"
BUCKET="$(sed -n 's/^CODEKB_S3_BUCKET=//p' "$ENV_FILE" | tail -1)"
[ -n "$BUCKET" ] || { echo "CODEKB_S3_BUCKET is not set in $ENV_FILE" >&2; exit 2; }
cd "$ROOT"
# shellcheck source=compose_network.sh
. "$ROOT/scripts/compose_network.sh"
NETWORK="$(compose_front_network)" || exit 2
compose_check_bridge_host "$ENV_FILE" || exit 2
exec docker run --rm --entrypoint python3 --env-file "$ENV_FILE" --network "$NETWORK" \
  --add-host "$BUCKET.host.docker.internal:host-gateway" \
  -v "$ROOT/scripts/preflight.py:/tmp/preflight.py:ro" \
  "$IMAGE" /tmp/preflight.py
