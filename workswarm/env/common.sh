# Shared settings for the WorkSwarm source environment (sourced by start/stop/status).
# Override any of these through the environment before calling the scripts.

ENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEMO_DIR="$(cd "$ENV_DIR/../.." && pwd)"

SWARM_SRC="${SWARM_SRC:-$HOME/worktrees/jiuwenswarm/expert-bus}"
CORE_SRC="${CORE_SRC:-$HOME/worktrees/agent-core/expert-bus}"
SWARM_HOME="${SWARM_HOME:-$DEMO_DIR/.local/workswarm-home}"
MODELS_ENV="${MODELS_ENV:-$HOME/.config/expert-bus/models.env}"

# Keep clear of the bus stack (18080/18092/18180/18300/18310), expert instances
# (19101-19399) and the Docker services on this machine.
# The UI is served on the frontend port; web is the web channel's own HTTP port;
# 27105 is the MCP identity proxy (below).
SWARM_WEB_PORT="${SWARM_WEB_PORT:-27100}"
SWARM_GATEWAY_PORT="${SWARM_GATEWAY_PORT:-27101}"
SWARM_AGENT_SERVER_PORT="${SWARM_AGENT_SERVER_PORT:-27102}"
SWARM_FRONTEND_PORT="${SWARM_FRONTEND_PORT:-27103}"
SWARM_OFFICE_TLS_PORT="${SWARM_OFFICE_TLS_PORT:-27104}"
SWARM_PORTS="$SWARM_WEB_PORT $SWARM_GATEWAY_PORT $SWARM_AGENT_SERVER_PORT $SWARM_FRONTEND_PORT $SWARM_OFFICE_TLS_PORT"

# The expert-bus side: the agentbus member provider reads AGENTBUS_* from the agent
# server's environment (start.sh exports them); install.sh registers the MCP server.
EXPERT_BUS_URL="${EXPERT_BUS_URL:-http://127.0.0.1:18300}"
# WorkSwarm reaches the service's MCP through the local identity proxy (mcp_auth_proxy.py), which
# adds the logged-in person's token, so the service knows who starts a task (contracts §9.3).
MCP_PROXY_PORT="${MCP_PROXY_PORT:-27105}"
EXPERT_BUS_MCP_UPSTREAM="${EXPERT_BUS_MCP_UPSTREAM:-$EXPERT_BUS_URL/mcp}"
EXPERT_BUS_MCP_URL="${EXPERT_BUS_MCP_URL:-http://127.0.0.1:$MCP_PROXY_PORT/mcp}"
AGENTBUS_CALLER_CONFIG="${AGENTBUS_CALLER_CONFIG:-$DEMO_DIR/.local/bus/caller.json}"
AGENTBUS_SERVICE_URL="${AGENTBUS_SERVICE_URL:-$EXPERT_BUS_URL}"
# Whose calls: with a login file (busctl.py login <user>) expert calls carry that person's
# token, so experts that serve each user their own data know who is asking (contracts §8).
AGENTBUS_USER_LOGIN="${AGENTBUS_USER_LOGIN:-}"
if [ -z "$AGENTBUS_USER_LOGIN" ] && [ -f "$DEMO_DIR/.local/bus/login.json" ]; then
  AGENTBUS_USER_LOGIN="$DEMO_DIR/.local/bus/login.json"
fi

SWARM_PY="$SWARM_SRC/.venv/bin/python"
FRONTEND_DIR="$SWARM_SRC/jiuwenswarm/channels/web/frontend"
RUN_DIR="$SWARM_HOME/run"
PID_FILE="$RUN_DIR/workswarm.pid"
LOG_FILE="$RUN_DIR/workswarm.log"
MCP_PROXY_PID_FILE="$RUN_DIR/mcp-proxy.pid"
MCP_PROXY_LOG="$RUN_DIR/mcp-proxy.log"

export PATH="$HOME/.local/bin:$PATH"

swarm_pid() {
  if [ -f "$PID_FILE" ]; then
    local pid
    pid="$(cat "$PID_FILE")"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return 0
    fi
  fi
  return 1
}

# One port per lsof call: `lsof -ti :A :B` treats the second argument as a file name.
port_pids() {
  lsof -nP -t -iTCP:"$1" -sTCP:LISTEN 2>/dev/null || true
}

mcp_proxy_pid() {
  if [ -f "$MCP_PROXY_PID_FILE" ]; then
    local pid
    pid="$(cat "$MCP_PROXY_PID_FILE")"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return 0
    fi
  fi
  return 1
}

# Start the MCP identity proxy unless it is running. It reads the login once at start:
# after `busctl.py login <user>`, restart (stop.sh && start.sh).
ensure_mcp_proxy() {
  if mcp_proxy_pid >/dev/null; then
    return 0
  fi
  if [ -n "$(port_pids "$MCP_PROXY_PORT")" ]; then
    echo "port $MCP_PROXY_PORT is in use; stop that process or set MCP_PROXY_PORT" >&2
    return 1
  fi
  mkdir -p "$RUN_DIR"
  local pid
  pid="$(AGENTBUS_USER_LOGIN="$AGENTBUS_USER_LOGIN" "$SWARM_PY" - "$ENV_DIR/mcp_auth_proxy.py" "$MCP_PROXY_PORT" \
    "$EXPERT_BUS_MCP_UPSTREAM" "$MCP_PROXY_LOG" <<'PY'
import subprocess
import sys

script, port, upstream, log = sys.argv[1:5]
with open(log, "ab") as out:
    proc = subprocess.Popen(
        [sys.executable, script, "--port", port, "--upstream", upstream],
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
print(proc.pid)
PY
)"
  echo "$pid" > "$MCP_PROXY_PID_FILE"
  for _ in $(seq 1 50); do
    if [ -n "$(port_pids "$MCP_PROXY_PORT")" ]; then
      echo "MCP identity proxy :$MCP_PROXY_PORT -> $EXPERT_BUS_MCP_UPSTREAM (pid $pid, login ${AGENTBUS_USER_LOGIN:-none})"
      return 0
    fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
  done
  echo "MCP identity proxy did not start; last log lines:" >&2
  tail -n 5 "$MCP_PROXY_LOG" >&2
  rm -f "$MCP_PROXY_PID_FILE"
  return 1
}
