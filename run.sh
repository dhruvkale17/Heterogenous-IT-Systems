#!/usr/bin/env bash
# Starts the whole prototype: LMS API, LMS web, and the agent orchestrator +
# console. Requires LM Studio's server running on :1234 with a model loaded
# (Developer -> Start Server) - the agent will report a clear error at task
# time if it isn't, rather than failing to boot.
set -e
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a; source .env; set +a
else
  echo "No .env found - using .env.example defaults. Copy it to .env to customize."
  set -a; source .env.example; set +a
fi

LMS_API_PORT=${LMS_API_PORT:-8010}
LMS_WEB_PORT=${LMS_WEB_PORT:-5173}
AGENT_PORT=${AGENT_PORT:-8100}

# Fail with instructions rather than "No such file or directory". A fresh
# clone has no .venv and no node_modules, and the errors bash gives for
# those are not obvious if you have not set the project up before.
if [ ! -x .venv/bin/uvicorn ]; then
  echo "No Python environment found (.venv/bin/uvicorn is missing)."
  echo
  echo "  python3 -m venv .venv"
  echo "  .venv/bin/pip install -r agent/requirements.txt -r lms/requirements.txt"
  echo "  .venv/bin/playwright install chromium"
  echo
  echo "See README.md for the full setup."
  exit 1
fi

if [ ! -d web/node_modules ]; then
  echo "The web frontend has no dependencies installed."
  echo
  echo "  (cd web && npm install)"
  echo
  echo "See README.md for the full setup."
  exit 1
fi

PIDS=()
cleanup() {
  echo ""
  echo "Shutting down..."
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

echo "Starting LMS API on :$LMS_API_PORT"
LMS_DB_URL="${LMS_DB_URL:-sqlite:///./lms.db}" \
LMS_SECRET_KEY="${LMS_SECRET_KEY:-dev-secret-change-me}" \
LMS_WEB_URL="http://localhost:$LMS_WEB_PORT" \
  .venv/bin/uvicorn lms.app.main:app --port "$LMS_API_PORT" --app-dir . &
PIDS+=($!)

echo "Starting LMS web on :$LMS_WEB_PORT"
(cd web && VITE_API_URL="http://localhost:$LMS_API_PORT" npx vite --port "$LMS_WEB_PORT") &
PIDS+=($!)

sleep 2

echo "Starting agent orchestrator + console on :$AGENT_PORT"
LMS_WEB_URL="http://localhost:$LMS_WEB_PORT" \
LMS_API_PORT="$LMS_API_PORT" \
  .venv/bin/uvicorn agent.server:app --port "$AGENT_PORT" --app-dir . &
PIDS+=($!)

sleep 1
echo ""
echo "Console:  http://localhost:$AGENT_PORT"
echo "LMS web:  http://localhost:$LMS_WEB_PORT"
echo "LMS API:  http://localhost:$LMS_API_PORT"
echo ""
echo "Demo logins: alice@corp.com / bob@corp.com / maya@corp.com (manager) - password demo1234"
echo "Make sure LM Studio's server is running on :1234 with a model loaded."
echo ""

wait
