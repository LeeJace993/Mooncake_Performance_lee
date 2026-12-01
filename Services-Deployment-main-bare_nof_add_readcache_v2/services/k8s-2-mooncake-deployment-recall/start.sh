#!/usr/bin/env bash
#
# Mooncake Kubernetes startup + health monitor
#
# Usage:
#   chmod +x start.sh
#   ./start.sh
#
# NoF recall service: two target Store Pods on every eligible node.
# Each Store Pod uses its own POD_IP.
#
# The script manages only Store DaemonSets carrying the
# mooncake.openai.com/managed-by=start-mooncake label.
#
# Failure semantics (deployment-tool integration):
#   Stage 1 - local validation, ConfigMap and apply failures exit non-zero;
#             the deployment tool auto-runs stop.sh (namespace cleanup) and
#             the instance can be restarted directly.
#   Stage 2 - cluster-side readiness/health is monitored forever. Transient
#             issues (missing images you fix manually, k8s auto-restarting a
#             pod) are tolerated. Sustained issues switch the instance to
#             DEGRADED and recover automatically once workloads are ready.
#             The script only exits when the deployment tool stops it.
#
# Status heartbeat: workspace/run/deploy.status (STARTING | READY | DEGRADED|reason)
#
set -Eeuo pipefail

# ============================================================
# 1. Configuration
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="${SCRIPT_DIR}/scripts"

export MOONCAKE_NAMESPACE="${MOONCAKE_NAMESPACE:-mooncake-nof-recall}"

# ---------------------------------------------------------------
# 镜像解析（与 k8s-2-mooncake-deployment-rank 同源逻辑）：
#   MOONCAKE_IMAGE 显式给定 → 原样使用
#   TAG=具体tag             → mooncake-runtime-nof-vsegment:$TAG
#   TAG=latest（默认）      → 自动取 node1 镜像目录里最新 tar 的 tag
# ---------------------------------------------------------------
resolve_mooncake_image() {
    local src="${MOONCAKE_IMAGE_SRC:-root@198.51.100.6:/home/yin/downloads/mooncake-runtime-images/}"
    local filter="${MOONCAKE_IMAGE_FILTER:-mooncake-runtime-nof-vsegment}"
    local user_host dir latest base tag
    user_host="${src%%:*}"
    dir="${src#*:}"
    dir="${dir%/}/"
    if ! latest="$(ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR \
            "$user_host" "cd '$dir' 2>/dev/null && ls -t *.tar 2>/dev/null | grep -m1 '$filter'")"; then
        return 1
    fi
    [[ -n "$latest" ]] || return 1
    base="${latest%.tar}"
    tag="${base##*-}"
    echo "mooncake-runtime-nof-vsegment:${tag}"
}

if [[ -z "${MOONCAKE_IMAGE:-}" ]]; then
    if [[ -n "${TAG:-}" && "${TAG}" != "latest" ]]; then
        MOONCAKE_IMAGE="mooncake-runtime-nof-vsegment:${TAG}"
    else
        resolved="$(resolve_mooncake_image || true)"
        if [[ -z "$resolved" ]]; then
            die "MOONCAKE_IMAGE 未设置，且无法从 ${MOONCAKE_IMAGE_SRC:-node1} 自动发现最新镜像（检查 ssh 免密/目录）"
        fi
        MOONCAKE_IMAGE="$resolved"
        echo "[INFO $(date '+%Y-%m-%d %H:%M:%S')] 自动选择最新镜像: ${MOONCAKE_IMAGE}"
    fi
fi
export MOONCAKE_IMAGE
export MOONCAKE_LOG_PATH="${MOONCAKE_LOG_PATH:-/home/user/mooncake-logs/nof-recall}"
export MOONCAKE_SCRIPT_CONFIGMAP="${MOONCAKE_SCRIPT_CONFIGMAP:-mooncake-startup-scripts}"
export BDEV_MODE="${BDEV_MODE:-nvme}"
export urma_dev="${urma_dev:-bond}"
export SSD_COUNT="${SSD_COUNT:-2}"
export TARGET_CPU_MASK="${TARGET_CPU_MASK:-auto}"
export NOF_IOBUF_LARGE_BUFSIZE="${NOF_IOBUF_LARGE_BUFSIZE:-1048576}"
export NOF_RAID_STRIP_KIB="${NOF_RAID_STRIP_KIB:-1024}"
# Target-side read cache. MIB=0 keeps the original SSD path; the Service WebUI
# can override any of these per run. MAX_IO_KIB=0 lets the SPDK wrapper derive
# the request ceiling from the base bdev split boundary (v4 sends 1 MiB READ
# children, which the old 256 KiB default bypassed entirely).
export NOF_READ_CACHE_MIB="${NOF_READ_CACHE_MIB:-0}"
export NOF_READ_CACHE_MAX_IO_KIB="${NOF_READ_CACHE_MAX_IO_KIB:-0}"
export NOF_READ_CACHE_ENABLED="${NOF_READ_CACHE_ENABLED:-1}"
export NOF_READ_CACHE_POPULATE_ON_WRITE="${NOF_READ_CACHE_POPULATE_ON_WRITE:-0}"
export NOF_READ_CACHE_POLICY="${NOF_READ_CACHE_POLICY:-lru}"
export NOF_READ_CACHE_PROTECTED_PCT="${NOF_READ_CACHE_PROTECTED_PCT:-50}"
export NOF_WRITE_ACK_POLICY="${NOF_WRITE_ACK_POLICY:-backend_complete}"
export NOF_DIRTY_MIB="${NOF_DIRTY_MIB:-0}"
export NOF_MAX_PENDING_WRITES="${NOF_MAX_PENDING_WRITES:-1024}"
export NOF_MAX_DIRTY_AGE_US="${NOF_MAX_DIRTY_AGE_US:-1000000}"

# Node preparation runs on the controller, before any SPDK workload is created.
# Computed from the IO pool and paired MP layout below. Explicit legacy
# values remain extra lower bounds, never caps on the automatic budget.
NOF_HUGEPAGES_2MI_GIB="${NOF_HUGEPAGES_2MI_GIB:-auto}"
NOF_NODE_PREP_TIMEOUT="${NOF_NODE_PREP_TIMEOUT:-180}"

# Master remains a Deployment. etcd remains a single-replica StatefulSet.
MOONCAKE_MASTER_REPLICAS="${MOONCAKE_MASTER_REPLICAS:-1}"

