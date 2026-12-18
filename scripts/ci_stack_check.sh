#!/usr/bin/env bash
# Bring the whole stack up in a throwaway compose project and check it works on this host:
# healthz, scripts/preflight.sh, the bridge's dropped privileges, secrets on tmpfs, and that
# the storage really loaded its credentials (a wrong key gets 403). No Claude call is made.
#
# Used by CI (.github/workflows/ci.yml) and for local checks inside a disposable Docker
# (docker-in-docker). It never touches a running stack: it refuses to run unless CI=true or
# CI_STACK_ALLOW=1, refuses when any codekb-bridge_* volume exists, works on a copy of the
# repository in a temporary directory with its own secrets, project name and ports, and
# removes only its own project at the end.
#
#   CI_STACK_ALLOW=1 scripts/ci_stack_check.sh
#   SKIP_FETCH=1   use an existing codekb:<tag> image instead of running fetch_codekb.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
fail() { echo "FAIL  $*" >&2; exit 1; }
pass() { echo "PASS  $*"; }

if [ "${CI:-}" != "true" ] && [ "${CI_STACK_ALLOW:-}" != "1" ]; then
  echo "refusing to run: set CI=true or CI_STACK_ALLOW=1 (this script starts and removes containers)" >&2
  exit 2
fi
PROJECT="${CI_STACK_PROJECT:-codekb-ci-$$-$RANDOM}"
if [ "$(printf '%s' "$PROJECT" | tr '[:upper:]' '[:lower:]')" = "codekb-bridge" ]; then
  echo "refusing to run: project name codekb-bridge is the regular stack" >&2
  exit 2
fi
# Captured first: `grep -q` under pipefail can turn docker's SIGPIPE into "no volumes".
REGULAR_VOLUMES="$(docker volume ls -q --filter name=codekb-bridge_)"
if printf '%s\n' "$REGULAR_VOLUMES" | grep '^codekb-bridge_' >/dev/null; then
  echo "refusing to run: codekb-bridge_* volumes exist on this Docker (a regular stack); use a disposable Docker" >&2
  exit 2
fi

free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
WORK="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/codekb-ci.XXXXXX")"
export COMPOSE_PROJECT_NAME="$PROJECT"
export BRIDGE_SECRETS_DIR="$WORK/secrets"
export BRIDGE_ANTHROPIC_KEY_PATH="$WORK/secrets/anthropic_api_key"
BRIDGE_PORT="$(free_port)"
STORAGE_PORT="$(free_port)"
export BRIDGE_PORT STORAGE_PORT

