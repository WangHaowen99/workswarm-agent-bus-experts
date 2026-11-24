#!/usr/bin/env bash
# Show whether the source-run WorkSwarm is up, on which ports, with which openjiuwen.
set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

if pid="$(swarm_pid)"; then
  echo "running  pid $pid  http://127.0.0.1:$SWARM_FRONTEND_PORT/"
else
  echo "stopped"
fi
for port in $SWARM_PORTS; do
  holder="$(port_pids "$port" | head -n 1)"
  if [ -n "$holder" ]; then
    echo "  :$port listening (pid $holder)"
  else
    echo "  :$port free"
  fi
done
if pid="$(mcp_proxy_pid)"; then
  echo "  mcp proxy :$MCP_PROXY_PORT -> $EXPERT_BUS_MCP_UPSTREAM (pid $pid)"
else
  echo "  mcp proxy stopped"
fi
echo "  login  ${AGENTBUS_USER_LOGIN:-none}"
if [ -x "$SWARM_PY" ]; then
  echo "  openjiuwen $("$SWARM_PY" -c 'import openjiuwen, os; print(os.path.dirname(os.path.dirname(openjiuwen.__file__)))')"
fi
echo "  source $SWARM_SRC ($(git -C "$SWARM_SRC" rev-parse --abbrev-ref HEAD 2>/dev/null))"
echo "  data   $SWARM_HOME"
echo "  log    $LOG_FILE"
