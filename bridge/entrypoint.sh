#!/bin/sh
# Started as root: copy the compose secrets (mounted with the host file's owner and mode, which
# on Linux the bridge user usually cannot read) into a tmpfs owned by the bridge user, then drop
# to that user for good. Started as any other user: run the command as is.
set -eu
if [ "$(id -u)" = "0" ]; then
  for f in /run/secrets/*; do
    [ -f "$f" ] || continue
    install -m 0400 -o bridge -g bridge "$f" "/run/bridge-secrets/$(basename "$f")"
  done
  exec setpriv --reuid=bridge --regid=bridge --init-groups -- "$@"
fi
exec "$@"
