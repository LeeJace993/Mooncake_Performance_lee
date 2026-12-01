#!/usr/bin/env bash
set -euo pipefail
SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# v2: bind the complete Store launcher before SPDK/SDK libraries initialize.
CPU_GROUP="store-recall-${STORE_SLOT:?STORE_SLOT is required}"
if [[ "${NOF_CPU_BOUND_GROUP:-}" != "$CPU_GROUP" ]]; then
    exec python3 "$SCRIPTS_DIR/nof_cpu_isolation.py" exec --group "$CPU_GROUP" \
        --state /tmp/nof_cpu_affinity.json -- bash "$0" "$@"
fi

BIN=/home/Mooncake/outputs/bin
SPDK=/home/mooncake/spdk
NQN="${NOF_TARGET_NQN:-nqn.2026-01.io.spdk:urma-gpu-test}"
TARGET_PORT="${NOF_TARGET_PORT:-4420}"
TARGET_PIDFILE="${NOF_TARGET_PIDFILE:-/var/tmp/nvmf_tgt.pid}"
RPC_SOCKET="${NOF_TARGET_RPC_SOCKET:-/var/tmp/spdk.sock}"
NULL_BDEV_NAME="${NOF_TARGET_NULL_BDEV_NAME:-Null0}"

: "${POD_IP:?set the Store Pod IP}"
: "${MASTER_ENDPOINT:?set the master RPC endpoint}"
[[ "${STORE_SLOT:-}" =~ ^[01]$ ]] || { echo 'STORE_SLOT must be 0 or 1' >&2; exit 1; }
[[ "$TARGET_PORT" =~ ^[0-9]+$ ]] && (( TARGET_PORT >= 1 && TARGET_PORT <= 65535 )) || {
    echo 'invalid NOF_TARGET_PORT' >&2; exit 1;
}
if [[ "$NQN" != nqn.2026-01.io.spdk:urma-gpu-test || "$TARGET_PORT" != 4420 ||
      "$TARGET_PIDFILE" != /var/tmp/nvmf_tgt.pid || "$RPC_SOCKET" != /var/tmp/spdk.sock ]]; then
    grep -q 'NOF_TARGET_NQN' "$SPDK/target_nvme_takeover.sh" || {
        echo 'custom NoF target identity requires a rebuilt SPDK image' >&2
        exit 1
    }
fi

# 启用 readcache / W2 前先确认镜像里的 target_nvme_takeover.sh 真的支持这些参数。
# 旧镜像会静默忽略新变量，把缓存实验跑成纯 SSD 基线而不报错。
require_readcache_support() {
    local mib="${NOF_READ_CACHE_MIB:-0}"
    local ack="${NOF_WRITE_ACK_POLICY:-backend_complete}"
    local script="${SPDK:-/home/mooncake/spdk}/target_nvme_takeover.sh"

    (( mib > 0 )) || return 0
    if [[ ! -f "$script" ]]; then
        echo "readcache: 缺少 $script，需要重编 SPDK 镜像" >&2
        return 1
    fi
    grep -q 'bdev_readcache_create' "$script" || {
        echo "readcache: 镜像不支持 bdev_readcache_create，拒绝以 NOF_READ_CACHE_MIB=$mib 启动" >&2
        return 1
    }
    if [[ "$ack" == volatile_early_ack_wait_read ]]; then
        grep -q 'NOF_WRITE_ACK_POLICY' "$script" &&
        grep -q -- '--dirty-capacity-bytes' "$script" || {
            echo "readcache: W2 需要镜像支持 NOF_WRITE_ACK_POLICY/--dirty-capacity-bytes" >&2
            return 1
        }
    fi
    return 0
}
require_readcache_support || exit 1
export NOF_HUGEPAGES_MODE=verify

LOCAL_TARGET_IP="$POD_IP"
# Resolve inside the Pod: static CPU Manager may assign a restricted cpuset.
TARGET_CPU_MASK="$(python3 "$SCRIPTS_DIR/nof_cpu_isolation.py" reactors \
    --group "$CPU_GROUP" --requested "${TARGET_CPU_MASK:-auto}")"
