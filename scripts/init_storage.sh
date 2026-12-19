#!/usr/bin/env bash
# Create the secret files the compose stack mounts (only those missing), start the bundled
# SeaweedFS and create CodeKB's file bucket. Safe to run again: existing secrets are kept and
# an existing bucket is left alone.
#
#   bash scripts/init_storage.sh [bucket-name]     # default: codekb-files
#
# Secrets go to BRIDGE_SECRETS_DIR (default ~/.config/codekb-bridge), mode 0600, never into
# this repository. The model credential is not created here: put the Anthropic API key at
# BRIDGE_ANTHROPIC_KEY_PATH (default $BRIDGE_SECRETS_DIR/anthropic_api_key) yourself, or, for
# the bedrock backend (BRIDGE_LLM_BACKEND=bedrock in the environment or .env.bridge), the AWS
# credential at BRIDGE_BEDROCK_SECRET_PATH (default $BRIDGE_SECRETS_DIR/bedrock_credential).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
BUCKET="${1:-codekb-files}"
# shellcheck source=compose_network.sh
. "$ROOT/scripts/compose_network.sh"
SECRETS_DIR="$(bridge_secrets_dir)"
[ -f .env.bridge ] || { echo "Missing .env.bridge (copy examples/bridge.env.example)" >&2; exit 1; }
ACCESS_KEY_ID="$(sed -n 's/^BRIDGE_ACCESS_KEY_ID=//p' .env.bridge | tail -1)"
[ -n "$ACCESS_KEY_ID" ] || { echo "BRIDGE_ACCESS_KEY_ID is not set in .env.bridge" >&2; exit 1; }

umask 077
mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

new_secret() { openssl rand -base64 30 | tr -d '/+=\n' | cut -c1-40; }

if [ ! -s "$SECRETS_DIR/bridge_secret_access_key" ]; then
  new_secret > "$SECRETS_DIR/bridge_secret_access_key"
  echo "created $SECRETS_DIR/bridge_secret_access_key"
fi
if [ ! -s "$SECRETS_DIR/pg_password" ]; then
  new_secret > "$SECRETS_DIR/pg_password"
  echo "created $SECRETS_DIR/pg_password"
fi
# Master key for the emulated KMS, used only with compose.kms.yaml. Never replaced: Git tokens
# saved with it could not be read any more.
if [ ! -s "$SECRETS_DIR/bridge_kms_key" ]; then
  openssl rand -hex 32 > "$SECRETS_DIR/bridge_kms_key"
  echo "created $SECRETS_DIR/bridge_kms_key"
fi
PG_PASSWORD="$(tr -d '\n' < "$SECRETS_DIR/pg_password")"
printf 'pgvector:5432:bridge:bridge:%s\n' "$PG_PASSWORD" > "$SECRETS_DIR/pgpass"

# SeaweedFS identity: the same key pair CodeKB signs with (it has only one set).
SECRET="$(tr -d '\n' < "$SECRETS_DIR/bridge_secret_access_key")"
python3 - "$ACCESS_KEY_ID" "$SECRET" > "$SECRETS_DIR/seaweedfs_s3.json" <<'PY'
import json, sys
print(json.dumps({"identities": [{
    "name": "codekb",
    "credentials": [{"accessKey": sys.argv[1], "secretKey": sys.argv[2]}],
    "actions": ["Admin", "Read", "Write", "List", "Tagging"],
}]}, indent=2))
PY
chmod 600 "$SECRETS_DIR"/*
# After the chmod: two of its files must stay readable for CodeKB. Used only with compose.gitea.yaml.
bash "$ROOT/scripts/gitea_cert.sh" "$SECRETS_DIR" \
  || echo "note: no certificate for compose.gitea.yaml; everything else works without it" >&2

# compose.bedrock.yaml selects the backend, not .env.bridge, so a set BRIDGE_BEDROCK_SECRET_PATH
# or an existing default credential file also means bedrock.
BACKEND="${BRIDGE_LLM_BACKEND:-$(sed -n 's/^BRIDGE_LLM_BACKEND=//p' .env.bridge | tail -1)}"
if [ "$BACKEND" = "bedrock" ] || [ -n "${BRIDGE_BEDROCK_SECRET_PATH:-}" ] || [ -s "$SECRETS_DIR/bedrock_credential" ]; then
  KEY_PATH="${BRIDGE_BEDROCK_SECRET_PATH:-$SECRETS_DIR/bedrock_credential}"
  [ -s "${KEY_PATH/#\~/$HOME}" ] || echo "note: no Bedrock credential at $KEY_PATH yet (mode 600); the bridge will refuse to start without it"
else
  KEY_PATH="${BRIDGE_ANTHROPIC_KEY_PATH:-$SECRETS_DIR/anthropic_api_key}"
  [ -s "${KEY_PATH/#\~/$HOME}" ] || echo "note: no Anthropic API key at $KEY_PATH yet; the bridge will refuse to start without it"
fi

docker compose up -d storage >/dev/null
for _ in $(seq 60); do
  docker compose exec -T storage sh -c 'echo "s3.bucket.list" | weed shell -master=localhost:9333' >/dev/null 2>&1 && break
  sleep 1
done
if docker compose exec -T storage sh -c 'echo "s3.bucket.list" | weed shell -master=localhost:9333' 2>/dev/null \
    | grep -qE "(^|[[:space:]])$BUCKET([[:space:]]|$)"; then
  echo "bucket $BUCKET already exists"
else
  docker compose exec -T storage sh -c "echo 's3.bucket.create -name $BUCKET' | weed shell -master=localhost:9333" >/dev/null
  echo "created bucket $BUCKET"
fi
echo "done. CodeKB's AWS_SECRET_ACCESS_KEY is the content of $SECRETS_DIR/bridge_secret_access_key"
