#!/usr/bin/env bash
set -Eeuo pipefail

###############################################################################
# Mooncake Kubernetes cleanup script
###############################################################################

# Script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

###############################################################################
# Deployment configuration
# Must be consistent with start.sh
###############################################################################

MOONCAKE_NAMESPACE="${MOONCAKE_NAMESPACE:-mooncake-nof-recall}"
[[ "$MOONCAKE_NAMESPACE" == mooncake-nof-* ]] || {
    echo "[ERROR] 拒绝清理非 NoF 测试 namespace: $MOONCAKE_NAMESPACE" >&2
    exit 1
}

# Namespace deletion timeout
STOP_TIMEOUT="${STOP_TIMEOUT:-180}"
NVME_CLEANUP="${SCRIPT_DIR}/scripts/nof_nvme_cleanup.py"
NVME_STOP_PLAN="${SCRIPT_DIR}/run/nvme-stop-plan.json"

###############################################################################
# Logging
###############################################################################

INFO() {
    echo "[INFO $(date '+%Y-%m-%d %H:%M:%S')] $*"
}

WARN() {
    echo "[WARN $(date '+%Y-%m-%d %H:%M:%S')] $*" >&2
}

ERROR() {
    echo "[ERROR $(date '+%Y-%m-%d %H:%M:%S')] $*" >&2
}

###############################################################################
# Error handling
###############################################################################

FAILED=0

run_cleanup() {
    local description="$1"
    shift

    INFO "${description}"

    if "$@"; then
        INFO "完成: ${description}"
    else
        ERROR "失败: ${description}"
        FAILED=1
    fi
}

###############################################################################
# Environment checks
###############################################################################

check_environment() {
    if ! command -v jq >/dev/null 2>&1; then
        ERROR "未找到 jq"
        exit 1
    fi
    if ! command -v kubectl >/dev/null 2>&1; then
        ERROR "未找到 kubectl"
        exit 1
    fi

    if ! kubectl cluster-info >/dev/null 2>&1; then
        ERROR "无法连接 Kubernetes 集群，请检查 kubeconfig 和集群状态"
        exit 1
    fi
}

###############################################################################
# Delete Mooncake namespace
#
# This removes all namespaced resources created by Mooncake:
# - StatefulSets
# - Deployments
# - DaemonSets
# - Pods / containers
# - Services
# - ConfigMaps
# - Secrets
# - PVCs
# - Other namespaced resources
###############################################################################

delete_mooncake_namespace() {
    if ! kubectl get namespace "$MOONCAKE_NAMESPACE" >/dev/null 2>&1; then
        INFO "Namespace ${MOONCAKE_NAMESPACE} 不存在，无需删除"
        return 0
    fi

    local owner
    owner="$(kubectl get namespace "$MOONCAKE_NAMESPACE" -o json |
        jq -r '.metadata.labels["mooncake.openai.com/managed-by"] // empty')"
    if [[ "$owner" != nof-vsegment-recall ]]; then
        ERROR "Namespace ${MOONCAKE_NAMESPACE} 不属于 NoF recall 服务，拒绝删除"
        return 1
    fi

    local expected_uid current_uid
    expected_uid="$(jq -r '.namespace_uid' "$NVME_STOP_PLAN")"
    current_uid="$(kubectl get namespace "$MOONCAKE_NAMESPACE" -o jsonpath='{.metadata.uid}')" || return 1
    [[ "$expected_uid" == "$current_uid" ]] || {
        ERROR "Namespace UID 已变化；拒绝删除新实例或归还旧实例 SSD"
        return 1
    }

    kubectl delete namespace "$MOONCAKE_NAMESPACE" \
        --wait=true \
        --timeout="${STOP_TIMEOUT}s"
}

###############################################################################
# Verify cleanup
###############################################################################

verify_cleanup() {
    INFO "检查 Namespace..."

    if kubectl get namespace "$MOONCAKE_NAMESPACE" >/dev/null 2>&1; then
        ERROR "Namespace ${MOONCAKE_NAMESPACE} 仍然存在"
        FAILED=1
    else
        INFO "Namespace ${MOONCAKE_NAMESPACE} 已删除"
    fi
}

###############################################################################
# Main
###############################################################################

main() {
    INFO "=========================================="
    INFO "       Mooncake Kubernetes Stop"
    INFO "=========================================="

    INFO "Namespace: ${MOONCAKE_NAMESPACE}"
    INFO "Timeout:   ${STOP_TIMEOUT}s"

    echo
    WARN "即将删除 Namespace ${MOONCAKE_NAMESPACE} 下的全部资源。"
    echo

    INFO "非交互模式，直接执行清理"
    echo

    check_environment

    # Snapshot owned SSDs while the namespace/DaemonSet metadata still exists.
    # Any inspection failure leaves the namespace intact for diagnosis.
    INFO "保存本实例 SSD 归还计划..."
    python3 "$NVME_CLEANUP" snapshot --namespace "$MOONCAKE_NAMESPACE" --plan "$NVME_STOP_PLAN" || {
        ERROR "无法确认 SSD 归属；未删除 namespace，也未执行 PCI 操作"
        exit 1
    }

    # Step 1: Delete all Mooncake Kubernetes resources
    run_cleanup \
        "删除 Mooncake Namespace 及其全部资源" \
        delete_mooncake_namespace

    # Step 2: Verify cleanup
    verify_cleanup

    # Namespace removal stops the targets first. The host helper independently
    # refuses release if a force-deleted target still holds VFIO device FDs.
    if [[ "$FAILED" -eq 0 ]]; then
        run_cleanup "归还本实例接管的 SSD 到 nvme 驱动" \
            python3 "$NVME_CLEANUP" finish --namespace "$MOONCAKE_NAMESPACE" --plan "$NVME_STOP_PLAN"
    fi

    # Step 3: Retire claims left by namespaces that were destroyed without stop.sh
    # (e.g. force-deleted). Only claims whose SSDs are already back on the nvme
    # driver are marked released; anything still on vfio-pci is reported and kept.
    if [[ "$FAILED" -eq 0 ]]; then
        run_cleanup "清理已销毁实例残留的未释放 NVMe claim" \
            python3 "$NVME_CLEANUP" purge --plan "$NVME_STOP_PLAN"
    fi

    echo
    INFO "=========================================="

    if [[ "$FAILED" -eq 0 ]]; then
        INFO "Mooncake Kubernetes 清理完成"
    else
        ERROR "Mooncake 清理未完全成功，请检查上面的错误信息"
        INFO "可以修复问题后重新执行 stop.sh"
        exit 1
    fi

    INFO "=========================================="
}

main "$@"