echo "[INFO] v2 CPU group=$CPU_GROUP; Target CPU mask=${TARGET_CPU_MASK} (eight-CPU Pod budget)"


export LD_LIBRARY_PATH="${BIN%/bin}/lib:/usr/lib64:/usr/lib64/urma:${LD_LIBRARY_PATH:-}"
source /home/mooncake/scripts/k8s-mooncake_common.sh
export_urma_device
export_nof_urma_env
echo "Selected target URMA_DEVICE=$URMA_DEVICE"
export PYTHONPATH="$SPDK/python:${PYTHONPATH:-}"
export SPDK_URMA_DEV_NAME="$URMA_DEVICE"
export SPDK_URMA_CAPSULE_TRANSPORT=tcp
export SPDK_URMA_TRACE=0
export SPDK_URMA_TARGET_DUMP_SEC=5
export URMA_LOG_LEVEL=warn

[[ -x "$BIN/nof_register" ]] || {
    echo 'NoF register binary is missing' >&2
    exit 1
}
[[ -x "$SPDK/bin/nvmf_tgt" && -x "$SPDK/scripts/rpc.py" ]] || {
    echo 'SPDK target or RPC script is missing from the image' >&2
    exit 1
}
# The image stores nvmf_tgt under spdk/bin; takeover expects build/bin.
mkdir -p /opt/spdk/build
ln -sfn "$SPDK/bin" /opt/spdk/build/bin
ln -sfn "$SPDK/scripts" /opt/spdk/scripts
ln -sfn "$SPDK/python" /opt/spdk/python

# Small slots require the rebuilt SPDK capability negotiation and takeover.
grep -q 'effective_max_io_size' "$SPDK/target_nvme_takeover.sh" || {
    echo 'v4 requires a rebuilt SPDK image with independent iobuf slot sizing' >&2
    exit 1
}
# v4 iobuf profile: derive pool and hugepages from slot/strip; no host writes.
profile_vars="$(python3 "${SCRIPTS_DIR}/nof_iobuf_profile.py" \
    --slot "${NOF_IOBUF_LARGE_BUFSIZE:-1048576}" \
    --stripe-kib "${NOF_RAID_STRIP_KIB:-1024}" --shell)" || exit 1
eval "$profile_vars"
args=(-p "${SPDK_URMA_CAPSULE_TRANSPORT:-urma}" -i "$LOCAL_TARGET_IP" -N "$URMA_DEVICE" -w /opt/spdk
      -L /usr/lib64 -y -m "${TARGET_CPU_MASK}" -I "$NOF_IOBUF_SPEC" -O 8388608 -C 32)
# Shared host lock covers selection, ownership recording and binding. Pending
# claims exclude disks even before vfio binding. Keep failed claims for stop.sh.
NVME_CLAIM_ROOT=/var/lib/mooncake/nof-nvme-claims
acquire_nvme_claim_lock() {
    : "${NOF_NVME_OWNER_UID:?namespace UID required for SSD ownership}"
    : "${POD_UID:?Pod UID required for SSD ownership}"
    mkdir -p "$NVME_CLAIM_ROOT"
    exec {nvme_claim_fd}>"$NVME_CLAIM_ROOT/allocation.lock"
    flock -x "$nvme_claim_fd"
}
release_nvme_claim_lock() {
    if [[ -n "${nvme_claim_fd:-}" ]]; then
        flock -u "$nvme_claim_fd"
        exec {nvme_claim_fd}>&-
        unset nvme_claim_fd
    fi
}