# Each Store Pod exports one Null namespace, or its share of the node's SSDs.
STORE_PER_NODE="${STORE_PER_NODE:-2}"
SEGMENTS_PER_NODE=2
DISKS_PER_POD=0

# Store DaemonSet metadata label used for safe scale-down cleanup.
STORE_MANAGED_LABEL_KEY="mooncake.openai.com/managed-by"
STORE_MANAGED_LABEL_VALUE="start-mooncake"
STORE_SLOT_LABEL_KEY="mooncake.openai.com/store-slot"

NAMESPACE_YAML="${SCRIPT_DIR}/00-namespace.yaml"
ETCD_YAML="${SCRIPT_DIR}/01-etcd.yaml"
MASTER_YAML="${SCRIPT_DIR}/02-master.yaml"
STORE_SERVICE_YAML="${SCRIPT_DIR}/03-store-service.yaml"
STORE_TEMPLATE_YAML="${SCRIPT_DIR}/04-store-daemonset.yaml"

# Monitoring configuration
STARTUP_TIMEOUT="${STARTUP_TIMEOUT:-300}"          # 从未就绪持续超此时长 → DEGRADED（启动超时）
MONITOR_TOLERANCE="${MONITOR_TOLERANCE:-120}"      # 曾就绪后异常持续此时长 → DEGRADED
RE_DUMP_INTERVAL="${RE_DUMP_INTERVAL:-300}"        # DEGRADED 期间重复诊断间隔
NOF_MOUNT_WAIT_TIMEOUT="${NOF_MOUNT_WAIT_TIMEOUT:-300}"
STARTING_MONITOR_INTERVAL="${STARTING_MONITOR_INTERVAL:-5}"
RUNNING_MONITOR_INTERVAL="${RUNNING_MONITOR_INTERVAL:-30}"
LOG_LINES="${LOG_LINES:-100}"

ETCD_LABEL="app=mooncake-etcd"
MASTER_LABEL="app=mooncake-master"
STORE_LABEL="app=mooncake-store"
ALL_LABELS="app in (mooncake-etcd,mooncake-master,mooncake-store)"

# ============================================================
# 2. Logging and common helpers
# ============================================================

INFO()  { echo "[INFO $(date '+%Y-%m-%d %H:%M:%S')] $*"; }
WARN()  { echo "[WARN $(date '+%Y-%m-%d %H:%M:%S')] $*" >&2; }
ERROR() { echo "[ERROR $(date '+%Y-%m-%d %H:%M:%S')] $*" >&2; }

die() {
    ERROR "$*"
    exit 1
}

check_command() {
    command -v "$1" >/dev/null 2>&1 || die "找不到命令: $1"
}

validate_positive_integer() {
    local name="$1"
    local value="$2"
    [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "${name} 必须是大于 0 的整数，当前值: ${value}"
}

# readcache / W2 参数在创建任何集群资源之前校验。函数不依赖其它函数或文件，
# 便于测试单独抽取执行。MAX_IO_KIB=0 = 由 SPDK wrapper 按底层拆分边界自动推导。
validate_readcache_parameters() {
    local mib="${NOF_READ_CACHE_MIB:-0}"
    local max_io="${NOF_READ_CACHE_MAX_IO_KIB:-0}"
    local enabled="${NOF_READ_CACHE_ENABLED:-1}"
    local warm="${NOF_READ_CACHE_POPULATE_ON_WRITE:-0}"
    local policy="${NOF_READ_CACHE_POLICY:-lru}"
    local pct="${NOF_READ_CACHE_PROTECTED_PCT:-50}"
    local ack="${NOF_WRITE_ACK_POLICY:-backend_complete}"
    local dirty="${NOF_DIRTY_MIB:-0}"
    local slots="${NOF_MAX_PENDING_WRITES:-1024}"
    local age="${NOF_MAX_DIRTY_AGE_US:-1000000}"
    local bdev="${BDEV_MODE:-nvme}"

    [[ "$mib" =~ ^(0|[1-9][0-9]{0,6})$ ]] && (( mib <= 1048576 )) ||
        die "NOF_READ_CACHE_MIB 必须为 0..1048576"
    [[ "$max_io" =~ ^(0|[1-9][0-9]{0,4})$ ]] &&
        (( max_io == 0 || (max_io >= 4 && max_io <= 65536) )) ||
        die "NOF_READ_CACHE_MAX_IO_KIB 必须为 0（自动）或 4..65536"
    case "$enabled" in
        0|1) ;;
        *) die "NOF_READ_CACHE_ENABLED 必须为 0 或 1" ;;
    esac
    case "$warm" in
        0|1) ;;
        *) die "NOF_READ_CACHE_POPULATE_ON_WRITE 必须为 0 或 1" ;;
    esac
    case "$policy" in
        lru|slru) ;;
        *) die "NOF_READ_CACHE_POLICY 只能为 lru 或 slru" ;;
    esac
    [[ "$pct" =~ ^(0|[1-9][0-9]{0,2})$ ]] && (( pct <= 100 )) ||
        die "NOF_READ_CACHE_PROTECTED_PCT 必须为 0..100"
    [[ "$dirty" =~ ^(0|[1-9][0-9]{0,6})$ ]] && (( dirty <= 1048576 )) ||
        die "NOF_DIRTY_MIB 必须为 0..1048576"
    [[ "$slots" =~ ^[1-9][0-9]{0,6}$ ]] && (( slots <= 1048576 )) ||
        die "NOF_MAX_PENDING_WRITES 必须为 1..1048576"
    [[ "$age" =~ ^[1-9][0-9]{0,9}$ ]] && (( age <= 3600000000 )) ||
        die "NOF_MAX_DIRTY_AGE_US 必须为 1..3600000000"
    case "$ack" in
        backend_complete)
            (( dirty == 0 )) || die "同步写模式不能设置 NOF_DIRTY_MIB" ;;
        volatile_early_ack_wait_read)
            (( mib > 0 && dirty > 0 )) ||
                die "提前确认需要 NOF_READ_CACHE_MIB 与 NOF_DIRTY_MIB 均大于 0" ;;
        *) die "NOF_WRITE_ACK_POLICY 无效" ;;
    esac
    if (( mib > 0 )) && [[ "$bdev" == null ]]; then
        die "readcache 实验需要真实 SSD，不能与 Null bdev 同用"
    fi
}

