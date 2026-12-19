#!/usr/bin/env bash
# Clone (or refresh) the pinned awslabs/codekb release and build its image.
# Pinned tag and commit live in compat/codekb.json. Safe to run repeatedly.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_tag"])' "$ROOT/compat/codekb.json")"
COMMIT="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["codekb_commit"])' "$ROOT/compat/codekb.json")"
DEST="${CODEKB_CLONE_DIR:-$HOME/.cache/codekb-local-bridge/codekb-$TAG}"
IMAGE="${CODEKB_IMAGE:-codekb:$TAG}"

if [ ! -d "$DEST/.git" ]; then
  mkdir -p "$(dirname "$DEST")"
  git -c advice.detachedHead=false clone --quiet --branch "$TAG" --depth 1 https://github.com/awslabs/codekb.git "$DEST"
fi

actual="$(git -C "$DEST" rev-parse --short=7 HEAD)"
if [ "$actual" != "$COMMIT" ]; then
  echo "error: $DEST is at $actual, expected $COMMIT ($TAG)" >&2
  exit 1
fi

# CodeKB's Dockerfile defaults to BASE_PLATFORM=linux/amd64, which fails on an arm64 host
# without emulation ("exec format error"). Build for this host's CPU; CODEKB_PLATFORM overrides.
case "$(uname -m)" in
  aarch64|arm64) HOST_PLATFORM=linux/arm64 ;;
  *)             HOST_PLATFORM=linux/amd64 ;;
esac
PLATFORM="${CODEKB_PLATFORM:-$HOST_PLATFORM}"
sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi; }

if [ "${SKIP_BUILD:-0}" != "1" ]; then
  # The image copies these files and runs as another user; a clone under umask 077 is unreadable to it.
  chmod -R go+rX "$DEST"
  docker build --quiet --build-arg BASE_PLATFORM="$PLATFORM" -t "$IMAGE" "$DEST" >/dev/null
  echo "image: $IMAGE ($PLATFORM) $(docker image inspect --format '{{.Id}}' "$IMAGE")"
fi
echo "dockerfile_sha256: $(sha256 "$DEST/Dockerfile" | cut -d' ' -f1)"
echo "clone: $DEST ($actual)"