cleanup() {
  status=$?
  if [ -d "$WORK/repo" ]; then
    if [ "$status" -ne 0 ]; then
      (cd "$WORK/repo" && docker compose --profile ollama ps -a && docker compose --profile ollama logs --no-color --tail 80) || true
    fi
    (cd "$WORK/repo" && docker compose --profile ollama down -v --remove-orphans >/dev/null 2>&1) || true
  fi
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT

# A copy of the repository: the env files written below never land in the real checkout.
mkdir -p "$WORK/repo"
tar -C "$ROOT" --exclude=./.git --exclude=./.venv --exclude=./.env.bridge --exclude=./codekb.env \
  --exclude=./.env -cf - . | tar -C "$WORK/repo" -xf -
cd "$WORK/repo"

set_env() {  # set_env FILE KEY VALUE: replace the KEY= line, or append it
  python3 - "$1" "$2" "$3" <<'PY'
import sys
path, key, value = sys.argv[1:]
lines = open(path).read().splitlines()
out, done = [], False
for line in lines:
    if line.startswith(key + "="):
        if not done:
            out.append(f"{key}={value}")
            done = True
        continue
    out.append(line)
if not done:
    out.append(f"{key}={value}")
open(path, "w").write("\n".join(out) + "\n")
PY
}

if [ "${SKIP_FETCH:-0}" != "1" ]; then
  bash scripts/fetch_codekb.sh
fi

cp examples/bridge.env.example .env.bridge
set_env .env.bridge BRIDGE_EMBED_PRIMARY_URL http://ollama:11434
set_env .env.bridge BRIDGE_EMBED_PRIMARY_TIMEOUT 120
cp examples/codekb.env.example codekb.env

# The model credential is never used (no Claude call is made), but the bridge needs the file.
umask 077
mkdir -p "$BRIDGE_SECRETS_DIR"
printf '%s\n' "sk-ant-api03-""ci-placeholder-never-sent" > "$BRIDGE_ANTHROPIC_KEY_PATH"
bash scripts/init_storage.sh
set_env codekb.env AWS_SECRET_ACCESS_KEY "$(tr -d '\n' < "$BRIDGE_SECRETS_DIR/bridge_secret_access_key")"

BUCKET="$(sed -n 's/^CODEKB_S3_BUCKET=//p' codekb.env | tail -1)"
grep -q "$BUCKET.storage" compose.yaml || fail "compose.yaml has no network alias $BUCKET.storage for CODEKB_S3_BUCKET=$BUCKET"

# The embedding model must be there before the bridge starts: its start-up check needs it.
docker compose --profile ollama up -d ollama
for _ in $(seq 60); do
  docker compose --profile ollama exec -T ollama ollama list >/dev/null 2>&1 && break
  sleep 2
done
docker compose --profile ollama exec -T ollama ollama pull bge-m3 >/dev/null
CODEKB_IMAGE="codekb:$(python3 -c 'import json; print(json.load(open("compat/codekb.json"))["codekb_tag"])')"
# First embedding loads the model (slow on a CPU runner); do it before the bridge's 15 s check.
docker run --rm --entrypoint python3 --network "${PROJECT}_front" "$CODEKB_IMAGE" -c '
import json, urllib.request
r = urllib.request.urlopen(urllib.request.Request("http://ollama:11434/api/embed",
    data=json.dumps({"model": "bge-m3", "input": "warm up"}).encode(),
    headers={"Content-Type": "application/json"}), timeout=600)
assert len(json.load(r)["embeddings"][0]) == 1024' || fail "ollama did not return a 1024-dimension embedding"
pass "ollama ready with bge-m3"

docker compose up -d
code=000
for _ in $(seq 90); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$BRIDGE_PORT/healthz" || true)"
  [ "$code" = "200" ] && break
  sleep 2
done
[ "$code" = "200" ] || fail "healthz returned $code"
pass "healthz 200"

out="$(bash scripts/preflight.sh codekb.env 2>&1)" || true
echo "$out"
echo "$out" | grep -q '^All checks passed\.' || fail "preflight did not pass"
pass "preflight"

status="$(docker compose exec -T bridge cat /proc/1/status)"
echo "$status" | grep -Eq '^Uid:[[:space:]]+10001[[:space:]]+10001[[:space:]]+10001[[:space:]]+10001$' \
  || fail "bridge process is not uid 10001 in all four fields: $(echo "$status" | grep '^Uid:')"
echo "$status" | grep -Eq '^CapPrm:[[:space:]]+0+$' || fail "bridge has permitted capabilities"
echo "$status" | grep -Eq '^CapEff:[[:space:]]+0+$' || fail "bridge has effective capabilities"
echo "$status" | grep -Eq '^NoNewPrivs:[[:space:]]+1$' || fail "bridge runs without no-new-privileges"
pass "bridge runs as uid 10001 with no capabilities"

docker compose exec -T bridge sh -c 'grep -q " /run/bridge-secrets tmpfs " /proc/mounts' || fail "/run/bridge-secrets is not a tmpfs"
[ "$(docker compose exec -T bridge stat -c '%a %U' /run/bridge-secrets/pgpass)" = "400 bridge" ] \
  || fail "pgpass copy is not 0400 bridge"
docker compose exec -T storage sh -c 'grep -q " /run/storage-secrets tmpfs " /proc/mounts' || fail "/run/storage-secrets is not a tmpfs"
pass "secrets copied to tmpfs"

# The storage must refuse a wrong key: without its credentials file it would accept anything.
probe="$(docker run --rm --entrypoint python3 --network "${PROJECT}_front" \
  -e AWS_SECRET_ACCESS_KEY=wrong-secret-for-this-check -e AWS_ACCESS_KEY_ID="$(sed -n 's/^AWS_ACCESS_KEY_ID=//p' codekb.env)" \
  "$CODEKB_IMAGE" -c '
import boto3, botocore
c = boto3.client("s3", endpoint_url="http://storage:8333", region_name="us-east-1")
try:
    c.list_objects_v2(Bucket="'"$BUCKET"'", MaxKeys=1)
    print("accepted")
except botocore.exceptions.ClientError as e:
    print(e.response["ResponseMetadata"]["HTTPStatusCode"])
')"
[ "$probe" = "403" ] || fail "storage answered a wrong key with $probe, expected 403"
pass "storage refuses a wrong key"

# The ledger commands in docs/operations.md: exec defaults to root, which cannot write here.
docker compose exec -T -u bridge bridge python -c "import sqlite3; c=sqlite3.connect('/state/usage.sqlite3'); print(c.execute(\"UPDATE usage SET state='released' WHERE state='reserved'\").rowcount); c.commit()" >/dev/null \
  || fail "ledger release command (docs/operations.md) failed"
docker compose exec -T -u bridge bridge python -c "import sqlite3; s=sqlite3.connect('/state/usage.sqlite3'); d=sqlite3.connect('/state/usage-backup.sqlite3'); s.backup(d); d.close()" \
  && docker compose exec -T -u bridge bridge rm /state/usage-backup.sqlite3 \
  || fail "ledger backup command (docs/operations.md) failed"
pass "ledger commands work as the bridge user"

echo "All stack checks passed."