case "${BDEV_MODE:-null}" in
    null) segment_count=1; args+=(-Z) ;;
    nvme)
        # Two Store Pods share one host PCI bus. The legacy takeover script
        # restores every VFIO NVMe controller and would detach slot 0's disk.
        grep -q '^SKIP_VFIO_RESTORE="${NOF_SKIP_VFIO_RESTORE:-0}"' \
            "$SPDK/target_nvme_takeover.sh" || {
            echo 'NVMe recall requires a rebuilt SPDK image with NOF_SKIP_VFIO_RESTORE' >&2
            exit 1
        }
        export NOF_SKIP_VFIO_RESTORE=1
        [[ "${DISKS_PER_POD:-}" =~ ^[1-9][0-9]*$ ]] || { echo 'DISKS_PER_POD must be positive' >&2; exit 1; }
        acquire_nvme_claim_lock
        selected_disks="$(python3 /home/mooncake/scripts/k8s-select_nvme_disks.py \
            "$DISKS_PER_POD" --shared-root "$NVME_CLAIM_ROOT" \
            --owner-uid "$NOF_NVME_OWNER_UID" --store-slot "$STORE_SLOT")"
        segment_count=1
        args+=(-d "$selected_disks")
        if (( DISKS_PER_POD > 1 )); then args+=(-R "$NOF_RAID_STRIP_KIB"); fi ;;
    *) echo "invalid BDEV_MODE=$BDEV_MODE" >&2; exit 1 ;;
esac

stop_children() {
    [[ -z "${target_pid:-}" ]] || kill "$target_pid" 2>/dev/null || true
}
trap stop_children EXIT
trap 'exit 143' TERM INT

# Reuse the existing Store log hostPath. Keep each target start separate so
# a failed connection's log survives Pod replacement and later retries.
if [[ -z "${NOF_TARGET_LOGFILE:-}" ]]; then
    target_log_root="/var/log/mooncake/store/${POD_NAME:-target}"
    mkdir -p "$target_log_root"
    target_log_run="$(mktemp -d "$target_log_root/run.XXXXXXXX")"
    export NOF_TARGET_LOGFILE="$target_log_run/nvmf_tgt.log"
fi
mkdir -p "$(dirname "$NOF_TARGET_LOGFILE")"
# Preserve existing kubectl exec ... tail /tmp/nvmf_tgt.log commands, including
# legacy takeover images that still open the fixed /tmp path.
if [[ "$NOF_TARGET_LOGFILE" != /tmp/nvmf_tgt.log ]]; then
    ln -sfn "$NOF_TARGET_LOGFILE" /tmp/nvmf_tgt.log
fi
echo "SPDK target log: $NOF_TARGET_LOGFILE"

READY_MARKER=/tmp/nof-target-registered
rm -f "$READY_MARKER"
# Persist ownership BEFORE the first PCI write, including partial takeovers.
# stop.sh reads this namespace-UID ledger over the existing host SSH channel.
if [[ "${BDEV_MODE:-null}" == nvme ]]; then
    python3 /home/mooncake/scripts/nof_nvme_cleanup.py record --disks "$selected_disks" --shared-root "$NVME_CLAIM_ROOT" --slot "${STORE_SLOT:-0}"
fi
patched_takeover=/tmp/target_nvme_takeover_patched.sh
if ! bash /home/mooncake/scripts/k8s-patch_target_nvme_takeover.sh \
        "$SPDK/target_nvme_takeover.sh" "$patched_takeover"; then
    release_nvme_claim_lock
    echo 'NoF takeover patch failed; leaving Pod NotReady for diagnosis' >&2
    while :; do sleep 30; done
fi
if ! bash "$patched_takeover" "${args[@]}"; then
    release_nvme_claim_lock
    echo 'NoF takeover failed; leaving Pod NotReady for diagnosis' >&2
    while :; do sleep 30; done
fi
release_nvme_claim_lock
if [[ ! -f "$TARGET_PIDFILE" ]] || ! kill -0 "$(cat "$TARGET_PIDFILE")"; then
    echo 'NoF target PID missing or dead; leaving Pod NotReady' >&2
    while :; do sleep 30; done
fi
target_pid="$(cat "$TARGET_PIDFILE")"
# takeover daemonizes SPDK; explicitly retain its PID for all-thread audits.
python3 "$SCRIPTS_DIR/nof_cpu_isolation.py" track --group "$CPU_GROUP" --pid "$target_pid"

