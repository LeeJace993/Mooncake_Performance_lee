#!/bin/bash

# ============================================================================
# 公共基础配置
# ============================================================================

MOONCAKE_NAMESPACE="${MOONCAKE_NAMESPACE:-mooncake}"

ETCD_HOST="mooncake-etcd.${MOONCAKE_NAMESPACE}.svc.cluster.local"
ETCD_PORT="17779"
ETCD_ENDPOINT="${ETCD_HOST}:${ETCD_PORT}"

# ============================================================================
# 1. 从 Pod 可见的 ACTIVE 行获取 URMA 设备及其 EID index
# ============================================================================

export_urma_device() {
    local devices candidates selected pattern eid_index
    case "${urma_dev:-bond}" in
        bond) pattern='^bonding_dev_[0-9]+$' ;;
        raw) pattern='^udma[A-Za-z0-9_.-]+$' ;;
        *) echo "[ERROR] urma_dev must be bond or raw" >&2; return 1 ;;
    esac
    command -v urma_admin >/dev/null 2>&1 || {
        echo "[ERROR] urma_admin command not found" >&2
        return 1
    }
    devices="$(urma_admin show --all)" || return 1
    # Only accept devices that are both ACTIVE and carry a valid EID.
    # Full row (6 fields):  0  bonding_dev_1  UB  eid0 4245:...:0f00:0000  ACTIVE
    # Empty-EID row (4 fields):  1  bonding_dev_5  UB  ACTIVE
    # Empty-EID devices are reported ACTIVE but cannot build a URMA context,
    # so they must not be selected even if they sort first.
    candidates="$(awk -v pattern="$pattern" '
        NF == 6 && $1 ~ /^[0-9]+$/ && $2 ~ pattern && $4 ~ /^eid[0-9]+$/ &&
        $6 == "ACTIVE" && $5 ~ /:/ {print $2, substr($4, 4) + 0}' \
        <<< "$devices" | sort -k1,1V -k2,2n -u)" || return 1
    if [[ -z "$candidates" ]]; then
        # Fallback diagnostics: show what was seen so the failure is debuggable.
        local raw_count active_no_eid down_count
        raw_count=$(awk -v pattern="$pattern" '$1 ~ /^[0-9]+$/ && $2 ~ pattern' <<< "$devices" | wc -l)
        active_no_eid=$(awk -v pattern="$pattern" \
            'NF == 4 && $1 ~ /^[0-9]+$/ && $2 ~ pattern && $4 == "ACTIVE"' <<< "$devices" | wc -l)
        down_count=$(awk -v pattern="$pattern" \
            '$1 ~ /^[0-9]+$/ && $2 ~ pattern && $NF == "DOWN"' <<< "$devices" | wc -l)
        echo "[ERROR] urma_admin show --all returned ${raw_count} ${urma_dev:-bond} device(s) \
(${down_count} DOWN, ${active_no_eid} ACTIVE without EID); none selectable" >&2
        return 1
    fi
    selected="${URMA_DEVICE:-auto}"
    if [[ "$selected" == auto ]]; then
        selected="${candidates%% *}"
    elif ! awk -v device="$selected" '$1 == device {found=1} END {exit !found}' <<< "$candidates"; then
        echo "[ERROR] URMA_DEVICE=$selected is not a reported ${urma_dev:-bond} device" >&2
        return 1
    fi
    eid_index="$(awk -v device="$selected" '$1 == device {print $2; exit}' <<< "$candidates")"
    export URMA_DEVICE="$selected" MC_EID_INDEX="$eid_index"
    export MC_YLT_URMA_DEVICE="$selected" MC_YLT_URMA_EID_INDEX="$eid_index"
    echo "[INFO] urma_dev=${urma_dev:-bond}, URMA_DEVICE=$URMA_DEVICE, EID_INDEX=$MC_EID_INDEX (urma_admin show --all)" >&2
}

