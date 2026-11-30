#!/usr/bin/env bash
set -Eeuo pipefail

# ===================== 配置项 =====================
# NoF vsegment 版：编译复用已验证的 build_mooncake_930.sh，不再自己拼 cmake 串；
# 产物目录 outputs/mooncake-<CID>-aarch64-linux/{bin,lib,dist} 与原脚本、
# build-mooncake-runtime-image.sh 完全兼容（镜像内路径也不变）。
#
# 与原版的差异只有三处（其余结构/软链/分发逻辑沿用）：
#   1) 编译来源：cmake 串 → 调用 NOF_BUILD（我们的 NoF 一键脚本）
#   2) 产物清单：BIN_TARGETS 增量加 NoF 特有二进制
#   3) wheel：默认 incremental，不重建 whl，只收 NoF 特有的 Python 包
NOF_BUILD="${NOF_BUILD:-/home/yin/nof/mooncake-930/docs/build_mooncake_930.sh}"
SRC_ROOT="${SRC_ROOT:-/home/yin/nof/mooncake-vesegment}"
BUILD_DIR="${BUILD_DIR:-/home/yin/nof/mooncake-builds/mooncake-vesegment-build}"
VENV="${VENV:-/home/yin/venvs/mooncake-vesegment}"
UMDK_PREFIX="${UMDK_PREFIX:-/usr}"          # host-only SPDK：系统 /usr/lib64 库
INSTALL_PREFIX="${INSTALL_PREFIX:-/usr/local}"
JOBS="${JOBS:-$(nproc)}"
CLEAN_BUILD="${CLEAN_BUILD:-false}"          # 默认增量；检测到旧 GDR 缓存会自动全量
WHEEL_MODE="${WHEEL_MODE:-incremental}"      # incremental | full
ONEKEY_PATCH="${ONEKEY_PATCH:-auto}"
GIT_BRANCH="${GIT_BRANCH:-mooncake-vesegment}"
GIT_COMMIT="${GIT_COMMIT:-}"
PATCH_930="${PATCH_930:-false}"
USE_ETCD="${USE_ETCD:-ON}"

export PROXY_IP="${PROXY_IP:-141.5.136.28}"
export PROXY_PORT="${PROXY_PORT:-3128}"
export http_proxy="http://${PROXY_IP}:${PROXY_PORT}"
export https_proxy=${http_proxy}
export no_proxy=192.168.0.0/16,141.0.0.0/8,10.0.0.0/8,172.16.0.0/12,127.0.0.1,localhost,local,.local

export PATH="/usr/local/go/bin:${PATH}"

VENV_PIP="${VENV}/bin/pip"

NODES=()
BIN_TARGETS=(
    "mooncake_master"
    "mooncake_client"
    "stress_cluster_bench"
    "nof_register"          # NoF 特有：向 master 注册 SSD segment
    "nof_unregister"        # NoF 特有
    "mooncake_kvtest"       # Mooncake-Performance@yh 压测需要
)
SO_TARGETS=(
    "libasio.so"
    "libetcd_wrapper.so"
)

# ===================== 编译 Mooncake（复用 NoF 脚本） =====================
echo ">> Enter source root: ${SRC_ROOT}"
cd "${SRC_ROOT}"

COMMIT_ID=$(git rev-parse --short HEAD)
OUTPUT_DIR="${SRC_ROOT}/outputs"
OUTPUT_BIN_DIR="${OUTPUT_DIR}/mooncake-${COMMIT_ID}-aarch64-linux/bin"
OUTPUT_LIB_DIR="${OUTPUT_DIR}/mooncake-${COMMIT_ID}-aarch64-linux/lib"
OUTPUT_DIST_DIR="${OUTPUT_DIR}/mooncake-${COMMIT_ID}-aarch64-linux/dist"
WHEEL_SRC_DIR="${SRC_ROOT}/mooncake-wheel/dist"
LINK_BIN="${OUTPUT_DIR}/bin"
LINK_LIB="${OUTPUT_DIR}/lib"
LINK_DIST="${OUTPUT_DIR}/dist"

