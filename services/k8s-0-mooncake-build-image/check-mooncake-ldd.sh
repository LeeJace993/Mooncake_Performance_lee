#!/bin/bash

set -u

ROOT="${MOONCAKE_OUTPUTS:-/home/Mooncake/outputs}"

export LD_LIBRARY_PATH="${ROOT}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"

# 检查入口文件
ELF_FILES=(
    "${ROOT}/bin/mooncake_client"
    "${ROOT}/bin/mooncake_master"
    "${ROOT}/bin/stress_cluster_bench"
    "${ROOT}/lib/libasio.so"
    "${ROOT}/lib/libetcd_wrapper.so"
    # NoF vsegment 特有：target 注册 / kvtest 压测，缺失必须在这里暴露
    "${ROOT}/bin/nof_register"
    "${ROOT}/bin/nof_unregister"
    "${ROOT}/bin/mooncake_kvtest"
)

declare -A VISITED
declare -A MISSING

QUEUE=("${ELF_FILES[@]}")

# NoF（host-only SPDK，已与 GDR 解耦）依赖系统 liburma，不是改造过的
# /usr/local/gdr-umdk/lib/liburma.so。这里提前给出明确原因，避免下面只看到
# 一串 "liburma.so => not found"。
if ! compgen -G "/usr/lib*/liburma.so*" >/dev/null; then
    echo "[ERROR] 基础镜像缺系统 liburma（/usr/lib*/liburma.so*）"
    echo "[ERROR] NoF 镜像需要系统 liburma RPM；不要依赖 GDR 定制库"
    MISSING["system-liburma"]="NOT_FOUND"
fi
if ! compgen -G "/usr/lib*/liburma_common.so*" >/dev/null; then
    echo "[WARN] 未找到系统 liburma_common.so*（若 ldd 无报错可忽略）"
fi

echo "============================================================"
echo "Mooncake ELF Recursive Dependency Check"
echo "============================================================"

echo "ROOT=${ROOT}"
echo "LD_LIBRARY_PATH=${LD_LIBRARY_PATH}"

while [ "${#QUEUE[@]}" -gt 0 ]; do

    CURRENT="${QUEUE[0]}"
    QUEUE=("${QUEUE[@]:1}")

    # 避免重复检查
    if [[ -n "${VISITED[$CURRENT]:-}" ]]; then
        continue
    fi

    VISITED["$CURRENT"]=1

    echo
    echo "------------------------------------------------------------"
    echo "Checking: ${CURRENT}"
    echo "------------------------------------------------------------"

    if [ ! -f "$CURRENT" ]; then
        echo "[ERROR] File not found: $CURRENT"
        MISSING["$CURRENT"]="FILE_NOT_FOUND"
        continue
    fi

    OUTPUT=$(ldd "$CURRENT" 2>&1)
    LDD_STATUS=$?

    echo "$OUTPUT"

    if [ "$LDD_STATUS" -ne 0 ]; then
        echo "[ERROR] ldd failed: $CURRENT"
        MISSING["$CURRENT"]="LDD_FAILED"
        continue
    fi

    # 检查是否有未找到的依赖
    while IFS= read -r line; do
        if [[ "$line" == *"not found"* ]]; then
            echo "[ERROR] Missing dependency: $line"
            MISSING["$line"]=1
        fi
    done <<< "$OUTPUT"

    # 提取已解析的动态库路径
    while IFS= read -r lib; do

        [ -z "$lib" ] && continue

        if [[ -z "${VISITED[$lib]:-}" ]]; then
            QUEUE+=("$lib")
        fi

    done < <(
        echo "$OUTPUT" | awk '
            /=>/ && $3 ~ /^\// {
                print $3
            }

            /^\// && $1 ~ /^\// {
                print $1
            }
        ' | sort -u
    )

done

echo
echo "============================================================"
echo "Final Result"
echo "============================================================"

echo "Total ELF files checked: ${#VISITED[@]}"

MISSING_COUNT=0

for item in "${!MISSING[@]}"; do
    MISSING_COUNT=$((MISSING_COUNT + 1))
done

if [ "$MISSING_COUNT" -eq 0 ]; then
    echo "[SUCCESS] All ELF dependencies resolved."
    exit 0
else
    echo "[FAILED] Missing dependencies detected:"
    for item in "${!MISSING[@]}"; do
        echo "  $item"
    done
    exit 1
fi
