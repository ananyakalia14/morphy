#!/usr/bin/env sh
set -eu

ACTION="${1:-up}"
EXTRA_ARGS=""
for arg in "$@"; do
  case "$arg" in
    --extra-dbs) EXTRA_ARGS="$EXTRA_ARGS --profile extra-dbs" ;;
    --ollama) EXTRA_ARGS="$EXTRA_ARGS --profile local-ai" ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$REPO_ROOT/.local/demo.env"
COMPOSE_FILE="$REPO_ROOT/docker-compose.demo.yml"
mkdir -p "$REPO_ROOT/.local"

if [ ! -f "$ENV_FILE" ]; then
  echo "Generating disposable local demo secrets in .local/demo.env (gitignored)..."
  cat > "$ENV_FILE" <<EOF
MORPHY_DEMO_PG_PASSWORD=$(python3 -c "import secrets; print(secrets.token_hex(16))")
MORPHY_ENCRYPTION_KEY=$(python3 -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())")
MORPHY_RESULT_KEY=$(python3 -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())")
MORPHY_RELEASE_GRANT_SECRET=$(python3 -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())")
MORPHY_INFERENCE_ENABLED=0
EOF
fi

case "$ACTION" in
  config)
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" $EXTRA_ARGS config --quiet
    echo "docker-compose.demo.yml validated cleanly."
    ;;
  up)
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" $EXTRA_ARGS up -d --build
    echo "MORPHY zero-cost local demo ready (synthetic data only):"
    echo "  Studio UI:   http://127.0.0.1:5173"
    echo "  Engine API:  http://127.0.0.1:8000/api/health/ready"
    ;;
  status)
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" $EXTRA_ARGS ps
    ;;
  down)
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" $EXTRA_ARGS down --remove-orphans
    ;;
  *)
    echo "Usage: $0 [up|down|status|config] [--extra-dbs] [--ollama]" >&2
    exit 1
    ;;
esac
