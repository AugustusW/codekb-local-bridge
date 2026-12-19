#!/usr/bin/env bash
# Create what compose.gitea.yaml mounts: a self-signed certificate for gitea.internal, its key, and
# a git config that trusts it for that one host. Run by init_storage.sh; safe to run again.
#
#   bash scripts/gitea_cert.sh DIRECTORY
#
# The pair is kept while it is usable and replaced as a whole when a file is missing, the two do not
# match, the name is wrong or less than 30 days are left.
set -euo pipefail
umask 077
DIR="${1:?usage: gitea_cert.sh DIRECTORY}"
KEY="$DIR/gitea_proxy.key" CRT="$DIR/gitea_proxy.crt" CONF="$DIR/gitea_proxy.gitconfig"

usable() {
  [ -s "$KEY" ] && [ -s "$CRT" ] || return 1
  openssl x509 -in "$CRT" -noout -checkend $((30 * 86400)) >/dev/null 2>&1 || return 1
  case "$(openssl x509 -in "$CRT" -noout -text)" in *DNS:gitea.internal*) ;; *) return 1 ;; esac
  [ "$(openssl x509 -in "$CRT" -noout -pubkey)" = "$(openssl pkey -in "$KEY" -pubout 2>/dev/null)" ]
}

# Nothing secret here, and CodeKB's user in the container has to read them. First of all, so that
# they stay readable if a renewal below fails.
public() { for f in "$CRT" "$CONF"; do [ ! -f "$f" ] || chmod 644 "$f"; done; }
public

if ! usable; then
  TMP="$(mktemp -d "$DIR/.gitea_cert.XXXXXX")"
  trap 'rm -rf "$TMP"' EXIT
  # A config file instead of -addext, which older LibreSSL versions do not have.
  cat > "$TMP/openssl.cnf" <<'CNF'
[req]
distinguished_name = name
prompt = no
[name]
CN = gitea.internal
[ext]
subjectAltName = DNS:gitea.internal
basicConstraints = critical, CA:TRUE
CNF
  openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 -config "$TMP/openssl.cnf" -extensions ext \
    -keyout "$TMP/key" -out "$TMP/crt" 2>/dev/null || { echo "openssl could not create $CRT" >&2; exit 1; }
  mv -f "$TMP/key" "$KEY"
  mv -f "$TMP/crt" "$CRT"
  echo "created $CRT (if compose.gitea.yaml is running, recreate gitea-proxy and codekb)"
fi
printf '[http "https://gitea.internal/"]\n\tsslCAInfo = /etc/gitea-proxy/tls.crt\n' > "$CONF"
chmod 600 "$KEY"
public
