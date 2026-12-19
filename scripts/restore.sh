#!/usr/bin/env bash
# Replace the three data volumes with a backup made by scripts/backup.sh. What they hold now is
# deleted, but only after every archive has been checked.
#
#   scripts/restore.sh <backup directory> [--yes]     # --yes: do not ask
set -euo pipefail
[ -n "${1:-}" ] || { echo "usage: scripts/restore.sh <backup directory> [--yes]" >&2; exit 2; }
[ -d "$1" ] || { echo "error: no such directory: $1" >&2; exit 1; }
DIR="$(cd "$1" && pwd)"
YES="${2:-}"
cd "$(dirname "$0")/.."
. scripts/backup_common.sh

for v in $VOLUMES; do
  check_archive "$v" "$DIR/$v.tgz"
  name="$(volume_name "$v")"
  docker volume inspect "$name" >/dev/null 2>&1 \
    || die "volume $name does not exist; start the stack once first (docker compose up -d)"
done
check_idle
echo "This deletes the data now in:"
for v in $VOLUMES; do echo "  $(volume_name "$v")"; done
echo "and replaces it with $DIR"
if [ "$YES" != "--yes" ]; then
  read -r -p "Type yes to go on: " answer || answer=
  [ "$answer" = "yes" ] || die "nothing was changed"
fi

RUNNING="$(running_services)"
DELETING=no
finish() {
  rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ] && [ "$DELETING" = yes ]; then
    echo "error: the restore did not finish and the data is incomplete. The stack is left stopped." >&2
    echo "Run this script again, then: docker compose start" >&2
    exit "$rc"
  fi
  start_again "$RUNNING" || rc=1
  if [ "$rc" -eq 0 ]; then
    if [ -n "${RUNNING// /}" ]; then echo "done; started again: $RUNNING"; else echo "done; nothing was running, so nothing was started"; fi
  else
    [ "$DELETING" = yes ] || echo "nothing was deleted" >&2
  fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP
all stop >/dev/null 2>&1 || die "could not stop the stack"
for v in $VOLUMES; do check_unused "$(volume_name "$v")"; done

DELETING=yes
for v in $VOLUMES; do
  docker run --rm -i -v "$(volume_name "$v"):/v" "$TAR_IMAGE" \
    sh -ec 'find /v -mindepth 1 -delete; tar -C /v --numeric-owner -xzf -' < "$DIR/$v.tgz"
  echo "restored: $v"
done
