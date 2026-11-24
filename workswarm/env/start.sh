#!/usr/bin/env bash
# Start WorkSwarm (jiuwenswarm) from source: agent server + gateway + web.
#
#   start.sh             reuse the existing frontend build
#   start.sh --rebuild   rebuild the frontend first
#
# Data lives in $SWARM_HOME (.local/workswarm-home), the model
# comes from ~/.config/expert-bus/models.env, openjiuwen runs from $CORE_SRC.
# The MCP identity proxy (mcp_auth_proxy.py, :$MCP_PROXY_PORT) starts first.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

REBUILD=0
if [ "${1:-}" = "--rebuild" ]; then
  REBUILD=1
fi

if pid="$(swarm_pid)"; then
  ensure_mcp_proxy
  echo "WorkSwarm is already running (pid $pid): http://127.0.0.1:$SWARM_FRONTEND_PORT/"
  exit 0
fi

for port in $SWARM_PORTS; do
  if [ -n "$(port_pids "$port")" ]; then
    echo "port $port is in use; stop that process or override the SWARM_*_PORT variables" >&2
    exit 1
  fi
done

if [ ! -f "$MODELS_ENV" ]; then
  echo "missing $MODELS_ENV (MODEL_BASE_URL, MODEL_API_KEY, MODEL_NAME)" >&2
  exit 1
fi

# Python env: uv sync once, then point openjiuwen at the agent-core worktree.
# Never `uv run` / `uv sync` afterwards: that would reinstall the pinned openjiuwen.
if [ ! -x "$SWARM_PY" ]; then
  (cd "$SWARM_SRC" && uv sync)
fi
core_path="$("$SWARM_PY" -c 'import openjiuwen, os; print(os.path.dirname(os.path.dirname(openjiuwen.__file__)))')"
if [ "$core_path" != "$CORE_SRC" ]; then
  echo "installing openjiuwen from $CORE_SRC (editable)"
  (cd /tmp && uv pip install --python "$SWARM_PY" --no-deps --reinstall-package openjiuwen -e "$CORE_SRC")
fi

if [ "$REBUILD" = 1 ] || [ ! -f "$FRONTEND_DIR/dist/index.html" ]; then
  if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
    (cd "$FRONTEND_DIR" && npm ci --no-audit --no-fund)
  fi
  (cd "$FRONTEND_DIR" && npm run build)
fi

mkdir -p "$RUN_DIR"
# Up before WorkSwarm: its expert-bus MCP server URL (install.sh) is the proxy.
ensure_mcp_proxy
export JIUWENSWARM_DATA_DIR="$SWARM_HOME"
export JIUWENSWARM_WEB_PORT="$SWARM_WEB_PORT"
export JIUWENSWARM_GATEWAY_PORT="$SWARM_GATEWAY_PORT"
export JIUWENSWARM_AGENT_SERVER_PORT="$SWARM_AGENT_SERVER_PORT"
export JIUWENSWARM_FRONTEND_PORT="$SWARM_FRONTEND_PORT"
export JIUWENSWARM_OFFICE_TLS_PORT="$SWARM_OFFICE_TLS_PORT"
# agentbus members (provider runs in the agent server's worker) reach the bus and the service.
export AGENTBUS_CALLER_CONFIG AGENTBUS_SERVICE_URL AGENTBUS_USER_LOGIN
# Local hops bypass the Privoxy proxy; the model endpoint still uses it.
export NO_PROXY="127.0.0.1,localhost,::1${NO_PROXY:+,$NO_PROXY}"
export no_proxy="$NO_PROXY"

# Seed the data dir and write the model settings into its config/.env (mode 600).
# The key is never printed.
(cd "$SWARM_HOME" && "$SWARM_PY" - "$SWARM_HOME" "$MODELS_ENV") <<'PY'
import os
import sys
from pathlib import Path

from jiuwenswarm.common.utils import prepare_workspace

home, models_env = Path(sys.argv[1]), Path(sys.argv[2])
if not (home / "config" / "config.yaml").exists():
    prepare_workspace(overwrite=False, workspace_dir=home)

source = {}
for raw in models_env.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.removeprefix("export ").split("=", 1)
    source[key.strip()] = value.strip().strip("'\"")
missing = [key for key in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME") if not source.get(key)]
if missing:
    sys.exit(f"{models_env} lacks: {', '.join(missing)}")

base_url = source["MODEL_BASE_URL"]
wanted = {
    "API_BASE": base_url,
    "API_KEY": source["MODEL_API_KEY"],
    "MODEL_NAME": source["MODEL_NAME"],
    "MODEL_PROVIDER": "OpenAI",
    "ENDPOINT_PROFILE": "dashscope" if ("dashscope" in base_url or "aliyuncs.com" in base_url) else "openai_compatible",
}
env_file = home / "config" / ".env"
lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
seen = set()
for index, line in enumerate(lines):
    key = line.split("=", 1)[0].strip()
    if key in wanted and not line.lstrip().startswith("#"):
        lines[index] = f'{key}="{wanted[key]}"'
        seen.add(key)
lines += [f'{key}="{value}"' for key, value in wanted.items() if key not in seen]
env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
os.chmod(env_file, 0o600)
PY

# Detached in its own session so stop.sh can signal the whole process group.
pid="$("$SWARM_PY" - "$SWARM_SRC" "$LOG_FILE" "$SWARM_PY" <<'PY'
import subprocess
import sys

src, log, python = sys.argv[1:4]
with open(log, "ab") as out:
    proc = subprocess.Popen(
        [python, "-m", "jiuwenswarm.start_services", "all"],
        cwd=src,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
print(proc.pid)
PY
)"
echo "$pid" > "$PID_FILE"

printf 'starting WorkSwarm (pid %s), log %s ' "$pid" "$LOG_FILE"
for _ in $(seq 1 180); do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo
    echo "WorkSwarm exited during startup; last log lines:" >&2
    tail -n 30 "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    exit 1
  fi
  if curl -sf --noproxy '*' -o /dev/null -m 2 "http://127.0.0.1:$SWARM_FRONTEND_PORT/" \
    && [ -n "$(port_pids "$SWARM_GATEWAY_PORT")" ] && [ -n "$(port_pids "$SWARM_AGENT_SERVER_PORT")" ]; then
    echo
    echo "WorkSwarm is up: http://127.0.0.1:$SWARM_FRONTEND_PORT/"
    echo "  web channel :$SWARM_WEB_PORT  gateway :$SWARM_GATEWAY_PORT  agent server :$SWARM_AGENT_SERVER_PORT"
    echo "  data $SWARM_HOME"
    exit 0
  fi
  printf '.'
  sleep 1
done
echo
echo "WorkSwarm did not answer on :$SWARM_FRONTEND_PORT within 180 s; see $LOG_FILE" >&2
exit 1