# NoF transport settings share the selected device. Keep this in the original
# common script; master and target do not need a separate selector or Python.
export_nof_urma_env() {
    : "${URMA_DEVICE:?select an URMA device first}"
    : "${MC_EID_INDEX:?select an URMA EID first}"
    local enabled=off balance=0
    unset MC_URMA_SET_BONDING_MODE MC_URMA_BONDING_BALANCE MC_URMA_ACTIVE_PORT
    case "${urma_dev:-bond}" in
        bond) enabled=on; balance=1; export MC_URMA_SET_BONDING_MODE=on ;;
        raw) unset MC_UB_NUMA_NODES ;;
        *) echo "[ERROR] urma_dev must be bond or raw" >&2; return 1 ;;
    esac
    export MC_YLT_URMA_DEVICE="$URMA_DEVICE" MC_YLT_URMA_EID_INDEX="$MC_EID_INDEX"
    export MC_URMA_BONDING_MULTIPATH_ENABLE="$enabled"
    export MC_UB_NUMA_AFFINITY_ENABLE="$enabled" MC_UB_ELECTRICAL_NETWORK_ENABLE=false
    export SPDK_URMA_DEV_NAME="$URMA_DEVICE" SPDK_URMA_EID_INDEX="$MC_EID_INDEX"
    export MC_URMA_TRANS_MODE=RM SPDK_URMA_TRANS_MODE=RM
    # Rebuilt SPDK enables JFS multipath for BALANCE+PORT, matching Mooncake.
    # The separate MULTIPATH option selects IODIE; keep it off for PORT.
    export SPDK_URMA_BONDING_BALANCE="$balance" SPDK_URMA_BONDING_MULTIPATH_ENABLE=0
    export SPDK_URMA_NUMA_AFFINITY_ENABLE="$balance" SPDK_URMA_ACTIVE_PORT=-1
    export SPDK_URMA_ELECTRICAL_NETWORK_ENABLE=false
}

# ============================================================================
# 2. etcd DNS 解析、TCP 连通性与健康状态检查
# ============================================================================

check_etcd_health() {

    # 检查 etcd 配置
    if [[ -z "${ETCD_HOST}" || -z "${ETCD_PORT}" ]]; then
        echo "[ERROR] etcd endpoint configuration is empty"
        return 1
    fi

    for cmd in getent etcdctl timeout; do
        if ! command -v "${cmd}" >/dev/null 2>&1; then
            echo "[ERROR] Required command not found: ${cmd}"
            return 1
        fi
    done

    ETCD_MAX_WAIT=120
    ETCD_RETRY_INTERVAL=2
    ETCD_ELAPSED=0
    ETCD_READY=false

    echo "[INFO] Waiting for etcd to become healthy..."

    while (( ETCD_ELAPSED < ETCD_MAX_WAIT )); do

        echo
        echo "[INFO] etcd check (${ETCD_ELAPSED}/${ETCD_MAX_WAIT}s)"

        # ------------------------------------------------------------------------
        # 1. DNS 解析
        # ------------------------------------------------------------------------
        echo "[INFO] [DNS] Resolving ${ETCD_HOST} ..."

        if ETCD_DNS_OUTPUT=$(timeout 3 getent ahostsv4 "${ETCD_HOST}" 2>&1); then
            ETCD_DNS_STATUS=0
        else
            ETCD_DNS_STATUS=$?
        fi

        if [[ ${ETCD_DNS_STATUS} -eq 124 ]]; then
            ETCD_RESOLVED_IP=""
            echo "[ERROR] [DNS] Resolution timed out after 3 seconds: ${ETCD_HOST}"
        elif [[ ${ETCD_DNS_STATUS} -ne 0 ]]; then
            ETCD_RESOLVED_IP=""
            echo "[ERROR] [DNS] Resolution failed: ${ETCD_HOST}"
            echo "[ERROR] [DNS] ${ETCD_DNS_OUTPUT}"
        else
            ETCD_RESOLVED_IP=$(awk 'NR==1 {print $1}' <<< "${ETCD_DNS_OUTPUT}")
            echo "[INFO] [DNS] ${ETCD_HOST} -> ${ETCD_RESOLVED_IP}"
        fi

        if [[ -z "${ETCD_RESOLVED_IP}" ]]; then
            echo "[ERROR] [DNS] Failed to resolve: ${ETCD_HOST}"
            echo "[ERROR] [DNS] Please check CoreDNS and Kubernetes DNS configuration"
        else
            echo "[INFO] [DNS] ${ETCD_HOST} -> ${ETCD_RESOLVED_IP}"

            # --------------------------------------------------------------------
            # 2. TCP 连通性
            # --------------------------------------------------------------------
            if timeout 2 bash -c "</dev/tcp/${ETCD_HOST}/${ETCD_PORT}" \
                >/dev/null 2>&1; then

                echo "[INFO] [TCP] Connection successful: ${ETCD_RESOLVED_IP}:${ETCD_PORT}"

                # ----------------------------------------------------------------
                # 3. etcd 应用层健康检查
                # ----------------------------------------------------------------
                if ETCD_HEALTH_OUTPUT=$(
                    ETCDCTL_API=3 etcdctl \
                        --endpoints="http://${ETCD_ENDPOINT}" \
                        --dial-timeout=2s \
                        --command-timeout=3s \
                        endpoint health 2>&1
                ); then

                    echo "[INFO] [HEALTH] etcd health check passed"
                    echo "${ETCD_HEALTH_OUTPUT}"

                    ETCD_READY=true
                    break

                else
                    echo "[ERROR] [HEALTH] etcd health check failed"
                    echo "${ETCD_HEALTH_OUTPUT}"
                fi

            else
                echo "[ERROR] [TCP] Connection failed: ${ETCD_RESOLVED_IP}:${ETCD_PORT}"
                echo "[ERROR] [TCP] DNS is working, but the etcd port is unreachable"
            fi
        fi

        ETCD_ELAPSED=$((ETCD_ELAPSED + ETCD_RETRY_INTERVAL))

        if (( ETCD_ELAPSED < ETCD_MAX_WAIT )); then
            echo "[INFO] Retrying etcd check in ${ETCD_RETRY_INTERVAL}s..."
            sleep "${ETCD_RETRY_INTERVAL}"
        fi
    done

    if [[ "${ETCD_READY}" != "true" ]]; then
        echo
        echo "[ERROR] etcd did not become healthy within ${ETCD_MAX_WAIT} seconds"
        echo "[ERROR] Endpoint: ${ETCD_ENDPOINT}"
        return 1
    fi

    echo
    echo "[INFO] etcd is healthy and ready"
    echo "============================================================"

}

