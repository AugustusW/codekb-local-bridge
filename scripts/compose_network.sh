# shellcheck shell=bash
# Sourced by the scripts that start CodeKB with `docker run`: prints the stack's "front" network,
# so CodeKB can reach the services by name (bridge:8787, storage:8333). Looked up by compose
# labels, so a project name from COMPOSE_PROJECT_NAME, .env or -p all work. BRIDGE_NETWORK
# overrides the lookup. Run from the repository root.
compose_front_network() {
  if [ -n "${BRIDGE_NETWORK:-}" ]; then echo "$BRIDGE_NETWORK"; return 0; fi
  local project net
  project="$(docker compose config --format json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')" || {
    echo "cannot read the compose project (run from the repository root, with .env.bridge present)" >&2
    return 1
  }
  net="$(docker network ls -q --filter "label=com.docker.compose.project=$project" \
    --filter label=com.docker.compose.network=front | head -1)"
  if [ -z "$net" ]; then
    echo "network 'front' of compose project '$project' not found: start the stack first (docker compose up -d)" >&2
    return 1
  fi
  docker network inspect -f '{{.Name}}' "$net"
}

# Refuses (exit 1) an env file whose bridge endpoint the bridge would answer with 403: the
# scripts' env template uses http://bridge:8787, which an older .env.bridge does not allow.
# Reads BRIDGE_ALLOWED_HOSTS from the resolved compose config, as the bridge gets it.
compose_check_bridge_host() {
  local env_file="$1" endpoint host allowed
  endpoint="$(sed -n 's/^AWS_ENDPOINT_URL_BEDROCK_RUNTIME=//p' "$env_file" | tail -1)"
  [ -n "$endpoint" ] || return 0
  host="${endpoint#*://}"
  host="${host%%/*}"
  allowed="$(docker compose config --format json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["bridge"]["environment"].get("BRIDGE_ALLOWED_HOSTS",""))')" || {
    echo "cannot read BRIDGE_ALLOWED_HOSTS from the compose config (is .env.bridge present?)" >&2
    return 1
  }
  case ",$allowed," in
    *",$host,"*) return 0 ;;
  esac
  echo "$env_file sends model calls to $host, but BRIDGE_ALLOWED_HOSTS in .env.bridge is '$allowed'," >&2
  echo "so the bridge would refuse them (403). Add $host to BRIDGE_ALLOWED_HOSTS and run" >&2
  echo "'docker compose up -d' (see CHANGELOG, Upgrading)." >&2
  return 1
}

# The directory with the secret files. Compose also reads BRIDGE_SECRETS_DIR from .env, so look
# there too: the scripts and compose must use one directory. Run from the repository root.
bridge_secrets_dir() {
  local dir="${BRIDGE_SECRETS_DIR:-}"
  if [ -z "$dir" ] && [ -f .env ]; then
    dir="$(sed -n 's/^BRIDGE_SECRETS_DIR=//p' .env | tail -1 | tr -d "\"'\r")"
    dir="${dir/#\~/$HOME}"
  fi
  echo "${dir:-$HOME/.config/codekb-bridge}"
}
