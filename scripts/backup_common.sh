# Sourced by backup.sh and restore.sh (from the repository root). Needs python3.
[ -n "${BASH_VERSION:-}" ] || { echo "run this with bash" >&2; exit 2; }
VOLUMES="storage_data pgvector_data bridge_state"
TAR_IMAGE="$(sed -n 's/^ *image: \(pgvector\/pgvector:.*\)$/\1/p' compose.yaml | head -1)"

die() { echo "error: $*" >&2; exit 1; }
all() { docker compose --profile '*' "$@"; }

# The real volume name, whatever the compose project is called.
volume_name() {
  docker compose config --format json \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["volumes"][sys.argv[1]]["name"])' "$1"
}

# A file that must be in each archive, so an empty or wrong volume is never taken for a backup.
marker() {
  case "$1" in
    storage_data) echo './filerldb2/' ;;
    pgvector_data) echo './PG_VERSION' ;;
    bridge_state) echo './usage.sqlite3' ;;
  esac
}

check_archive() { # volume, file
  local names
  [ -s "$2" ] || die "missing or empty: $2"
  names="$(tar -tzf "$2" 2>/dev/null)" || die "damaged archive: $2"
  grep -qxF -- "$(marker "$1")" <<<"$names" || die "$2 is not a backup of $1 ($(marker "$1") is not in it)"
}

# Refuses while the bridge has a Claude request in progress. </dev/null: exec would swallow the
# answer typed (or piped) for restore.sh's question.
check_idle() {
  [ -n "$(docker compose ps -q --status running bridge)" ] || return 0
  local n
  n="$(docker compose exec -T -u bridge bridge python -c "import sqlite3; print(sqlite3.connect('/state/usage.sqlite3').execute(\"SELECT count(*) FROM usage WHERE state='reserved'\").fetchone()[0])" </dev/null)" \
    || die "cannot read the usage ledger; is the bridge healthy? (or stop it: docker compose stop bridge)"
  [ "$n" = 0 ] || die "$n model request(s) in progress; wait for the analysis, chat or overview to finish (if nothing is running, see 'Releasing stuck reservations' in docs/operations.md)"
}

# Everything below works on the existing containers (stop/start), never on new ones, so a stack
# started with extra compose files (compose.bedrock.yaml) keeps its settings.
running_services() { all ps --services --status running </dev/null | tr '\n' ' '; }

start_again() { # services; returns 1 if they do not come up
  [ -n "${1// /}" ] || return 0
  # shellcheck disable=SC2086
  all start $1 </dev/null || { echo "could not start again: $1" >&2; return 1; }
  case " $1 " in *" bridge "*) ;; *) return 0 ;; esac
  local id
  id="$(docker compose ps -q bridge </dev/null)"
  for _ in $(seq 90); do
    [ "$(docker inspect -f '{{.State.Health.Status}}' "$id")" != healthy ] || return 0
    sleep 1
  done
  echo "started, but the bridge is not healthy; see: docker compose logs bridge" >&2
  return 1
}

# Running containers that hold a volume after the stack was stopped.
check_unused() {
  local users
  users="$(docker ps --filter "volume=$1" --format '{{.Names}}' | tr '\n' ' ')"
  [ -z "$users" ] || die "still using $1: ${users}(stop it first)"
}
