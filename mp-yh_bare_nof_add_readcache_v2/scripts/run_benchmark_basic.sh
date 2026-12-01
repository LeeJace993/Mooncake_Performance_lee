#!/usr/bin/env bash
# run_benchmark_basic.sh — launch mooncake_benchmark_client.py processes for
# basic (interface benchmark) scenarios on the server.
#
# Usage: run_benchmark_basic.sh MODE LOG_FILE [client args...]
#   MODE: generate-data | remove-keys | prepare-store | benchmark
#
# MODE semantics:
#   - stage modes (generate-data / remove-keys / prepare-store): single
#     foreground process; all extra args are passed through.
#   - benchmark: --num-clients N is a SCRIPT-level flag (NOT forwarded to the
#     client). The script reads BENCH_KEY_COUNT from env.sh, splits the key
#     range evenly, and spawns N parallel processes, injecting
#     --client-id i --key-start S --key-end E into each. All other args are
#     passed through. --client-binds is also script-level: ';'-separated
#     per-client binding specs computed by the orchestrator (see bind_launch
#     below); the runner only prepends numactl, never computes bindings.
#
# All scenario/cluster configuration comes from env.sh (sourced here), then
# env.mooncake.sh (hand-editable mooncake store/SDK tuning defaults; same-name
# vars in env.mooncake.sh win). Per-client stdout goes to
# $LOG_FILE.d/client.$i.log and is merged into LOG_FILE afterwards.

set -u
# kill backgrounded clients if this shell is interrupted or exits
trap 'kill $(jobs -p) 2>/dev/null' EXIT HUP INT TERM
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$SCRIPT_DIR/env.sh"

usage() { echo "usage: $0 MODE LOG_FILE [client args...]" >&2; exit 2; }

[ $# -ge 2 ] || usage
MODE=$1
LOG_FILE=$2
shift 2

case "$MODE" in
  generate-data|remove-keys|prepare-store|benchmark) ;;
  *) echo "[FATAL] unknown MODE: $MODE" >&2; usage ;;
esac

if [ ! -f "$ENV_FILE" ]; then
  echo "[FATAL] env.sh not found in $SCRIPT_DIR" >&2
  exit 1
fi
source "$ENV_FILE"
# Hand-editable mooncake tuning defaults (git-tracked, pushed by deploy_scripts).
# Sourced AFTER env.sh: same-name vars here override the generated env.sh.
# -f guard keeps the script working without the file (local ad-hoc runs).
# Command-line inline env (e.g. MC_YLT_LOG_PATH) still wins over both.
[ -f "$SCRIPT_DIR/env.mooncake.sh" ] && source "$SCRIPT_DIR/env.mooncake.sh"

# Print the inherited transport/env snapshot before each client starts.
print_client_env() {
  printf '[client-env] %s POD_IP=%s NODE_NAME=%s LD_LIBRARY_PATH=%s SETUP_FABRIC_IP=%s MC_FABRIC_IP=%s MC_TCP_BIND_ADDRESS=%s SETUP_UB_DEVICE=%s MC_URMA_TRANS_MODE=%s SETUP_PROTOCOL=%s urma_dev=%s MC_EID_INDEX=%s MC_NOF_VSEGMENT=%s SPDK_URMA_DEV_NAME=%s SPDK_URMA_CAPSULE_TRANSPORT=%s SPDK_URMA_TRANS_MODE=%s\n' \
    "$1" \
    "${POD_IP:-<unset>}" "${NODE_NAME:-<unset>}" "${LD_LIBRARY_PATH:-<unset>}" \
    "${SETUP_FABRIC_IP:-<unset>}" "${MC_FABRIC_IP:-<unset>}" \
    "${MC_TCP_BIND_ADDRESS:-<unset>}" "${SETUP_UB_DEVICE:-<unset>}" \
    "${MC_URMA_TRANS_MODE:-<unset>}" "${SETUP_PROTOCOL:-<unset>}" \
    "${urma_dev:-<unset>}" "${MC_EID_INDEX:-<unset>}" "${MC_NOF_VSEGMENT:-<unset>}" \
    "${SPDK_URMA_DEV_NAME:-<unset>}" "${SPDK_URMA_CAPSULE_TRANSPORT:-<unset>}" \
    "${SPDK_URMA_TRANS_MODE:-<unset>}"
}
# Collect passthrough args; extract script-level flags (--num-clients and
# --client-binds are consumed here and NOT forwarded to the client).
NUM_CLIENTS=1
CLIENT_BINDS=""
ARGS=()