if [[ "${BDEV_MODE:-null}" == null ]]; then
    # Keep NGUID stable across Pod restarts so etcd's namespace identity matches.
    # First start has no namespace 1 yet, so remove_ns returns non-zero; under
    # `set -e` that would kill the script before the target is ever usable.
    "$SPDK/scripts/rpc.py" -s "$RPC_SOCKET" nvmf_subsystem_remove_ns "$NQN" 1 >/dev/null 2>&1 || true
    nguid1="$(python3 -c 'import hashlib,sys; print(hashlib.sha256((sys.argv[1]+"/"+sys.argv[2]).encode()).hexdigest()[:32])' "$LOCAL_TARGET_IP" "$NQN")"
    "$SPDK/scripts/rpc.py" -s "$RPC_SOCKET" nvmf_subsystem_add_ns "$NQN" "$NULL_BDEV_NAME" -n 1 -g "$nguid1"
fi

namespace_capacities="$(python3 - "$SPDK/scripts/rpc.py" "$RPC_SOCKET" "$NQN" "$segment_count" "$NOF_IOBUF_LARGE_BUFSIZE" <<'PY'
import json
import subprocess
import sys

rpc_script, socket, nqn, count, slot_arg = sys.argv[1:]

def rpc(method):
    return json.loads(subprocess.check_output([rpc_script, "-s", socket, method], text=True))

try:
    transports = [t for t in rpc("nvmf_get_transports") if t.get("trtype") == "URMA"]
    if len(transports) != 1:
        raise ValueError("expected exactly one URMA transport")
    slot = int(slot_arg)
    expected = {"max_io_size": 8388608, "effective_max_io_size": slot,
                "iobuf_small_bufsize": 8192, "iobuf_large_bufsize": slot}
    for name, value in expected.items():
        if transports[0].get(name) != value:
            raise ValueError(f"v4 SPDK mismatch: {name}={transports[0].get(name)!r}, expected {value}; rebuild/distribute the new runtime image")
    print(f"Verified v4 URMA iobuf: slot={slot}, configured_max=8388608, effective_max={slot}", file=sys.stderr)
    subsystems = [s for s in rpc("nvmf_get_subsystems") if s.get("nqn") == nqn]
    if len(subsystems) != 1:
        raise ValueError(f"expected one subsystem for {nqn}, found {len(subsystems)}")
    namespaces = subsystems[0]["namespaces"]
    if sorted(ns["nsid"] for ns in namespaces) != list(range(1, int(count) + 1)):
        raise ValueError(f"expected namespace IDs 1..{count}, got {namespaces}")
    bdevs = {b["name"]: b for b in rpc("bdev_get_bdevs")}
    capacities = []
    for ns in sorted(namespaces, key=lambda ns: ns["nsid"]):
        bdev = bdevs[ns["bdev_name"]]
        size, blocks = bdev["block_size"], bdev["num_blocks"]
        if type(size) is not int or type(blocks) is not int or size <= 0 or blocks <= 0:
            raise ValueError(f"invalid bdev geometry for {ns['bdev_name']}")
        capacity = size * blocks
        if capacity >= 1 << 64:
            raise ValueError(f"bdev capacity exceeds uint64 for {ns['bdev_name']}")
        capacities.append((ns["nsid"], capacity))
    # Validate every namespace before allowing any registration.
    for nsid, capacity in capacities:
        print(nsid, capacity)
except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
    sys.exit(f"namespace capacity discovery failed: {exc}")
PY
)"

# nof_register can exit 0 even if the master failed to attach. The deployment
# monitor requires two successful mounts per namespace index in the master log.
while read -r nsid capacity; do
    echo "Registering full namespace: endpoint=$LOCAL_TARGET_IP nsid=$nsid capacity_bytes=$capacity"
    if ! "$BIN/nof_register" "$NQN" "$nsid" "$LOCAL_TARGET_IP" "$TARGET_PORT" URMA \
        "$MASTER_ENDPOINT" "$capacity"; then
        echo "NoF register failed for nsid=$nsid; leaving Pod NotReady" >&2
        while :; do sleep 30; done
    fi
    echo "NoF registration returned: endpoint=$LOCAL_TARGET_IP nsid=$nsid"
done <<< "$namespace_capacities"
echo 'Registration returned; waiting for master mount confirmation in start.sh'

touch "$READY_MARKER"
while kill -0 "$target_pid" 2>/dev/null; do sleep 5; done
rm -f "$READY_MARKER"
echo 'NoF target exited; leaving Pod NotReady for diagnosis' >&2
while :; do sleep 30; done
