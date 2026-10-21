#!/usr/bin/env bash
# Start the Agent service (backend) with live logs.
# Usage: PORT=8011 LOG_LEVEL=debug ./scripts/start_agent.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-8000}"
LOG_LEVEL="${LOG_LEVEL:-info}"
LOG_FILE="${LOG_FILE:-workspace/agent.log}"

echo "Agent API  -> http://127.0.0.1:${PORT}"
echo "Log file   -> ${LOG_FILE}"
echo

exec uv run sandbox-agent-web --port "$PORT" --log-level "$LOG_LEVEL" --log-file "$LOG_FILE" "$@"