while [ $# -gt 0 ]; do
  if [ "$1" = "--num-clients" ] && [ $# -ge 2 ]; then
    NUM_CLIENTS=$2
    shift 2
    continue
  fi
  if [ "$1" = "--client-binds" ] && [ $# -ge 2 ]; then
    CLIENT_BINDS=$2
    shift 2
    continue
  fi
  ARGS+=("$1")
  shift
done

if [ "$MODE" != "benchmark" ] && [ "$NUM_CLIENTS" -gt 1 ]; then
  echo "[FATAL] --num-clients is only valid for benchmark mode" >&2
  exit 1
fi

PYTHON="${ORCH_VENV:-python3}"
CLIENT="$SCRIPT_DIR/mooncake_benchmark_client.py"
mkdir -p "$(dirname "$LOG_FILE")"
# orchestrator .state ledger: client pids are appended below (all modes).
: > "$LOG_FILE.pids"

# resolve the binding spec of client ordinal $1 (1-based) into LAUNCH_CMD
# (numactl argv prefix, possibly empty) + BIND_ARGS (client --cpu-bind).
# Spec forms: m:<node>:<list> -> numactl --physcpubind + --membind
#             p:<node>:<list> -> numactl --physcpubind + --preferred
#             c:<list>        -> numactl --physcpubind only
#             <list>          -> client-side --cpu-bind (numactl missing)
#             -               -> no binding
# The client also gets --cpu-bind <list> in every numactl form so it
# re-confirms the affinity and logs its `cpu binding:` line.
IFS=';' read -r -a BIND_SPECS <<< "$CLIENT_BINDS"

bind_launch() {
  local spec rest nn list
  if [ "$1" -ge 1 ] && [ "$1" -le "${#BIND_SPECS[@]}" ]; then
    spec="${BIND_SPECS[$(($1 - 1))]}"
  else
    spec="-"
  fi
  LAUNCH_CMD=()
  BIND_ARGS=""
  case "$spec" in
    m:*:*|p:*:*)
      rest="${spec:2}"
      nn="${rest%%:*}"
      list="${rest#*:}"
      if [ "${spec:0:1}" = "m" ]; then
        LAUNCH_CMD=(numactl "--physcpubind=$list" "--membind=$nn")
      else
        LAUNCH_CMD=(numactl "--physcpubind=$list" "--preferred=$nn")
      fi
      BIND_ARGS="--cpu-bind $list"
      ;;
    c:*)
      list="${spec#c:}"
      LAUNCH_CMD=(numactl "--physcpubind=$list")
      BIND_ARGS="--cpu-bind $list"
      ;;
    -|"")
      ;;
    *:*)
      echo "[FATAL] bad client-binds spec '$spec' (marker missing?)" >&2
      exit 1
      ;;
    *)
      BIND_ARGS="--cpu-bind $spec"
      ;;
  esac
}

if [ "$MODE" = "benchmark" ] && [ "$NUM_CLIENTS" -gt 1 ]; then
  KEY_COUNT="${BENCH_KEY_COUNT:-0}"
  if [ "$KEY_COUNT" -lt "$NUM_CLIENTS" ]; then
    echo "[FATAL] BENCH_KEY_COUNT=$KEY_COUNT < num-clients=$NUM_CLIENTS" >&2
    exit 1
  fi
  LOG_DIR="$LOG_FILE.d"
  rm -rf "$LOG_DIR"
  mkdir -p "$LOG_DIR"
  RC=0
  for i in $(seq 1 "$NUM_CLIENTS"); do
    START=$(( (i - 1) * KEY_COUNT / NUM_CLIENTS ))
    END=$(( i * KEY_COUNT / NUM_CLIENTS ))
    bind_launch "$i"
    print_client_env "client-id=$i mode=$MODE"
    # per-client ylt easylog file (absolute path; merged below with headers)
    MC_YLT_LOG_PATH="$LOG_DIR/client.$i.ylt.log" \
    ${LAUNCH_CMD[@]+"${LAUNCH_CMD[@]}"} "$PYTHON" "$CLIENT" \
      --mode "$MODE" \
      --client-id "$i" --key-start "$START" --key-end "$END" \
      $BIND_ARGS \
      "${ARGS[@]}" \
      > "$LOG_DIR/client.$i.log" 2>&1 &
    echo $! >> "$LOG_FILE.pids"
  done
  for pid in $(jobs -p); do
    wait "$pid" || RC=1
  done
  # merge per-client logs + ylt easylog into the final LOG_FILE with headers
  : > "$LOG_FILE"
  for f in "$LOG_DIR"/client.*.log; do
    [ -f "$f" ] || continue
    cat "$f" >> "$LOG_FILE"
  done
  : > "$LOG_FILE.ylt.log"
  for f in "$LOG_DIR"/client.*.ylt.log; do
    [ -f "$f" ] || continue
    echo "===== $(basename "$f") =====" >> "$LOG_FILE.ylt.log"
    cat "$f" >> "$LOG_FILE.ylt.log"
  done
  rm -rf "$LOG_DIR"
else
  # single-process/stage mode: write DIRECTLY to LOG_FILE so the output is
  # live while the process runs (Python output is line-buffered); ylt
  # easylog -> absolute path next to the log. Binding only applies to
  # benchmark mode (the spec list then carries exactly one entry).
  if [ "$MODE" = "benchmark" ]; then
    bind_launch 1
  else
    LAUNCH_CMD=()
    BIND_ARGS=""
  fi
  print_client_env "client-id=1 mode=$MODE"
  MC_YLT_LOG_PATH="$LOG_FILE.ylt.log" \
  ${LAUNCH_CMD[@]+"${LAUNCH_CMD[@]}"} "$PYTHON" "$CLIENT" --mode "$MODE" ${BIND_ARGS} "${ARGS[@]}" \
    > "$LOG_FILE" 2>&1 &
  CHILD=$!
  echo "$CHILD" >> "$LOG_FILE.pids"
  wait "$CHILD"
  RC=$?
fi
exit "$RC"