# 部署状态心跳：STARTING / READY / DEGRADED|<原因>（workspace/run/deploy.status）
write_deploy_status() {
    local state="$1"
    local detail="${2:-}"
    mkdir -p "${SCRIPT_DIR}/run"
    if [[ -n "$detail" ]]; then
        printf '%s|%s\n' "$state" "$detail" > "${SCRIPT_DIR}/run/deploy.status"
    else
        printf '%s\n' "$state" > "${SCRIPT_DIR}/run/deploy.status"
    fi
}

store_ds_name() {
    printf 'mooncake-store-%s' "$1"
}

wait_rollout() {
    local resource="$1"
    local description="$2"

    INFO "等待 ${description} 就绪..."

    if ! kubectl rollout status "${resource}" \
        -n "${MOONCAKE_NAMESPACE}" \
        --timeout="${STARTUP_TIMEOUT}s"; then

        ERROR "${description} 启动失败或等待超时！"
        dump_unhealthy_pods
        kubectl get pods -n "${MOONCAKE_NAMESPACE}" -o wide || true
        WARN "${description} 未就绪，继续后续阶段；由持续监测循环等待自愈/修复"
        return 1
    fi

    INFO "${description} 已全部 Ready！"
}

# ============================================================
# 3. Validate configuration and local files
# ============================================================

validate_positive_integer "SSD_COUNT" "$SSD_COUNT"
validate_positive_integer "NOF_NODE_PREP_TIMEOUT" "$NOF_NODE_PREP_TIMEOUT"
validate_positive_integer "STORE_PER_NODE" "$STORE_PER_NODE"
[[ "$STORE_PER_NODE" == 2 ]] || die "NoF recall 目前要求 STORE_PER_NODE=2"
validate_positive_integer "MOONCAKE_MASTER_REPLICAS" "${MOONCAKE_MASTER_REPLICAS}"
validate_positive_integer "STARTUP_TIMEOUT" "${STARTUP_TIMEOUT}"
validate_positive_integer "STARTING_MONITOR_INTERVAL" "${STARTING_MONITOR_INTERVAL}"
validate_positive_integer "RUNNING_MONITOR_INTERVAL" "${RUNNING_MONITOR_INTERVAL}"
validate_positive_integer "MONITOR_TOLERANCE" "${MONITOR_TOLERANCE}"
validate_positive_integer "RE_DUMP_INTERVAL" "${RE_DUMP_INTERVAL}"
validate_positive_integer "NOF_MOUNT_WAIT_TIMEOUT" "${NOF_MOUNT_WAIT_TIMEOUT}"
[[ "$TARGET_CPU_MASK" == auto || "$TARGET_CPU_MASK" =~ ^0x[0-9a-fA-F]+$ ]] || die "TARGET_CPU_MASK 必须为十六进制 CPU mask"
[[ -f "${SCRIPTS_DIR}/nof_iobuf_profile.py" ]] || die "缺少 IO profile 计算脚本"
profile_vars="$(python3 "${SCRIPTS_DIR}/nof_iobuf_profile.py" \
    --slot "$NOF_IOBUF_LARGE_BUFSIZE" --stripe-kib "$NOF_RAID_STRIP_KIB" \
    --node-floor-gib "$NOF_HUGEPAGES_2MI_GIB" --shell)" || die "IO slot / stripe / 大页参数无效"
eval "$profile_vars"
[[ "$MOONCAKE_MASTER_REPLICAS" == 1 ]] || die "NoF 服务只支持一个 master"
[[ "$MOONCAKE_NAMESPACE" == mooncake-nof-* ]] || die "NoF 服务只能部署到 mooncake-nof-* namespace"
case "$BDEV_MODE" in
    null) ;;
    nvme)
        (( SSD_COUNT % STORE_PER_NODE == 0 )) ||
            die "recall 的 SSD_COUNT 是每节点总盘数，必须能被 STORE_PER_NODE=2 整除"
        DISKS_PER_POD=$((SSD_COUNT / STORE_PER_NODE))
        SEGMENTS_PER_NODE="$STORE_PER_NODE" ;;
    *) die "BDEV_MODE 只能是 null 或 nvme" ;;
esac

[[ "${MOONCAKE_NAMESPACE}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] ||
    die "MOONCAKE_NAMESPACE 不是合法的 Kubernetes Namespace 名称: ${MOONCAKE_NAMESPACE}"

validate_readcache_parameters
[[ "$STORE_PER_NODE" == 2 ]] || die "v2 CPU layout requires STORE_PER_NODE=2 for recall"

for cmd in kubectl envsubst jq awk grep date python3 ssh; do
    check_command "$cmd"
done

REQUIRED_SCRIPTS=(
    "k8s-start-etcd.sh"
    "k8s-mooncake_common.sh"
    "k8s-run_mooncake_store_master_ha.sh"
    "k8s-run_mooncake_nof_target.sh"
    "k8s-patch_target_nvme_takeover.sh"
)

INFO "检查 Mooncake 启动脚本..."
for script in "${REQUIRED_SCRIPTS[@]}"; do
    script_path="${SCRIPTS_DIR}/${script}"
    [[ -f "$script_path" ]] || die "启动脚本不存在: ${script_path}"
    bash -n "$script_path" || die "启动脚本语法检查失败: ${script_path}"
done
[[ -f "${SCRIPTS_DIR}/k8s-select_nvme_disks.py" ]] || die "缺少 NVMe 自动选择脚本"
[[ -f "${SCRIPTS_DIR}/nof_nvme_cleanup.py" ]] || die "缺少 SSD 归还脚本"
[[ -f "${SCRIPTS_DIR}/nof_cpu_isolation.py" ]] || die "缺少 v2 CPU 绑核脚本 nof_cpu_isolation.py，请重新部署 scripts/"
python3 "${SCRIPTS_DIR}/nof_cpu_isolation.py" --help >/dev/null || die "v2 CPU 绑核脚本无法加载"
[[ -f "${SCRIPTS_DIR}/prepare_nof_hugepages.py" ]] || die "缺少节点大页准备脚本"
case "$urma_dev" in
    bond|raw) ;;
    *) die "urma_dev 只能是 bond 或 raw" ;;
esac

for yaml in \
    "$NAMESPACE_YAML" \
    "$ETCD_YAML" \
    "$MASTER_YAML" \
    "$STORE_SERVICE_YAML" \
    "$STORE_TEMPLATE_YAML"
do
    [[ -f "$yaml" ]] || die "YAML 文件不存在: ${yaml}"
done

