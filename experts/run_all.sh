#!/usr/bin/env bash
# Start / stop the twelve report experts on this machine.
#
#   experts/run_all.sh start [ids...]   # default: all twelve, ports 19111–19122
#   experts/run_all.sh stop  [ids...]
#   experts/run_all.sh status
#   experts/run_all.sh grant            # let the bus caller invoke all twelve (after they registered)
#
# Env: EXPERT_MODEL (default deepseek-v4.1-flash), MACHINE (mac-local), ADVERTISE_HOST (host.docker.internal).
# Logs: .local/logs/<id>.log; pid files: .local/run/<id>.pid (both outside git).
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PY="$ROOT/.venv/bin/python"
BUS="$ROOT/.local/bus/expert.json"
LOGS="$ROOT/.local/logs"
RUN="$ROOT/.local/run"
ALL="material finance-analyst fin-insight risk-analyst capital-analyst chart visualizer writer numeric-checker citation-checker editor-in-chief disclosure-officer"
export EXPERT_MODEL="${EXPERT_MODEL:-deepseek-v4.1-flash}"
MACHINE="${MACHINE:-mac-local}"
ADVERTISE_HOST="${ADVERTISE_HOST:-host.docker.internal}"
mkdir -p "$LOGS" "$RUN"

port_of() {
  i=0
  for id in $ALL; do
    if [ "$id" = "$1" ]; then echo $((19111 + i)); return; fi
    i=$((i + 1))
  done
  echo "unknown expert: $1" >&2; exit 2
}

alive() { [ -f "$RUN/$1.pid" ] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

start_one() {
  id="$1"; port="$(port_of "$id")"
  if alive "$id"; then echo "$id already running (pid $(cat "$RUN/$id.pid"))"; return; fi
  # New session (os.setsid) so the experts outlive this shell and its process group; exec keeps the pid.
  cd "$HERE"
  "$PY" -c 'import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' \
      "$PY" -m expertbus_expert.host --role "$id" --port "$port" --bus "$BUS" \
      --advertise-host "$ADVERTISE_HOST" --machine "$MACHINE" </dev/null >"$LOGS/$id.log" 2>&1 &
  echo $! >"$RUN/$id.pid"
  cd - >/dev/null
  echo "$id → :$port (pid $(cat "$RUN/$id.pid"))"
}

stop_one() {
  id="$1"
  if alive "$id"; then
    pid="$(cat "$RUN/$id.pid")"; kill "$pid"
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" || true
    echo "$id stopped"
  fi
  rm -f "$RUN/$id.pid"
}

wait_registered() {
  for id in "$@"; do
    for _ in $(seq 1 60); do
      grep -q '"state": "registered"' "$LOGS/$id.log" 2>/dev/null && break
      alive "$id" || { echo "$id exited; see $LOGS/$id.log" >&2; break; }
      sleep 0.5
    done
    grep -q '"state": "registered"' "$LOGS/$id.log" 2>/dev/null && echo "$id registered" || echo "$id NOT registered" >&2
  done
}

cmd="${1:-status}"; [ $# -gt 0 ] && shift
ids="${*:-$ALL}"
case "$cmd" in
  start)  for id in $ids; do start_one "$id"; done; wait_registered $ids ;;
  stop)   for id in $ids; do stop_one "$id"; done ;;
  restart) for id in $ids; do stop_one "$id"; done; for id in $ids; do start_one "$id"; done; wait_registered $ids ;;
  status) for id in $ALL; do
            if alive "$id"; then echo "up   $id :$(port_of "$id") pid $(cat "$RUN/$id.pid")"; else echo "down $id"; fi
          done ;;
  grant)  "$PY" "$ROOT/bus/busctl.py" grant $ids ;;
  *) echo "usage: $0 start|stop|restart|status|grant [ids...]" >&2; exit 2 ;;
esac
