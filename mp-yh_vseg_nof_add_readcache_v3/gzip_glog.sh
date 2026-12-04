#!/bin/bash
# 将目录下所有 *.glog 压缩为 *.glog.gz 并删除原文件（gzip -9 单线程）
# 用法: bash gzip_glog.sh [目录]   默认目录为脚本所在目录
set -u

# 关键修复: 从 PowerShell 启动时, PATH 里 System32 的 find.exe 和 Git\bin 里
# 1993 年的 gzip 1.2.4(不支持 -k)、缺失的 stat 会抢在前面被解析到。
# 把 /usr/bin 前置到 PATH, 一次性锁定所有 Unix 工具(gzip/stat/find/awk)的正确版本。
export PATH="/usr/bin:$PATH"

ROOT="${1:-$(cd "$(dirname "$0")" && pwd)}"

total_before=0
total_after=0
count=0
fail=0

find "$ROOT" -type f -name '*.glog' -print0 | while IFS= read -r -d '' f; do
    before=$(stat -c %s "$f")
    # 本机 gzip 是 1.2.4(1993), 不支持 -k; 改用 -c 输出 + 逐字节回读校验, 任何版本通用
    if gzip -9 -c "$f" > "$f.gz" && [ -s "$f.gz" ] && gzip -dc "$f.gz" | cmp -s - "$f"; then
        after=$(stat -c %s "$f.gz")
        printf '%s %s %s\n' "$before" "$after" "$f" | awk '{printf "%8.1fMB -> %6.1fMB  %s\n", $1/1048576, $2/1048576, $3}'
        rm -f "$f"
    else
        echo "FAILED: $f (保留原文件, 删除可能残留的 .gz)" >&2
        rm -f "$f.gz"
    fi
done

echo "---- 汇总 ----"
find "$ROOT" -type f -name '*.glog' | wc -l | xargs -I{} echo "剩余未压缩 .glog: {}"
find "$ROOT" -type f -name '*.glog.gz' -printf '%s\n' | awk '{s+=$1; n++} END {printf "生成 .glog.gz: %d 个, 共 %.1f MB\n", n, s/1048576}'