# ============================================================================
# 3. ylt 运行时环境变量
# ============================================================================

export_ylt_env() {

    # ============================================================================
    # ylt 运行时环境变量
    # ============================================================================

    # 1) RPC 协议
    export MC_RPC_PROTOCOL=tcp
    export MC_YLT_URMA_ENABLE=0

    # 2) URMA 设备与 socket 资源
    export MC_YLT_URMA_DEVICE="${URMA_DEVICE}"
    export MC_YLT_URMA_EID_INDEX="${MC_EID_INDEX:-0}"
    export MC_YLT_URMA_TP_TYPE=ctp
    export MC_YLT_URMA_CQ_SIZE=128
    export MC_YLT_URMA_RECV_BUFFER_CNT=8
    export MC_YLT_URMA_SEND_BUFFER_CNT=4
    export MC_YLT_URMA_BUFFER_SIZE=4096
    export MC_YLT_URMA_MAX_MEMORY_USAGE=268435456
    export MC_YLT_URMA_PRIORITY=7
    export MC_YLT_URMA_EVENT_MODE=false
    export MC_YLT_URMA_BUSY_POLL_BUDGET=16
    export MC_YLT_URMA_POLL_INTERVAL=5

    # 3) ylt 日志
    export MC_YLT_LOG_LEVEL=info
    export MC_YLT_LOG_PATH=./logs/ylt-rpc.log
    export MC_YLT_LOG_MAX_FILE_SIZE=5242880
    export MC_YLT_LOG_MAX_FILES=3

    # 4) RPC 连接池 / 超时
    export MC_YLT_RPC_POOL_MAX_CONNECTION=16
    export MC_YLT_RPC_POOL_IDLE_TIMEOUT_MS=3000000
    export MC_YLT_RPC_POOL_SHORT_IDLE_TIMEOUT_MS=100000
    export MC_YLT_RPC_POOL_WARMUP=true
    export MC_YLT_RPC_POOL_WARMUP_CONNECTIONS=16
    export MC_RPC_TIMEOUT_MS=1000
    export MC_RPC_CONNECT_TIMEOUT_MS=1000

    # 5) RPC IO 线程
    export MC_RPC_CLIENT_IO_THREADS=16

    # 6) 网络地址
    # 使用 Pod IP，避免只监听容器本地回环地址
    export MC_TCP_BIND_ADDRESS="${POD_IP}"

    echo "[INFO] MC_RPC_PROTOCOL    : ${MC_RPC_PROTOCOL}"
    echo "[INFO] MC_YLT_URMA_ENABLE : ${MC_YLT_URMA_ENABLE}"
    echo "[INFO] MC_TCP_BIND_ADDRESS: ${MC_TCP_BIND_ADDRESS}"

}

# ============================================================================
# 统一初始化入口
# ============================================================================

mooncake_common_init() {

    echo "============================================================"
    echo "[INFO] Starting Mooncake common initialization"
    echo "============================================================"

    # 1. 获取 URMA bonding 设备
    export_urma_device || return 1

    # 2. 检查 etcd 健康状态
    check_etcd_health || return 1

    # 3. 设置 ylt 运行时环境变量
    export_ylt_env || return 1

    echo "============================================================"
    echo "[INFO] Mooncake common initialization completed"
    echo "============================================================"

}
