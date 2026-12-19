#!/usr/bin/env bash
# Back up the three data volumes (CodeKB's files, vectors, usage ledger) with the stack stopped,
# then start again what was running. Restore with scripts/restore.sh.
#
#   scripts/backup.sh [directory]     # default: ~/codekb-backup; a dated directory is made in it
#
# The archives hold your source code, unencrypted. Secrets and settings files are not included.
set -euo pipefail
PARENT="${1:-$HOME/codekb-backup}"
umask 077
mkdir -p "$PARENT"
PARENT="$(cd "$PARENT" && pwd)"
cd "$(dirname "$0")/.."
. scripts/backup_common.sh

OUT="$PARENT/$(date +%Y%m%d-%H%M%S)"
[ ! -e "$OUT" ] || die "$OUT already exists"
for v in $VOLUMES; do
  name="$(volume_name "$v")"
  docker volume inspect "$name" >/dev/null 2>&1 || die "volume $name does not exist; nothing to back up"
done
check_idle

RUNNING="$(running_services)"
finish() {
  rc=$?
  trap - EXIT
  start_again "$RUNNING" || rc=1
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP
all stop >/dev/null 2>&1 || die "could not stop the stack"
for v in $VOLUMES; do check_unused "$(volume_name "$v")"; done

mkdir "$OUT.partial"
for v in $VOLUMES; do
  docker run --rm -v "$(volume_name "$v"):/v:ro" "$TAR_IMAGE" tar -C /v --numeric-owner -czf - . \
    > "$OUT.partial/$v.tgz"
  check_archive "$v" "$OUT.partial/$v.tgz"
  echo "ok: $v ($(wc -c < "$OUT.partial/$v.tgz" | tr -d ' ') bytes)"
done
mv "$OUT.partial" "$OUT"
echo "backup: $OUT"
