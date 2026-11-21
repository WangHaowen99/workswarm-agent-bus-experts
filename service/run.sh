#!/usr/bin/env bash
# Start the expert-bus service on 127.0.0.1:18300 (HTTP + SSE under /api, MCP at /mcp).
# Env: EXPERT_BUS_PORT, EXPERT_BUS_CALLER (caller.json), EXPERT_BUS_STATE, EXPERT_BUS_RECRUITER, EXPERT_BUS_PACE.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(dirname "$here")"
py="${PYTHON:-$root/.venv/bin/python}"
cd "$here"
# loopback calls must not go through the system proxy; model calls are made by experts, not here
export NO_PROXY="127.0.0.1,localhost,host.docker.internal${NO_PROXY:+,$NO_PROXY}"
exec "$py" -m expertbus_service "$@"