INFO "Deployment configuration:"
INFO "  Namespace:            ${MOONCAKE_NAMESPACE}"
INFO "  Image:                ${MOONCAKE_IMAGE}"
INFO "  Master replicas:      ${MOONCAKE_MASTER_REPLICAS}"
INFO "  Store Pods per node:  ${STORE_PER_NODE}"
INFO "  NoF namespaces/node: ${SEGMENTS_PER_NODE}"
INFO "  SSD count/node:       ${SSD_COUNT} (NVMe: ${DISKS_PER_POD} per Pod)"
INFO "  Store placement:      every eligible Kubernetes node"
INFO "  Bdev mode:            ${BDEV_MODE}"
INFO "  IO large slot:        ${NOF_IOBUF_LARGE_BUFSIZE} bytes"
INFO "  RAID strip:           ${NOF_RAID_STRIP_KIB} KiB"
INFO "  Read cache:           ${NOF_READ_CACHE_MIB} MiB (max-io ${NOF_READ_CACHE_MAX_IO_KIB} KiB, ${NOF_READ_CACHE_POLICY}/${NOF_READ_CACHE_PROTECTED_PCT}%)"
INFO "  Write policy:         ${NOF_WRITE_ACK_POLICY} (dirty ${NOF_DIRTY_MIB} MiB)"
INFO "  Target hugepages:     ${NOF_TARGET_HUGEPAGES_GIB} GiB / Pod (auto)"
INFO "  Node hugepages floor: ${NOF_HUGEPAGES_2MI_GIB} GiB (auto + explicit floor)"
INFO "  Log path:             ${MOONCAKE_LOG_PATH}"
INFO "  Startup timeout:      ${STARTUP_TIMEOUT}s"

INFO "检查 Kubernetes API..."
kubectl cluster-info >/dev/null 2>&1 || die "无法连接 Kubernetes API Server"
INFO "Kubernetes API Server 连接正常"

if kubectl get namespace "$MOONCAKE_NAMESPACE" >/dev/null 2>&1; then
    owner="$(kubectl get namespace "$MOONCAKE_NAMESPACE" -o json | jq -r '.metadata.labels["mooncake.openai.com/managed-by"] // empty')"
    [[ "$owner" == nof-vsegment-recall ]] || die "Namespace ${MOONCAKE_NAMESPACE} 已存在且不属于此服务"
fi

# ============================================================
# 3b. Pod diagnostics
# ============================================================