mkdir -p run
exec 9>run/build.lock
flock -n 9 || { echo "BUILD_SKIPPED: 已有编译在运行"; exit 1; }

# node1 上一键脚本的 probe_umdk 仍强制 urma_register_seg_dmabuf，会拒绝系统库。
# 生成最小补丁副本（只放宽库探测），原脚本不改动。
ONEKEY_EFFECTIVE="$NOF_BUILD"
if [ "$ONEKEY_PATCH" != off ] && grep -q 'grep -q urma_register_seg_dmabuf' "$NOF_BUILD"; then
    ONEKEY_EFFECTIVE="${TMPDIR:-/tmp}/nof-vsegment-onekey.host-urma.sh"
    sed -e 's|urma_register_seg_dmabuf|urma_init|g' \
        -e 's|（旧版，缺 urma_init）|（host-only 下可用）|g' \
        "$NOF_BUILD" > "$ONEKEY_EFFECTIVE"
    bash -n "$ONEKEY_EFFECTIVE" || { echo "ERROR: 补丁副本语法错误"; exit 1; }
    echo "[INFO] host-urma 补丁副本: ${ONEKEY_EFFECTIVE}"
fi

# 增量优先：仅当旧 CMakeCache 还钉在 GDR 定制库时才自动全量重编
NEED_CLEAN="$CLEAN_BUILD"
CACHE_FILE="${BUILD_DIR}/CMakeCache.txt"
if [ -f "$CACHE_FILE" ] && grep -Eq \
    '^(URMA_LIBRARY|NOF_URMA_LIBRARY|CMAKE_(EXE|SHARED|MODULE)_LINKER_FLAGS).*(gdr-umdk|UMDK_netlab|UMDK_tool|umdk_b026|tong|gpu_isolated)' \
    "$CACHE_FILE"; then
    echo "[INFO] 旧 CMakeCache 钉在 GDR 定制库 → 自动全量重编（仅此一次）"
    NEED_CLEAN=true
fi

NOF_ARGS=(
    --src "$SRC_ROOT"
    --build-dir "$BUILD_DIR"
    --venv "$VENV"
    --umdk "$UMDK_PREFIX"
    --prefix "$INSTALL_PREFIX"
    --jobs "$JOBS"
)
[ "$NEED_CLEAN" = "true" ] && NOF_ARGS+=(--clean)
[ "$WHEEL_MODE" = "full" ] && NOF_ARGS+=(--with-wheel)

echo ">> Build Mooncake via ${ONEKEY_EFFECTIVE}"
env \
    GIT_BRANCH="$GIT_BRANCH" \
    GIT_COMMIT="${GIT_COMMIT:-$COMMIT_ID}" \
    PATCH_930="$PATCH_930" \
    USE_ETCD="$USE_ETCD" \
    bash "$ONEKEY_EFFECTIVE" "${NOF_ARGS[@]}"

# 增量编译 kvtest：add_subdirectory(kvtest) 需重新 configure 才会被拾取
echo ">> Incremental build: mooncake_kvtest"
cmake -S "$SRC_ROOT" -B "$BUILD_DIR" >/dev/null
cmake --build "$BUILD_DIR" -j"$JOBS" --target mooncake_kvtest

# ==================== 收集二进制、动态库、NoF 增量包 =====================
echo ">> Copy binaries to ${OUTPUT_BIN_DIR}"
mkdir -p "${OUTPUT_BIN_DIR}"
cp -f \
  "${BUILD_DIR}/mooncake-store/src/mooncake_master" \
  "${BUILD_DIR}/mooncake-store/src/mooncake_client" \
  "${BUILD_DIR}/mooncake-store/src/nof_register" \
  "${BUILD_DIR}/mooncake-store/src/nof_unregister" \
  "${BUILD_DIR}/mooncake-store/benchmarks/stress_cluster_bench" \
  "${BUILD_DIR}/mooncake-store/benchmarks/kvtest/mooncake_kvtest" \
  "${OUTPUT_BIN_DIR}/"

