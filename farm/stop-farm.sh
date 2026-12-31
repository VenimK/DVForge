#!/usr/bin/env bash
# DVForge farm — stop the local worker, DVForge (:8765), and the queue (:8766).
#
# --with-app / --with-queue leave app.py and queue.py running on purpose after
# Ctrl+C, so other machines keep claiming. worker.py itself has no port: killing
# only :8765 and :8766 leaves it claiming, and deleting its lock lets a second
# copy start beside it. The default stop signals worker.py too.
#
# Usage:
#   ./farm/stop-farm.sh            # stop worker.py, :8765 and :8766
#   ./farm/stop-farm.sh 8766       # stop only the queue (leave the worker)
#   ./farm/stop-farm.sh --workers  # stop only worker.py
#   ./farm/stop-farm.sh --force    # kill -9 immediately, no grace period
set -e
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORKER_PY="$HERE/worker.py"

parse_stop_args() {
  FORCE=false
  STOP_WORKERS=false
  PORTS=()
  local explicit=false arg
  for arg in "$@"; do
    case "$arg" in
      --force) FORCE=true ;;
      --workers) STOP_WORKERS=true; explicit=true ;;
      --) ;;
      -*)
        echo "Unknown option: $arg" >&2
        return 1
        ;;
      *) PORTS+=("$arg"); explicit=true ;;
    esac
  done
  if ! $explicit; then
    PORTS=(8765 8766)
    STOP_WORKERS=true
  fi
}

NAME_FOR_PORT() {
  case "$1" in
    8765) echo "DVForge app (app.py)" ;;
    8766) echo "farm queue (queue.py)" ;;
    *) echo "process" ;;
  esac
}

# Graceful stop, then kill -9. Echoes nothing. Returns 1 when -9 was required.
# $1 pid, $2 signal name (TERM, INT, …). --force always uses -9 and returns 0.
graceful_kill() {
  local pid=$1 sig=$2 i
  if $FORCE; then
    kill -9 "$pid" 2>/dev/null || true
    return 0
  fi
  kill -"$sig" "$pid" 2>/dev/null || true
  for i in 1 2 3 4 5; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
    return 1
  fi
  return 0
}

process_cwd() {
  local pid=$1 cwd=""
  if [ -d "/proc/$pid" ]; then
    cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  else
    cwd=$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | awk '/^n/ {sub(/^n/,""); print; exit}')
  fi
  printf '%s' "$cwd"
}

is_python_pid() {
  local name
  # macOS comm is truncated to 16 chars (often a path). ucomm is "Python".
  name=$(ps -p "$1" -o ucomm= 2>/dev/null || true)
  if [ -z "$name" ]; then
    name=$(ps -p "$1" -o comm= 2>/dev/null || true)
  fi
  name=$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')
  case "$name" in
    *python*) return 0 ;;
  esac
  return 1
}

# True when this pid is python running THIS farm's worker.py (absolute path,
# `farm/worker.py` from the repo root, or `worker.py` from this directory).
pid_is_our_worker() {
  local pid=$1 cmd cwd word candidate resolved target
  is_python_pid "$pid" || return 1
  cmd=$(ps -ww -p "$pid" -o command= 2>/dev/null || true)
  target=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$WORKER_PY")
  cwd=$(process_cwd "$pid")
  for word in $cmd; do
    case "$word" in
      *worker.py) ;;
      *) continue ;;
    esac
    if [ "${word#/}" != "$word" ]; then
      candidate=$word
    elif [ -n "$cwd" ]; then
      candidate="$cwd/$word"
    else
      continue
    fi
    resolved=$(python3 -c 'import os,sys
p=sys.argv[1]
print(os.path.realpath(p) if os.path.exists(p) else "")' "$candidate" 2>/dev/null || true)
    if [ -n "$resolved" ] && [ "$resolved" = "$target" ]; then
      return 0
    fi
  done
  return 1
}

list_worker_pids() {
  local pid cmd
  ps -ww -ax -o pid=,command= 2>/dev/null | while read -r pid cmd; do
    case "$cmd" in
      *worker.py*) ;;
      *) continue ;;
    esac
    if pid_is_our_worker "$pid"; then
      echo "$pid"
    fi
  done
}

clean_locks() {
  local shopt_state pid lock removed=0
  shopt_state=$(shopt -p nullglob || true)
  shopt -s nullglob
  for lock in "$HERE"/.worker-*.lock; do
    [ -e "$lock" ] || continue
    pid=$(tr -cd '0-9' < "$lock" || true)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$lock"
      removed=$((removed + 1))
    fi
  done
  eval "$shopt_state"
  if [ "$removed" -gt 0 ]; then
    echo "  ✓ removed $removed worker lock file(s)"
  fi
}

main() {
  cd "$HERE"
  parse_stop_args "$@" || exit 1

  if ! command -v lsof >/dev/null 2>&1; then
    echo "lsof not found — install it (e.g. 'sudo apt install lsof') or stop the"
    echo "processes manually: ps aux | grep -E 'app\.py|queue\.py|worker\.py'"
    exit 1
  fi

  local stopped_any=false

  if $STOP_WORKERS; then
    local worker_pids pid cmd
    worker_pids=$(list_worker_pids | sort -u)
    if [ -z "$worker_pids" ]; then
      echo "  · worker.py — nothing running"
    else
      for pid in $worker_pids; do
        cmd=$(ps -ww -p "$pid" -o command= 2>/dev/null | cut -c1-80 || true)
        # SIGINT is the worker's Ctrl+C path (releases its lock, stops the app
        # it started). SIGTERM would die without running that cleanup.
        if graceful_kill "$pid" INT; then
          if $FORCE; then
            echo "  ✓ worker.py — killed pid $pid: $cmd"
          else
            echo "  ✓ worker.py — stopped pid $pid: $cmd"
          fi
        else
          echo "  ✓ worker.py — pid $pid did not exit, force-killed: $cmd"
        fi
        stopped_any=true
      done
    fi
  fi

  if [ ${#PORTS[@]} -gt 0 ]; then
    local port pids label pid cmd
    for port in "${PORTS[@]}"; do
      pids=$(lsof -ti "tcp:${port}" -sTCP:LISTEN 2>/dev/null || true)
      label="$(NAME_FOR_PORT "$port")"
      if [ -z "$pids" ]; then
        echo "  · :$port — nothing listening ($label)"
        continue
      fi
      for pid in $pids; do
        cmd=$(ps -ww -p "$pid" -o command= 2>/dev/null | cut -c1-80 || true)
        if graceful_kill "$pid" TERM; then
          if $FORCE; then
            echo "  ✓ :$port — killed pid $pid ($label): $cmd"
          else
            echo "  ✓ :$port — stopped pid $pid ($label): $cmd"
          fi
        else
          echo "  ✓ :$port — pid $pid ($label) did not exit, force-killed: $cmd"
        fi
        stopped_any=true
      done
    done
  fi

  # Only drop locks whose PID is already gone. A port-only stop must not
  # unlock a worker that is still claiming.
  clean_locks

  if ! $stopped_any; then
    if $STOP_WORKERS; then
      echo "Nothing was running."
    else
      echo "Nothing was running on: ${PORTS[*]}"
    fi
  fi
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
