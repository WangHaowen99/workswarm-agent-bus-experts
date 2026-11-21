#!/usr/bin/env bash
# Start a node agent. Local default:  node/run.sh --name mac-local
# Another machine (service and RDC reached through SSH tunnels):
#   node/run.sh --name gpu-1 --service http://127.0.0.1:18300 --bus ~/expert-bus/expert.json \
#               --advertise-host host.docker.internal --ports 19201-19220
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(dirname "$here")"
py="${PYTHON:-$root/.venv/bin/python}"
export NO_PROXY="127.0.0.1,localhost,host.docker.internal${NO_PROXY:+,$NO_PROXY}"
exec "$py" "$here/agent.py" --python "$py" "$@"