mkdir -p "${OUTPUT_LIB_DIR}"
cp -f \
  "${BUILD_DIR}/mooncake-common/libasio.so" \
  "${BUILD_DIR}/mooncake-common/etcd/libetcd_wrapper.so" \
  "${OUTPUT_LIB_DIR}/"

# --- 增量 wheel ---
# 本环境 wheel+auditwheel 链路未跑通，且基础镜像已带同版本
# mooncake-transfer-engine(0.3.12.post1)。增量做法：不重建 whl，
# 只把 cmake install 装进 venv 的 NoF 特有 Python 包（含 store.so /
# MooncakeDistributedNoFRegister）收进 dist/nof-python/，打镜像时覆盖即可。
mkdir -p "${OUTPUT_DIST_DIR}"
# venv 可能是 lib/ 或 lib64/（后者常是软链），两种都探；只要 site-packages/mooncake
NOF_PY_SRC="$(find "${VENV}/lib" "${VENV}/lib64" -maxdepth 3 \
    -type d -path '*/site-packages/mooncake' -print -quit 2>/dev/null || true)"
if [ -n "$NOF_PY_SRC" ] && [ -f "$NOF_PY_SRC/store.so" ]; then
    mkdir -p "${OUTPUT_DIST_DIR}/nof-python"
    rm -rf "${OUTPUT_DIST_DIR}/nof-python/mooncake"
    cp -a "$NOF_PY_SRC" "${OUTPUT_DIST_DIR}/nof-python/"
    echo "[INFO] 增量 Python 包: ${OUTPUT_DIST_DIR}/nof-python/mooncake/ (NoF store.so)"
    # 打镜像时只覆盖 *.so，保留基础镜像 wheel 的 Python 层；这里确认收的是 NoF 产物
    if strings "${OUTPUT_DIST_DIR}/nof-python/mooncake/store.so" 2>/dev/null \
        | grep -q MooncakeDistributedNoFRegister; then
        echo "[INFO] NoF 标记已确认: MooncakeDistributedNoFRegister"
    else
        echo "[WARN] store.so 未见 MooncakeDistributedNoFRegister，可能不是 NoF 编译产物" >&2
    fi
else
    echo "[WARN] 未找到 NoF venv 的 mooncake/store.so；增量覆盖不可用" >&2
fi
# full 模式才顺带收集整包 whl（供 runtime-image 的 pip3 install）
if [ "$WHEEL_MODE" = "full" ] && compgen -G "${WHEEL_SRC_DIR}/mooncake_transfer_engine-*.whl" >/dev/null; then
    cp -f "${WHEEL_SRC_DIR}"/mooncake_transfer_engine-*.whl "${OUTPUT_DIST_DIR}/"
    echo "[INFO] wheel 已收集（full 模式）"
fi

# ===================== 创建软链接 =====================
echo "[INFO] Prepare outputs dir & symlinks"
mkdir -p "${LINK_BIN}" "${LINK_LIB}" "${LINK_DIST}"

for bin_name in "${BIN_TARGETS[@]}"; do
    src_bin="${OUTPUT_BIN_DIR}/${bin_name}"
    link_path="${LINK_BIN}/${bin_name}"
    if [[ -f "${src_bin}" ]]; then
        rm -f "${link_path}"
        ln -s "${src_bin}" "${link_path}"
        echo "[INFO] Create symlink: ${link_path} -> ${src_bin}"
    else
        echo "[WARN] Binary not found: ${src_bin}, skip link"
    fi
done

echo "[INFO] Prepare lib symlinks"
for so_name in "${SO_TARGETS[@]}"; do
    src_so="${OUTPUT_LIB_DIR}/${so_name}"
    link_path="${LINK_LIB}/${so_name}"
    if [[ -f "${src_so}" ]]; then
        rm -f "${link_path}"
        ln -s "${src_so}" "${link_path}"
        echo "[INFO] Create symlink: ${link_path} -> ${src_so}"
    else
        echo "[WARN] Shared library not found: ${src_so}, skip link"
    fi
