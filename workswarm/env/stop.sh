#!/usr/bin/env bash
# Stop the WorkSwarm started by start.sh (its whole process group) and the MCP identity proxy.
set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

if pid="$(swarm_pid)"; then
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null
  fi
  echo "stopped WorkSwarm (pid $pid)"
else
  echo "WorkSwarm is not running"
fi
rm -f "$PID_FILE"

if pid="$(mcp_proxy_pid)"; then
  kill -TERM "$pid" 2>/dev/null
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null
  echo "stopped MCP identity proxy (pid $pid)"
fi
rm -f "$MCP_PROXY_PID_FILE"

# Children that left the group (e.g. a respawned worker) but still hold our ports.
for port in $SWARM_PORTS; do
  for p in $(port_pids "$port"); do
    if ps -o command= -p "$p" | grep -q "jiuwenswarm"; then
      kill -TERM "$p" 2>/dev/null && echo "stopped leftover pid $p on :$port"
    else
      echo "port $port is held by pid $p, which is not WorkSwarm; left alone" >&2
    fi
  done
done