dump_pod() {
    local pod="$1"
    local reason="${2:-Unknown}"
    local pod_json

    pod_json="$(kubectl get pod "$pod" -n "${MOONCAKE_NAMESPACE}" -o json 2>/dev/null)" || {
        ERROR "无法获取异常 Pod 信息: ${pod}"
        return 0
    }

    echo
    echo "============================================================"
    ERROR "发现异常 Pod: ${pod} (${reason})"
    echo "============================================================"

    jq -r '
        "Pod       : \(.metadata.name)",
        "Namespace : \(.metadata.namespace)",
        "Node      : \(.spec.nodeName // "-")",
        "Pod IP    : \(.status.podIP // "-")",
        "Phase     : \(.status.phase // "Unknown")",
        "Reason    : \(.status.reason // "-")",
        "Message   : \(.status.message // "-")"
    ' <<< "$pod_json"

    echo
    echo "-------------------- Conditions --------------------"
    jq -r '
        .status.conditions[]? |
        "Type: \(.type)  Status: \(.status)  Reason: \(.reason // "-")  Message: \(.message // "-")"
    ' <<< "$pod_json"

    echo
    echo "-------------------- Container Status --------------------"

    while IFS=$'\t' read -r container state reason message exit_code restart_count ready; do
        [[ -z "$container" ]] && continue
        echo
        echo "Container : ${container}"
        echo "State     : ${state}"
        echo "Reason    : ${reason}"
        echo "Message   : ${message}"
        echo "Exit Code : ${exit_code}"
        echo "Restarts  : ${restart_count}"
        echo "Ready     : ${ready}"

        if [[ "$state" == "Running" || "$state" == "Terminated" ]]; then
            echo "------ 当前容器日志（最近 ${LOG_LINES} 行）------"
            kubectl logs "$pod" -n "${MOONCAKE_NAMESPACE}" -c "$container" \
                --tail="$LOG_LINES" --timestamps=true 2>&1 || true
        fi

        if [[ "$restart_count" =~ ^[0-9]+$ ]] && (( restart_count > 0 )); then
            echo "------ 上一次容器日志（最近 ${LOG_LINES} 行）------"
            kubectl logs "$pod" -n "${MOONCAKE_NAMESPACE}" -c "$container" \
                --previous --tail="$LOG_LINES" --timestamps=true 2>&1 || true
        fi
    done < <(
        jq -r '
            ((.status.initContainerStatuses // []) + (.status.containerStatuses // []))[]
            | [
                .name,
                (if .state.waiting then "Waiting"
                 elif .state.running then "Running"
                 elif .state.terminated then "Terminated"
                 else "Unknown" end),
                (.state.waiting.reason // .state.terminated.reason // "-"),
                (.state.waiting.message // .state.terminated.message // "-"),
                (.state.terminated.exitCode // "-"),
                (.restartCount // 0),
                (.ready // false)
            ] | @tsv
        ' <<< "$pod_json"
    )

    echo
    echo "-------------------- Recent Warning Events --------------------"
    local events_json
    if events_json="$(kubectl get events -n "${MOONCAKE_NAMESPACE}" \
        --field-selector "involvedObject.name=${pod},type=Warning" -o json 2>/dev/null)"; then
        jq -r '
            .items
            | sort_by(.lastTimestamp // .eventTime // .metadata.creationTimestamp)
            | .[-10:]
            | .[]
            | "[\(.reason // "Warning")] \(.message // "-")"
        ' <<< "$events_json"
    else
        WARN "无法获取该 Pod 的 Warning Events"
    fi

    echo "============================================================"
    ERROR "Pod 异常诊断完成: ${pod}"
    echo "============================================================"
}

# 对全部非就绪 Pod 逐个输出详细诊断（conditions / 容器日志 / 上次日志 / events）
dump_unhealthy_pods() {
    local pods_json
    if ! pods_json="$(kubectl get pods -n "${MOONCAKE_NAMESPACE}" -o json 2>/dev/null)"; then
        WARN "无法获取 Pod 列表，跳过诊断"
        return 0
    fi

    local names
    names="$(jq -r '
        .items[]
        | select(.status.phase != "Running"
          or ([.status.conditions[]? | select(.type == "Ready" and .status == "True")] | length == 0))
        | .metadata.name
    ' <<< "$pods_json")"

    if [[ -z "$names" ]]; then
        INFO "没有发现未就绪的 Pod"
        return 0
    fi

    local pod
    while IFS= read -r pod; do
        [[ -z "$pod" ]] && continue
        dump_pod "$pod" "未就绪"
    done <<< "$names"
}

# ============================================================
# 4. Apply Namespace and startup-script ConfigMap
# ============================================================

INFO "创建/更新 Namespace..."
envsubst '${MOONCAKE_NAMESPACE} ${BDEV_MODE} ${SSD_COUNT}' < "$NAMESPACE_YAML" | kubectl apply -f -
MOONCAKE_NAMESPACE_UID="$(kubectl get namespace "$MOONCAKE_NAMESPACE" -o jsonpath='{.metadata.uid}')" || die "无法读取 Namespace UID"
[[ -n "$MOONCAKE_NAMESPACE_UID" ]] || die "Namespace UID 为空"
export MOONCAKE_NAMESPACE_UID
other_ns_json="$(kubectl get namespace mooncake-nof-rank -o json --ignore-not-found)" ||
    die "无法确认 rank namespace 状态"
if [[ -n "$other_ns_json" ]]; then
    other_mode="$(jq -r '.metadata.labels["mooncake.openai.com/bdev-mode"] // empty' <<< "$other_ns_json")"
    case "$BDEV_MODE:$other_mode" in
        null:null) ;;
        nvme:nvme)
            other_allocator="$(jq -r '.metadata.labels["mooncake.openai.com/nvme-allocation"] // empty' <<< "$other_ns_json")"
            other_ssds="$(jq -r '.metadata.labels["mooncake.openai.com/ssd-count"] // empty' <<< "$other_ns_json")"
            [[ "$other_allocator" == shared-ledger-v1 && "$other_ssds" =~ ^[1-9][0-9]*$ ]] ||
                die "peer NVMe service has no compatible allocation ledger; stop the old deployment first"
            # SSD_COUNT remains user-configured for each service. The shared
            # selector enforces actual free disks on each node, not a fixed total.
            ;;
        *) die "rank/recall bdev modes must match for parallel deployment" ;;
    esac
fi

INFO "自动准备 URMA 节点的 2 MiB 大页（每节点至少 ${NOF_HUGEPAGES_2MI_GIB} GiB）..."
write_deploy_status "STARTING" "节点大页准备"
node_prepare_args=(--gib "$NOF_HUGEPAGES_2MI_GIB" --timeout "$NOF_NODE_PREP_TIMEOUT"
                   --target-namespace "$MOONCAKE_NAMESPACE" --target-count "$STORE_PER_NODE"
                   --target-gib "$NOF_TARGET_HUGEPAGES_GIB")
[[ "$BDEV_MODE" != nvme ]] || node_prepare_args+=(--vfio)
python3 "${SCRIPTS_DIR}/prepare_nof_hugepages.py" "${node_prepare_args[@]}"

# Remove the writer Deployment created by older versions of this service.
# Benchmark clients now belong to Mooncake-Performance's own namespace.
kubectl delete deployment mooncake-kvtest-writer -n "$MOONCAKE_NAMESPACE" \
    --ignore-not-found=true --wait=false

INFO "更新 Mooncake 启动脚本 ConfigMap..."
# Stage only scripts used by etcd, master and the NoF target.
CONFIGMAP_STAGE="$(mktemp -d)"
trap '[[ -n "${CONFIGMAP_STAGE:-}" ]] && rm -rf "$CONFIGMAP_STAGE"' EXIT
for script in "${REQUIRED_SCRIPTS[@]}"; do
    cp "${SCRIPTS_DIR}/${script}" "$CONFIGMAP_STAGE/"
done
cp "${SCRIPTS_DIR}/nof_iobuf_profile.py" "$CONFIGMAP_STAGE/"
cp "${SCRIPTS_DIR}/k8s-select_nvme_disks.py" "$CONFIGMAP_STAGE/"
cp "${SCRIPTS_DIR}/nof_nvme_cleanup.py" "$CONFIGMAP_STAGE/"
cp "${SCRIPTS_DIR}/nof_cpu_isolation.py" "$CONFIGMAP_STAGE/"

kubectl create configmap "${MOONCAKE_SCRIPT_CONFIGMAP}" \
    -n "${MOONCAKE_NAMESPACE}" \
    --from-file="${CONFIGMAP_STAGE}" \
    --dry-run=client -o yaml | kubectl apply -f -
rm -rf "$CONFIGMAP_STAGE"
CONFIGMAP_STAGE=""

kubectl get configmap "${MOONCAKE_SCRIPT_CONFIGMAP}" \
    -n "${MOONCAKE_NAMESPACE}" >/dev/null 2>&1 ||
    die "启动脚本 ConfigMap 创建失败"

# ============================================================
# 5. Apply etcd and Master sequentially
# ============================================================

# ============================================================================
# Stage 1: Etcd
# ============================================================================

INFO "部署 Etcd..."
envsubst '${MOONCAKE_NAMESPACE} ${MOONCAKE_IMAGE} ${MOONCAKE_LOG_PATH} ${MOONCAKE_SCRIPT_CONFIGMAP}' \
    < "$ETCD_YAML" | kubectl apply -f -

wait_rollout \
    "statefulset/mooncake-etcd" \
    "Etcd" || WARN "Etcd 未就绪，继续后续阶段；由持续监测循环等待自愈/修复"


# ============================================================================
# Stage 2: Master
# ============================================================================

INFO "部署 Master..."
envsubst '${MOONCAKE_NAMESPACE} ${MOONCAKE_IMAGE} ${MOONCAKE_LOG_PATH} ${MOONCAKE_MASTER_REPLICAS} ${MOONCAKE_SCRIPT_CONFIGMAP} ${urma_dev}' \
    < "$MASTER_YAML" | kubectl apply -f -

wait_rollout \
    "deployment/mooncake-master" \
    "Master" || WARN "Master 未就绪，继续后续阶段；由持续监测循环等待自愈/修复"

# ============================================================
# 6. Apply Store Headless Service
# ============================================================

INFO "部署 Store Headless Service..."
envsubst '${MOONCAKE_NAMESPACE}' < "$STORE_SERVICE_YAML" | kubectl apply -f -

# ============================================================
# 7. Generate and apply Store DaemonSets
# ============================================================

apply_store_daemonsets() {
    local rendered slot ds_name
    for ((slot = 0; slot < STORE_PER_NODE; slot++)); do
        ds_name="$(store_ds_name "$slot")"
        rendered="$(mktemp)"
        STORE_DAEMONSET_NAME="$ds_name" \
        STORE_SLOT="$slot" \
        DISKS_PER_POD="$DISKS_PER_POD" \
        STORE_MANAGED_LABEL_KEY="${STORE_MANAGED_LABEL_KEY}" \
        STORE_MANAGED_LABEL_VALUE="${STORE_MANAGED_LABEL_VALUE}" \
        STORE_SLOT_LABEL_KEY="${STORE_SLOT_LABEL_KEY}" \
        envsubst \
            '${MOONCAKE_NAMESPACE_UID} ${MOONCAKE_NAMESPACE} ${MOONCAKE_IMAGE} ${MOONCAKE_LOG_PATH} ${STORE_DAEMONSET_NAME} ${STORE_SLOT} ${STORE_MANAGED_LABEL_KEY} ${STORE_MANAGED_LABEL_VALUE} ${STORE_SLOT_LABEL_KEY} ${MOONCAKE_SCRIPT_CONFIGMAP} ${BDEV_MODE} ${SSD_COUNT} ${DISKS_PER_POD} ${TARGET_CPU_MASK} ${NOF_IOBUF_LARGE_BUFSIZE} ${NOF_RAID_STRIP_KIB} ${NOF_TARGET_HUGEPAGES_GIB} ${urma_dev} ${NOF_READ_CACHE_MIB} ${NOF_READ_CACHE_MAX_IO_KIB} ${NOF_READ_CACHE_ENABLED} ${NOF_READ_CACHE_POPULATE_ON_WRITE} ${NOF_READ_CACHE_POLICY} ${NOF_READ_CACHE_PROTECTED_PCT} ${NOF_WRITE_ACK_POLICY} ${NOF_DIRTY_MIB} ${NOF_MAX_PENDING_WRITES} ${NOF_MAX_DIRTY_AGE_US}' \
            < "$STORE_TEMPLATE_YAML" > "$rendered"
        INFO "部署 Store DaemonSet ${ds_name}（每个可调度节点一个 Pod）..."
        if ! kubectl apply -f "$rendered"; then
            rm -f "$rendered"
            die "Store DaemonSet 部署失败: ${ds_name}"
        fi
        rm -f "$rendered"
        # NVMe 盘由先启动的 slot 接管后，后续 slot 才选剩余空闲盘。
        if [[ "$BDEV_MODE" == nvme && "$slot" -lt $((STORE_PER_NODE - 1)) ]]; then
            wait_rollout "daemonset/${ds_name}" "Store slot ${slot}" ||
                die "Store slot ${slot} 未就绪，停止分配后续 SSD"
        fi
    done
}

# Delete only Store DaemonSets previously created/managed by this script.
# Unrelated DaemonSets are never touched.
cleanup_excess_store_daemonsets() {
    local ds_name
    local ds_json
    local slot

    INFO "清理多余的旧 Store Slot..."

    ds_json="$(kubectl get daemonsets -n "${MOONCAKE_NAMESPACE}" \
        -l "${STORE_MANAGED_LABEL_KEY}=${STORE_MANAGED_LABEL_VALUE}" \
        -o json)" || die "无法查询受脚本管理的 Store DaemonSet"

    while IFS= read -r ds_name; do
        [[ -z "$ds_name" ]] && continue

        if [[ "$ds_name" =~ ^mooncake-store-([0-9]+)$ ]]; then
            slot="${BASH_REMATCH[1]}"
            if (( slot >= STORE_PER_NODE )); then
                WARN "删除多余 Store DaemonSet: ${ds_name}"
                kubectl delete daemonset "$ds_name" \
                    -n "${MOONCAKE_NAMESPACE}" --wait=false
            fi
        fi
    done < <(jq -r '.items[].metadata.name' <<< "$ds_json")
}

apply_store_daemonsets
cleanup_excess_store_daemonsets

# Each Store DaemonSet runs once per eligible node. Count all scheduled Pods,
# then multiply by the namespaces exported by one Pod (1 Null or N/2 NVMe).
expected_nof_mounts() {
    local slot ds_json desired total=0 per_pod=1
    for ((slot = 0; slot < STORE_PER_NODE; slot++)); do
        ds_json="$(kubectl get daemonset "$(store_ds_name "$slot")" \
            -n "$MOONCAKE_NAMESPACE" -o json 2>/dev/null)" || return 2
        desired="$(jq -er '(.status.desiredNumberScheduled // 0) | select(. > 0)' \
            <<< "$ds_json")" || return 1
        total=$((total + desired * per_pod))
    done
    printf '%s\n' "$total"
}

# A successful registration is logged once per namespace by the master RPC.
nof_mounts_present() {
    local logs="$1"
    local expected="$2"
    local count
    count="$(grep -Fc 'MountNoFSegment_slow rc[0]' <<< "$logs" || true)"
    (( count >= expected ))
}

INFO "等待 master 确认 NoF 挂载..."
mount_deadline=$(( $(date +%s) + NOF_MOUNT_WAIT_TIMEOUT ))
mount_seen=false
while (( $(date +%s) < mount_deadline )); do
    master_pod="$(kubectl get pods -n "$MOONCAKE_NAMESPACE" -l "$MASTER_LABEL" \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
    if [[ -n "$master_pod" ]] && expected_mounts="$(expected_nof_mounts)"; then
        # Judgment lives only in the master glog file (never stdout): read it via kubectl exec.
        master_logs="$(kubectl exec "$master_pod" -n "$MOONCAKE_NAMESPACE" -c master -- \
            grep -hF 'MountNoFSegment_slow rc[0]' /var/log/mooncake/master/mooncake_master.INFO 2>/dev/null || true)"
        if nof_mounts_present "$master_logs" "$expected_mounts"; then
            mount_seen=true
            break
        fi
    fi
    sleep 5
done
if [[ "$mount_seen" == true ]]; then
    INFO "master 已确认至少 ${expected_mounts} 个 NoF namespace 挂载（当前 Store Pod 数）"
else
    WARN "${NOF_MOUNT_WAIT_TIMEOUT}s 内未确认 NoF 挂载；状态监测会保持 DEGRADED 直到挂载成功"
fi

INFO "所有 Kubernetes 资源已提交，当前 Pod 列表："
kubectl get pods -n "${MOONCAKE_NAMESPACE}" -l "${ALL_LABELS}" -o wide ||
    WARN "暂时无法获取 Pod 列表"

# ============================================================
# 9. Workload controller readiness
# ============================================================

check_statefulset_ready() {
    local name="$1"
    local json
    json="$(kubectl get statefulset "$name" -n "${MOONCAKE_NAMESPACE}" -o json 2>/dev/null)" || return 2

    jq -e '
        (.metadata.generation // 0) as $generation
        | (.status.observedGeneration // 0) as $observed
        | (.spec.replicas // 1) as $desired
        | (.status.readyReplicas // 0) as $ready
        | (.status.updatedReplicas // 0) as $updated
        | ($desired > 0 and $ready == $desired and $updated == $desired and $observed >= $generation)
    ' <<< "$json" >/dev/null
}

check_deployment_ready() {
    local name="$1"
    local json
    json="$(kubectl get deployment "$name" -n "${MOONCAKE_NAMESPACE}" -o json 2>/dev/null)" || return 2

    jq -e '
        (.metadata.generation // 0) as $generation
        | (.status.observedGeneration // 0) as $observed
        | (.spec.replicas // 1) as $desired
        | (.status.readyReplicas // 0) as $ready
        | (.status.updatedReplicas // 0) as $updated
        | ($desired > 0 and $ready == $desired and $updated == $desired and $observed >= $generation)
    ' <<< "$json" >/dev/null
}

check_daemonset_ready() {
    local name="$1"
    local json
    json="$(kubectl get daemonset "$name" -n "${MOONCAKE_NAMESPACE}" -o json 2>/dev/null)" || return 2

    jq -e '
        (.metadata.generation // 0) as $generation
        | (.status.observedGeneration // 0) as $observed
        | (.status.desiredNumberScheduled // 0) as $desired
        | (.status.numberReady // 0) as $ready
        | (.status.updatedNumberScheduled // 0) as $updated
        | (.status.numberMisscheduled // 0) as $misscheduled
        | ($desired > 0 and $ready == $desired and $updated == $desired
           and $misscheduled == 0 and $observed >= $generation)
    ' <<< "$json" >/dev/null
}

# Return codes:
#   0 = all controllers ready
#   1 = controller exists but is not ready / expected controller absent
#   2 = Kubernetes API query failure
check_controllers() {
    local slot
    local ds_name

    check_statefulset_ready "mooncake-etcd" || {
        local rc=$?
        return "$rc"
    }

    check_deployment_ready "mooncake-master" || {
        local rc=$?
        return "$rc"
    }

    for ((slot = 0; slot < STORE_PER_NODE; slot++)); do
        ds_name="$(store_ds_name "$slot")"
        check_daemonset_ready "$ds_name" || {
            local rc=$?
            return "$rc"
        }
    done

    check_nof_mount || {
        local rc=$?
        return "$rc"
    }

    return 0
}

MOUNT_CONFIRMED_POD=""
MOUNT_CONFIRMED_RESTART=""
MOUNT_CONFIRMED_EXPECTED=""
check_nof_mount() {
    local pods pod restart logs expected_mounts
    expected_mounts="$(expected_nof_mounts)" || return $?
    pods="$(kubectl get pods -n "$MOONCAKE_NAMESPACE" -l "$MASTER_LABEL" -o json 2>/dev/null)" || return 2
    pod="$(jq -r '.items[0].metadata.name // empty' <<< "$pods")"
    restart="$(jq -r '.items[0].status.containerStatuses[0].restartCount // 0' <<< "$pods")"
    [[ -n "$pod" ]] || return 1
    if [[ "$MOUNT_CONFIRMED_POD" == "$pod" && "$MOUNT_CONFIRMED_RESTART" == "$restart" &&
          "$MOUNT_CONFIRMED_EXPECTED" == "$expected_mounts" ]]; then
        return 0
    fi
    logs="$(kubectl exec "$pod" -n "$MOONCAKE_NAMESPACE" -c master -- \
        grep -hF 'MountNoFSegment_slow rc[0]' /var/log/mooncake/master/mooncake_master.INFO 2>/dev/null)" || return 2
    if nof_mounts_present "$logs" "$expected_mounts"; then
        MOUNT_CONFIRMED_POD="$pod"
        MOUNT_CONFIRMED_RESTART="$restart"
        MOUNT_CONFIRMED_EXPECTED="$expected_mounts"
        return 0
    fi
    return 1
}

# ============================================================
# 10. Pod readiness and status summary
# ============================================================

get_mooncake_pods_json() {
    kubectl get pods -n "${MOONCAKE_NAMESPACE}" -l "${ALL_LABELS}" -o json
}

pods_ready() {
    local json
    json="$(get_mooncake_pods_json 2>/dev/null)" || return 1

    jq -e '
        (.items | length) > 0
        and all(.items[];
            .status.phase == "Running"
            and any(.status.conditions[]?; .type == "Ready" and .status == "True")
        )
    ' <<< "$json" >/dev/null
}

print_workload_summary() {
    local slot
    local ds_name
    local json

    echo
    echo "============================================================"
    INFO "Mooncake 工作负载状态汇总"
    echo "============================================================"

    INFO "[etcd] StatefulSet"
    kubectl get statefulset mooncake-etcd -n "${MOONCAKE_NAMESPACE}" -o wide 2>/dev/null ||
        WARN "无法获取 etcd StatefulSet 状态"

    INFO "[Master] Deployment"
    kubectl get deployment mooncake-master -n "${MOONCAKE_NAMESPACE}" -o wide 2>/dev/null ||
        WARN "无法获取 Master Deployment 状态"

    INFO "[Master] Headless Service endpoints"
    kubectl get endpointslice -n "${MOONCAKE_NAMESPACE}" \
        -l kubernetes.io/service-name=mooncake-master -o wide 2>/dev/null ||
        WARN "无法获取 Master EndpointSlice"

    INFO "[Store] DaemonSets (STORE_PER_NODE=${STORE_PER_NODE}, all eligible nodes)"
    for ((slot = 0; slot < STORE_PER_NODE; slot++)); do
        ds_name="$(store_ds_name "$slot")"
        kubectl get daemonset "$ds_name" -n "${MOONCAKE_NAMESPACE}" -o wide 2>/dev/null ||
            WARN "无法获取 Store DaemonSet: ${ds_name}"
    done

    INFO "[NoF] master 挂载确认: ${MOUNT_CONFIRMED_POD:-未确认}"

    INFO "[Store] Headless Service endpoints"
    kubectl get endpointslice -n "${MOONCAKE_NAMESPACE}" \
        -l kubernetes.io/service-name=mooncake-store -o wide 2>/dev/null ||
        WARN "无法获取 Store EndpointSlice"

    echo
    INFO "Mooncake Pod 列表:"
    kubectl get pods -n "${MOONCAKE_NAMESPACE}" -l "${ALL_LABELS}" -o wide ||
        WARN "无法获取 Mooncake Pod 列表"

    echo "============================================================"
}

# ============================================================
# 11. Continuous monitoring (STARTING → READY ⇄ DEGRADED)
# ============================================================
#
# DEGRADED 不是终点：脚本继续监测。工作负载恢复全部就绪后自动回到 READY。
# 仅在部署工具停止实例（SIGTERM）或阶段 1 快速失败时退出。

INFO "开始持续监测 Mooncake 工作负载..."
INFO "启动就绪门槛: ${STARTUP_TIMEOUT}s，运行期异常容忍窗: ${MONITOR_TOLERANCE}s"

write_deploy_status "STARTING"

MONITOR_STATE="STARTING"   # STARTING | READY | DEGRADED
UNHEALTHY_SINCE=0
LAST_DUMP_TS=0
API_ERROR_REPORTED=0

trap 'echo; INFO "收到终止信号，退出监测"; exit 143' TERM INT

# 首个异常原因（坏 Pod 优先，其次 Controller / 未就绪）
first_unhealthy_reason() {
    local pods_json="$1"
    local controller_status="$2"
    local bad

    bad="$(
        jq -r '
            .items[]
            | select(.status.phase != "Running"
              or ([.status.conditions[]? | select(.type == "Ready" and .status == "True")] | length == 0))
            | [
                .metadata.name,
                (if .status.phase == "Failed" or .status.phase == "Unknown"
                 then .status.phase
                 else ([.status.containerStatuses[]?, .status.initContainerStatuses[]?]
                       | map(.state.waiting.reason // .state.terminated.reason // empty)
                       | map(select(. != null and . != "")) | .[0] // "NotReady")
                 end)
              ] | @tsv
        ' <<< "$pods_json" | head -n 1
    )"

    if [[ -n "$bad" ]]; then
        printf '%s' "${bad//$'\t'/: }"
        return 0
    fi
    if (( controller_status == 1 )); then
        printf '%s' "Controller 未达到期望状态"
        return 0
    fi
    printf '%s' "Pod 未就绪"
}

while true; do
    NOW="$(date +%s)"

    if ! pod_json="$(get_mooncake_pods_json 2>/dev/null)"; then
        if (( API_ERROR_REPORTED == 0 )); then
            WARN "暂时无法连接 Kubernetes API，正在重试..."
            API_ERROR_REPORTED=1
        fi
        sleep "$RUNNING_MONITOR_INTERVAL" & wait $!
        continue
    fi
    API_ERROR_REPORTED=0

    pod_count="$(jq '.items | length' <<< "$pod_json")"

    controller_status=0
    check_controllers || controller_status=$?

    all_ready=false
    if (( pod_count > 0 )) && (( controller_status == 0 )) &&
       jq -e '
           all(.items[];
             .status.phase == "Running"
             and any(.status.conditions[]?; .type == "Ready" and .status == "True"))
       ' <<< "$pod_json" >/dev/null; then
        all_ready=true
    fi

    if [[ "$all_ready" == "true" ]]; then
        if [[ "$MONITOR_STATE" != "READY" ]]; then
            if [[ "$MONITOR_STATE" == "DEGRADED" ]]; then
                INFO "工作负载已恢复全部就绪，DEGRADED -> READY"
            else
                INFO "Mooncake 所有 Pod 和 Controller 已就绪！"
                print_workload_summary
            fi
            write_deploy_status "READY"
            MONITOR_STATE="READY"
        fi
        UNHEALTHY_SINCE=0
        LAST_DUMP_TS=0
        sleep "$RUNNING_MONITOR_INTERVAL" & wait $!
        continue
    fi

    # ---- 未全部就绪：容忍窗内只观察，超过阈值转 DEGRADED ----
    if (( UNHEALTHY_SINCE == 0 )); then
        UNHEALTHY_SINCE="$NOW"
    fi
    UNHEALTHY_FOR=$(( NOW - UNHEALTHY_SINCE ))

    if [[ "$MONITOR_STATE" == "STARTING" ]]; then
        THRESHOLD="$STARTUP_TIMEOUT"
    else
        THRESHOLD="$MONITOR_TOLERANCE"
    fi

    if [[ "$MONITOR_STATE" != "DEGRADED" ]] && (( UNHEALTHY_FOR >= THRESHOLD )); then
        REASON="$(first_unhealthy_reason "$pod_json" "$controller_status")"
        if (( pod_count == 0 )); then
            REASON="没有发现任何 Mooncake Pod"
        elif [[ "$MONITOR_STATE" == "STARTING" ]]; then
            REASON="启动超时（${UNHEALTHY_FOR}s）：${REASON}"
        fi
        ERROR "持续异常 ${UNHEALTHY_FOR}s：${REASON}"
        INFO "转入 DEGRADED 持续监测（工作负载恢复后自动回到 READY；如需清场请通过部署工具「停止」实例）"
        dump_unhealthy_pods
        print_workload_summary
        write_deploy_status "DEGRADED" "$REASON"
        MONITOR_STATE="DEGRADED"
        LAST_DUMP_TS="$NOW"
    elif [[ "$MONITOR_STATE" == "DEGRADED" ]] && (( NOW - LAST_DUMP_TS >= RE_DUMP_INTERVAL )); then
        INFO "DEGRADED 持续监测中（已 ${UNHEALTHY_FOR}s），刷新诊断..."
        dump_unhealthy_pods
        LAST_DUMP_TS="$NOW"
    elif [[ "$MONITOR_STATE" == "READY" ]]; then
        INFO "检测到 Pod/Controller 未就绪（持续 ${UNHEALTHY_FOR}s，容忍窗 ${THRESHOLD}s）"
    else
        INFO "等待工作负载就绪... (${UNHEALTHY_FOR}/${THRESHOLD}s)"
    fi

    if [[ "$MONITOR_STATE" == "STARTING" ]]; then
        sleep "$STARTING_MONITOR_INTERVAL" & wait $!
    else
        sleep "$RUNNING_MONITOR_INTERVAL" & wait $!
    fi
done
