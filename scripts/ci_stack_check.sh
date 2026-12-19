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
GITEA_IMAGE="${CI_GITEA_IMAGE:-gitea/gitea:28.5.0}"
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
  if [ -n "$(docker ps -aq --filter "name=^$PROJECT-gitea$")" ]; then
    [ "$status" -eq 0 ] || docker logs --tail 40 "$PROJECT-gitea" || true
    docker rm -f -v "$PROJECT-gitea" >/dev/null || true  # first: it holds the network open
  fi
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
grep -q "$BUCKET.storage.localhost" compose.yaml || fail "compose.yaml has no network alias $BUCKET.storage.localhost for CODEKB_S3_BUCKET=$BUCKET"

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

# What the browser does on CodeKB's upload page: ask for permission (CORS), then PUT to a URL
# CodeKB signed for {bucket}.storage.localhost, at the port published on this machine.
upload_host="$BUCKET.storage.localhost:$STORAGE_PORT"
upload_url="$(docker run --rm --entrypoint python3 --env-file codekb.env "$CODEKB_IMAGE" -c '
import boto3, sys
from botocore.config import Config
c = boto3.client("s3", endpoint_url=sys.argv[1], region_name="us-east-1", config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
print(c.generate_presigned_url("put_object", Params={"Bucket": sys.argv[2], "Key": "uploads/ci/source.zip", "ContentType": "application/zip"}))
' "http://storage.localhost:$STORAGE_PORT" "$BUCKET")"
case "$upload_url" in "http://$upload_host/uploads/"*) ;; *) fail "unexpected upload host in the signed URL" ;; esac
to_storage=(curl -sS -o /dev/null --noproxy '*' --resolve "$upload_host:127.0.0.1" -H 'Origin: http://127.0.0.1:8000')
cors="$("${to_storage[@]}" -D - -X OPTIONS -H 'Access-Control-Request-Method: PUT' -H 'Access-Control-Request-Headers: content-type' "$upload_url")"
grep -Eiq '^access-control-allow-origin: (\*|http://127\.0\.0\.1:8000)' <<<"$cors" || fail "storage does not allow the upload page's origin"
grep -Eiq '^access-control-allow-methods:.*(PUT|\*)' <<<"$cors" || fail "storage does not allow PUT from the upload page"
[ "$("${to_storage[@]}" -w '%{http_code}' -X PUT -H 'Content-Type: application/zip' --data-binary x "$upload_url")" = 200 ] || fail "upload to the signed URL failed"
# The signature comes last in the URL: change its final digit to a different one.
case "$upload_url" in *0) changed_url="${upload_url%?}1" ;; *) changed_url="${upload_url%?}0" ;; esac
[ "$("${to_storage[@]}" -w '%{http_code}' -X PUT -H 'Content-Type: application/zip' --data-binary x "$changed_url")" = 403 ] || fail "storage accepted a changed signature"
pass "upload from the web page's origin to a signed URL"

# The ledger commands in docs/operations.md: exec defaults to root, which cannot write here.
docker compose exec -T -u bridge bridge python -c "import sqlite3; c=sqlite3.connect('/state/usage.sqlite3'); print(c.execute(\"UPDATE usage SET state='released' WHERE state='reserved'\").rowcount); c.commit()" >/dev/null \
  || fail "ledger release command (docs/operations.md) failed"
pass "ledger commands work as the bridge user"

# Backup, change the ledger, restore: the change must be gone and everything must come up again.
rows() { docker compose exec -T -u bridge bridge python -c "import sqlite3; print(sqlite3.connect('/state/usage.sqlite3').execute('SELECT count(*) FROM usage').fetchone()[0])"; }
before="$(rows)"
bak="$(mktemp -d "$WORK/backup.XXXXXX")"
bash scripts/backup.sh "$bak" || fail "backup.sh failed"
docker compose exec -T -u bridge bridge python -c "import sqlite3; c=sqlite3.connect('/state/usage.sqlite3'); c.execute(\"INSERT INTO usage (day,tokens,state) VALUES ('2000-01-01',1,'settled')\"); c.commit()"
[ "$(rows)" = "$((before + 1))" ] || fail "could not change the ledger"
bash scripts/restore.sh "$bak"/* --yes || fail "restore.sh failed"
[ "$(rows)" = "$before" ] || fail "the restore did not bring the ledger back"
bash scripts/preflight.sh codekb.env 2>&1 | grep '^All checks passed\.' || fail "preflight after the restore did not pass"
pass "backup and restore"

# Everything above ran on the default stack. Now with compose.kms.yaml (private GitHub repositories).
export COMPOSE_FILE=compose.yaml:compose.kms.yaml
docker compose up -d --wait bridge || fail "bridge does not start with compose.kms.yaml"
set_env codekb.env AWS_ENDPOINT_URL_KMS http://bridge:8787
set_env codekb.env CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN arn:aws:kms:us-east-1:000000000000:key/codekb-git-credentials
out="$(bash scripts/preflight.sh codekb.env 2>&1)" || true
echo "$out"
grep '^PASS  Git tokens (KMS)' <<<"$out" >/dev/null || fail "preflight with compose.kms.yaml did not pass the KMS check"
grep '^All checks passed\.' <<<"$out" >/dev/null || fail "preflight with compose.kms.yaml did not pass"
pass "emulated KMS"

# The proxy for a Gitea server: first its rules against a fake one, then a real, empty Gitea as
# CodeKB would reach it. On Linux this also shows that each container can read its own files.
python3 tests/gitea_proxy_check.py || fail "gitea_proxy_check.py"
export COMPOSE_FILE=compose.yaml:compose.kms.yaml:compose.gitea.yaml GITEA_URL=http://throwaway-gitea:3000
docker run -d --name "$PROJECT-gitea" --network "${PROJECT}_front" --network-alias throwaway-gitea \
  -e GITEA__security__INSTALL_LOCK=true -e GITEA__database__DB_TYPE=sqlite3 "$GITEA_IMAGE" >/dev/null
docker compose up -d --wait gitea-proxy || fail "gitea-proxy does not start"
set_env codekb.env CODEKB_BITBUCKET_CUSTOM_HOST http://gitea.internal
set_env codekb.env CODEKB_GIT_CREDENTIALS_PROVIDERS github,bitbucket
set_env codekb.env CODEKB_ALLOWED_GIT_HOSTS github.com,gitea.internal
set_env codekb.env CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES true
for _ in $(seq 30); do
  out="$(bash scripts/preflight.sh codekb.env 2>&1)" && break
  sleep 2  # Gitea is still creating its database
done
echo "$out"
grep '^PASS  Gitea' <<<"$out" >/dev/null || fail "preflight with compose.gitea.yaml did not pass the Gitea check"
grep '^All checks passed\.' <<<"$out" >/dev/null || fail "preflight with compose.gitea.yaml did not pass"
pass "Gitea through the proxy"

echo "All stack checks passed."
