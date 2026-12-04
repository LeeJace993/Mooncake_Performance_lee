#!/usr/bin/env bash
set -uo pipefail

PACKAGE="mooncake-transfer-engine"
EXPECTED_VERSION="0.3.12.post1"
SITE="/usr/local/lib64/python3.11/site-packages"
MOONCAKE_DIR="${SITE}/mooncake"
PRIVATE_LIB_DIR="${SITE}/mooncake_transfer_engine.libs"

FAILED=0
CHECKED_ELF=0

pass() {
    echo "[PASS] $*"
}

fail() {
    echo "[FAIL] $*"
    FAILED=$((FAILED + 1))
}

section() {
    echo
    echo "============================================================"
    echo "$*"
    echo "============================================================"
}

section "1. System Environment"

python3 --version || fail "Python unavailable"
uname -m
ldd --version | head -n 1

if [ "$(uname -m)" = "aarch64" ]; then
    pass "Architecture: aarch64"
else
    fail "Unexpected architecture"
fi

# NoF vsegment 硬约束：host-only SPDK 用系统 liburma，不要 GDR 定制库。
# wheel 内 store.so 依赖 liburma，缺系统库时 import 必失败。
LIBURMA_SYS=""
for d in /usr/lib64 /usr/lib; do
    [ -e "$d/liburma.so" ] && LIBURMA_SYS="$d/liburma.so"
done
if [ -n "$LIBURMA_SYS" ]; then
    pass "system liburma: $LIBURMA_SYS"
else
    fail "system liburma not found (/usr/lib*/liburma.so) — NoF wheel import needs it"
fi

section "2. Wheel Installation"

VERSION=$(python3 -m pip show "$PACKAGE" 2>/dev/null |
    awk '/^Version:/ {print $2}')

if [ "$VERSION" = "$EXPECTED_VERSION" ]; then
    pass "$PACKAGE $VERSION installed"
else
    fail "Expected version $EXPECTED_VERSION, actual: ${VERSION:-NOT INSTALLED}"
fi

section "3. Python Dependencies"

if python3 -m pip check; then
    pass "Python dependencies are consistent"
else
    fail "pip check failed"
fi

section "4. Python Module Import (incl. NoF vsegment)"

python3 - <<'PY'
import importlib
import sys
import traceback

modules = [
    "mooncake",
    "mooncake.engine",
    "mooncake.store",
]

failed = False

for name in modules:
    print(f"\n----- {name} -----")
    try:
        module = importlib.import_module(name)
        print("[PASS] Import successful")
        print("Path:", module.__file__)
    except Exception:
        failed = True
        print("[FAIL] Import failed")
        traceback.print_exc()

# NoF vsegment：store 模块必须暴露 NoF 注册入口
print("\n----- mooncake.store.MooncakeDistributedNoFRegister -----")
try:
    from mooncake.store import MooncakeDistributedNoFRegister
    print("[PASS] MooncakeDistributedNoFRegister available")
except Exception:
    failed = True
    print("[FAIL] MooncakeDistributedNoFRegister import failed")
    traceback.print_exc()

sys.exit(1 if failed else 0)
PY

if [ $? -eq 0 ]; then
    pass "All Mooncake modules imported (incl. NoF register)"
else
    fail "Python module import failed"
fi

section "5. Required System RPM Packages"

for pkg in libcurl numactl-libs liburing; do
    if rpm -q "$pkg" >/dev/null 2>&1; then
        pass "$pkg: $(rpm -q --qf '%{VERSION}-%{RELEASE}.%{ARCH}' "$pkg")"
    else
        fail "$pkg is not installed"
    fi
done

section "6. Shared Library Cache"

for lib in libcurl.so.4 libnuma.so.1 liburing.so.2 liburma.so; do
    # 注意：不要用 grep -q —— pipefail 下 grep 命中即退出会让 ldconfig 收到
    # SIGPIPE(141)，导致管道整体非零、误判为缺库。
    if ldconfig -p | grep -F "$lib" >/dev/null; then
        pass "$lib found"
    else
        fail "$lib not found in ldconfig cache"
    fi
done

section "7. ELF Dependency Inspection"

if [ ! -d "$MOONCAKE_DIR" ]; then
    fail "Mooncake package directory not found: $MOONCAKE_DIR"
else
    declare -A VISITED=()
    declare -A MISSING=()

    while IFS= read -r -d '' file; do
        if ! file "$file" 2>/dev/null | grep -F ELF >/dev/null; then
            continue
        fi

        real_file=$(readlink -f "$file")

        if [ -n "${VISITED[$real_file]+x}" ]; then
            continue
        fi

        VISITED["$real_file"]=1
        CHECKED_ELF=$((CHECKED_ELF + 1))

        output=$(ldd "$real_file" 2>&1)
        status=$?

        if [ "$status" -ne 0 ]; then
            echo "[FAIL] ldd error: $real_file"
            echo "$output"
            MISSING["$real_file"]="ldd execution failed"
            continue
        fi

        while IFS= read -r line; do
            if [[ "$line" == *"not found"* ]]; then
                echo "[FAIL] $real_file"
                echo "       $line"
                MISSING["$real_file"]+="${line}; "
            fi
        done <<< "$output"

    done < <(find "$MOONCAKE_DIR" "$PRIVATE_LIB_DIR" \
        -type f -print0 2>/dev/null)

    if [ "$CHECKED_ELF" -eq 0 ]; then
        fail "No ELF files found"
    else
        pass "Inspected $CHECKED_ELF ELF files"
    fi

    if [ "${#MISSING[@]}" -eq 0 ]; then
        pass "All ELF dependencies resolved"
    else
        fail "Missing ELF dependencies detected"
    fi
fi

section "8. Final Result"

echo "ELF files checked: $CHECKED_ELF"
echo "Failed checks: $FAILED"

if [ "$FAILED" -eq 0 ]; then
    echo
    echo "[SUCCESS] Mooncake Wheel runtime dependency check passed."
    exit 0
else
    echo
    echo "[FAILED] Mooncake Wheel runtime dependency check failed."
    exit 1
fi