done

echo "[INFO] Collect wheel package to ${LINK_DIST}"
WHEEL_FILE="$(ls -1 "${OUTPUT_DIST_DIR}"/mooncake_transfer_engine-*.whl 2>/dev/null | head -n1 || true)"
if [ -n "$WHEEL_FILE" ]; then
    WHEEL_LINK="${LINK_DIST}"/$(basename "${WHEEL_FILE}")
    mkdir -p "${LINK_DIST}"
    rm -f "${LINK_DIST}"/*.whl
    ln -s "${WHEEL_FILE}" "${WHEEL_LINK}"
    echo "[INFO] Wheel symlink: ${WHEEL_LINK} -> ${WHEEL_FILE}"
else
    echo "[INFO] incremental 模式：dist 无 whl，跳过 wheel 软链（镜像内走增量覆盖）"
fi

if [ "$WHEEL_MODE" = "full" ]; then
    echo ">> Reinstall mooncake-transfer-engine into local venv"
    ${VENV_PIP} uninstall -y mooncake-transfer-engine >/dev/null 2>&1 || true
    ${VENV_PIP} install "${WHEEL_SRC_DIR}"/mooncake_transfer_engine-*.whl
else
    echo "[INFO] incremental 模式：保留 venv 中 cmake install 装入的 NoF store.so"
fi

echo "==== Build & Collect Finished ===="
echo "Binaries entry: ${OUTPUT_BIN_DIR}"
echo "Wheel entry: ${OUTPUT_DIST_DIR}"
echo "Binaries symlink entry: ${LINK_BIN}"
echo "NoF incremental package: ${OUTPUT_DIST_DIR}/nof-python/mooncake/"

if [[ ${#NODES[@]} -eq 0 ]]; then
    echo "INFO: NODES is empty, nothing to do. Exiting normally."
    exit 0
fi

echo "[INFO] SCP bin & dist to nodes: ${NODES[*]}"
for node in "${NODES[@]}"; do
    echo "[INFO] Transfer to ${node}"
    ssh "${node}" "mkdir -p '${OUTPUT_DIR}/bin' '${OUTPUT_DIR}/lib' '${OUTPUT_DIR}/dist'"|| exit 1
    for bin_name in "${BIN_TARGETS[@]}"; do
        src="${LINK_BIN}/${bin_name}"
        remote_path="${OUTPUT_DIR}/bin/${bin_name}.new"
        if [[ ! -f "${src}" ]]; then
            echo "[ERROR] Source file not found: ${src}" >&2
            exit 1
        fi
        echo "[INFO] ${src} -> ${node}:${remote_path}"
        scp "${src}" "${node}:${remote_path}" || exit 1
    done
    echo "[INFO] Copy lib: ${LINK_LIB} -> ${node}:${OUTPUT_DIR}/"
    scp -r "${LINK_LIB}" "${node}:${OUTPUT_DIR}/" || exit 1
    echo "[INFO] Copy dist: ${LINK_DIST} -> ${node}:${OUTPUT_DIR}/"
    scp -r "${LINK_DIST}" "${node}:${OUTPUT_DIR}/" || exit 1
done

echo "[INFO] All bin & dist files transferred successfully."

if [ "$WHEEL_MODE" = "full" ]; then
    echo "[INFO] Reinstall wheel package on all nodes"
    for node in "${NODES[@]}"; do
        echo "[INFO] Reinstall on ${node}"
        ssh "${node}" "
set -euo pipefail
echo \">> Reinstall mooncake-transfer-engine into venv\"
${VENV_PIP} uninstall -y mooncake-transfer-engine
${VENV_PIP} install ${OUTPUT_DIR}/dist/mooncake_transfer_engine-*.whl
"
    done
fi
