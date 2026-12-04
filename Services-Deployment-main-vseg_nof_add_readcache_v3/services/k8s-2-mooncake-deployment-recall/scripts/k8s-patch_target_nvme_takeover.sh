#!/usr/bin/env bash
# Patch the image's takeover script in /tmp. Fail if either expected block has
# changed, so a new image cannot silently fall back to the default hugepage pool.
# v3 (rebase-adapted, 2026-11-19): based on a7d0a5 dual-mode wrapper, adds a
# sysfs-backed lspci shim for images without pciutils. The 16nodes acd9e02d
# image lacks lspci and takeover aborts at its BDF-existence check otherwise.
# The shim installs only when no real lspci exists, and only in /tmp of the
# running Pod (ConfigMap layer; no image rebuild needed).
set -euo pipefail

if [[ $# -ne 2 ]]; then
    echo "usage: $0 <image-takeover-script> <patched-output>" >&2
    exit 2
fi

# ---- sysfs-backed lspci shim (16nodes: image lacks pciutils) ----
# Takeover uses `lspci -nns <BDF>` solely as a BDF-existence check (exit code)
# plus informational display; /sys/bus/pci/devices is fully visible in the
# privileged Pod, so a sysfs shim is sufficient. Never overrides a real lspci.
if ! command -v lspci >/dev/null 2>&1; then
    SHIM_PATH="$(dirname "$2")/lspci"
    cat > "$SHIM_PATH" <<'SHIM'
#!/usr/bin/env bash
# Minimal sysfs-backed lspci replacement (image has no pciutils).
set -u
opt_bdf=""
while [ $# -gt 0 ]; do
    case "$1" in
        -nns|-ns|-s) shift; opt_bdf="${1:-}"; ;;
        -nn|-n|-[a-z]*) : ;;
        *) if [[ "$1" =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$ ]]; then opt_bdf="$1"; fi ;;
    esac
    shift
done
sysdir=/sys/bus/pci/devices
fmt_one() {
    local d="$sysdir/$1" v dv
    [ -d "$d" ] || return 1
    v=$(cat "$d/vendor" 2>/dev/null); dv=$(cat "$d/device" 2>/dev/null)
    printf '%s %s:%s Nvme controller: sysfs device\n' "$1" "${v#0x}" "${dv#0x}"
}
if [ -n "$opt_bdf" ]; then
    fmt_one "$opt_bdf" || { echo "lspci: Unable to find device $opt_bdf" >&2; exit 1; }
else
    for d in "$sysdir"/*; do fmt_one "${d##*/}" || true; done
fi
exit 0
SHIM
    chmod +x "$SHIM_PATH"
    # Takeover's PATH lookup: /usr/local/bin precedes /usr/bin on default PATHs,
    # but the patched script may run with a restricted PATH; place in both.
    mkdir -p /usr/local/bin
    [ -e /usr/local/bin/lspci ] || cp "$SHIM_PATH" /usr/local/bin/lspci
    echo "Installed sysfs-backed lspci shim (/usr/local/bin/lspci); image lacks pciutils"
fi

python3 - "$1" "$2" <<'PY'
from pathlib import Path
import os
import re
import sys

source = Path(sys.argv[1])
output = Path(sys.argv[2])
script = source.read_text()

old_pages = '''TOTAL_HP=$(awk '/^HugePages_Total/{print $2}' /proc/meminfo)
if [ "${TOTAL_HP:-0}" -lt "$HUGE_PAGES" ]; then
    info "HugePages_Total=${TOTAL_HP:-0} < $HUGE_PAGES，尝试补齐"
    echo "$HUGE_PAGES" > /proc/sys/vm/nr_hugepages 2>/dev/null || warn "写 nr_hugepages 失败"
    TOTAL_HP=$(awk '/^HugePages_Total/{print $2}' /proc/meminfo)
    [ "${TOTAL_HP:-0}" -ge "$HUGE_PAGES" ] || abort "HugePages 不足($TOTAL_HP)，nvmf_tgt 起不来"
else
    info "HugePages_Total=$TOTAL_HP 足够"
fi'''

new_pages = '''HP_2M_DIR=/sys/kernel/mm/hugepages/hugepages-2048kB
[ -r "$HP_2M_DIR/nr_hugepages" ] || abort "找不到 2 MiB hugepage 池: $HP_2M_DIR"
HP_MOUNT_OPTS=$(awk '$2 == "/dev/hugepages" && $3 == "hugetlbfs" {print $4; exit}' /proc/mounts)
case ",$HP_MOUNT_OPTS," in
    *,pagesize=2M,*) info "/dev/hugepages 已按 2 MiB 挂载" ;;
    *) abort "容器内 /dev/hugepages 不是 pagesize=2M hugetlbfs（options=$HP_MOUNT_OPTS）；调整宿主机后需重建 Pod" ;;
esac
TOTAL_HP=$(cat "$HP_2M_DIR/nr_hugepages")
[ "$TOTAL_HP" -ge "$HUGE_PAGES" ] || abort "2 MiB hugepages=$TOTAL_HP < $HUGE_PAGES；先在宿主机预留大页"
HP_FREE=$(cat "$HP_2M_DIR/free_hugepages")
[ "$HP_FREE" -ge "$HUGE_PAGES" ] || abort "空闲 2 MiB hugepages=$HP_FREE < $HUGE_PAGES"'''

old_args = 'TGT_ARGS=(-m "$COREMASK")'
new_args = 'TGT_ARGS=(-m "$COREMASK" --huge-dir /dev/hugepages)'

if script.count(old_pages) == 1 and script.count(old_args) == 1:
    patched = script.replace(old_pages, new_pages, 1).replace(old_args, new_args, 1)
    mode = "legacy image patched at runtime"
elif ('HP_2M_DIR=/sys/kernel/mm/hugepages/hugepages-2048kB' in script
      and 'TGT_ARGS=(-m "$COREMASK" --huge-dir "$HUGE_DIR" -r "$RPC_SOCKET")' in script
      and 'NOF_HUGEPAGES_MODE' in script):
    patched = script
    mode = "source image already fixed"
else:
    raise SystemExit("takeover patch refused: source matches neither the known legacy image nor the fixed 2 MiB implementation")
if '/proc/sys/vm/nr_hugepages' in patched:
    raise SystemExit("takeover patch refused: default hugepage pool write remains")

# v4 Pod requests are computed from pool + 1 GiB (rounded up to GiB).
# Retain a 2 GiB minimum instead of the unrelated legacy 4 GiB floor;
# takeover still increases its check for larger pools. This changes the Pod-local
# script only; node page pools remain owned by prepare_nof_hugepages.py.
patched, floor_count = re.subn(r'(?m)^HUGE_PAGES=(?:2048|1024)([ \t]*(?:#[^\n]*)?)$',
                             r'HUGE_PAGES=1024\1', patched)
if floor_count != 1:
    raise SystemExit("takeover patch refused: unknown HUGE_PAGES floor; expected one 2048/1024 declaration")

# Kernel preparation belongs to the existing controller -> node phase. The
# minimal target image need not contain kmod, and must not pretend a missing
# driver is loaded. Driver sysfs also works when VFIO is built into the kernel.
if '# NOF_NODE_VFIO_VERIFY_ONLY' not in patched:
    checks = (
        ("vfio_pci", "vfio-pci", '/sys/bus/pci/drivers/vfio-pci'),
        ("vfio", "vfio", '/sys/module/vfio'),
        ("nvme", "nvme", '/sys/bus/pci/drivers/nvme'),
    )
    for name, module, directory in checks:
        pattern = (r"(?m)^([ \t]*)lsmod \| grep -q '\^" + name +
                   r"'[^\n]*\|\| modprobe " + re.escape(module) + r"[^\n]*$")
        def check(match):
            return (match[1] + '[ -d "' + directory + '" ] || abort "Pod 未看到 ' +
                    module + ' 驱动；请先运行宿主机节点准备并核对 sysfs 视图"')
        patched, count = re.subn(pattern, check, patched)
        if name != "nvme" and count == 0:
            raise SystemExit("takeover patch refused: unknown VFIO module check for " + name)
    # Accept sysfs booleans Y/1, and never write a node-global module option
    # from the Pod. The node preparation step enables and verifies it first.
    pattern = r'if \[ "\$\(cat "\$NOIOMMU"\)" != "1" \]; then\n.*?\nfi'
    verify = '''# NOF_NODE_VFIO_VERIFY_ONLY
case "$(cat "$NOIOMMU")" in
    1|Y|y) info "宿主机 VFIO noiommu 已开启" ;;
    *) abort "宿主机 VFIO noiommu 未开启；请先运行 Service 的节点准备阶段" ;;
esac
for _pci_control in /sys/bus/pci/drivers/nvme/unbind /sys/bus/pci/drivers/vfio-pci/bind; do
    [ -w "$_pci_control" ] || abort "Store 的 PCI sysfs 控制路径不可写: $_pci_control；检查运行时挂载，勿覆盖 URMA 的整棵 /sys 视图"
done'''
    patched, count = re.subn(pattern, lambda _: verify, patched, flags=re.S)
    if count != 1:
        raise SystemExit("takeover patch refused: unknown VFIO noiommu check")
if '# NOF_PCI_SYSFS_READY' not in patched:
    access_check = 'for _pci_control in /sys/bus/pci/drivers/nvme/unbind /sys/bus/pci/drivers/vfio-pci/bind; do'
    if patched.count(access_check) != 1 or not re.search(r'(?m)^declare -a BDFS=', patched):
        raise SystemExit("takeover patch refused: unknown selected-BDF/PCI preflight layout")
    pci_prepare = '''# NOF_PCI_SYSFS_READY
nof_pci_controls_writable() {
    local path bdf
    for path in /sys/bus/pci/drivers/{nvme,vfio-pci}/{bind,unbind}; do
        [ -w "$path" ] || return 1
    done
    for bdf in "${BDFS[@]}"; do
        [ -w "/sys/bus/pci/devices/$bdf/driver_override" ] || return 1
    done
}
nof_prepare_pci_sysfs() {
    nof_pci_controls_writable && return 0
    # A bind-remount cannot clear superblock read-only. The field runtime
    # needs an ordinary remount of its existing sysfs, without replacing it.
    local options option flags="remount,rw"
    local -a existing_options
    options=$(awk '$2 == "/sys" && $3 == "sysfs" {options=$4} END {print options}' /proc/mounts)
    [ -n "$options" ] || { echo "无法确认当前 /sys sysfs 挂载" >&2; return 1; }
    command -v mount >/dev/null 2>&1 || { echo "容器缺少 mount" >&2; return 1; }
    IFS=, read -r -a existing_options <<< "$options"
    for option in "${existing_options[@]}"; do
        case "$option" in ro|rw) ;; *) flags+=",$option" ;; esac
    done
    info "对当前 /sys 执行普通 remount,rw，保留其他选项及已有 URMA 子挂载"
    mount -o "$flags" /sys || return 1
    nof_pci_controls_writable
}
nof_prepare_pci_sysfs || abort "PCI sysfs 仍不可写；请核对容器挂载策略/CAP_SYS_ADMIN，尚未执行解绑"
# NOF_PCI_SYSFS_CHECK_DONE
'''
    patched = patched.replace(access_check, pci_prepare + access_check, 1)
if re.search(r'(?m)^[ \t]*lsmod[^\n]*\bmodprobe\b', patched):
    raise SystemExit("takeover patch refused: container module loading remains")
if 'echo 1 > "$NOIOMMU"' in patched:
    raise SystemExit("takeover patch refused: Pod noiommu write remains")
# The v4 image already creates one named wrapper per NSID. In this topology
# the service budgets are per target Pod, so divide them before that loop.
if int(os.environ.get("NOF_READ_CACHE_MIB", "0")) > 0:
    single_namespace = '''if (( READ_CACHE_MIB > 0 )); then
    if (( RAID0_STRIP < 0 && ${#DISK_LIST[@]} != 1 )); then
        abort "readcache 首版需要单 namespace：选择一块 SSD，或使用 -R 聚合 RAID0"
    fi
fi'''
    split_budget = '''if (( READ_CACHE_MIB > 0 && RAID0_STRIP < 0 )); then
    ns_count=${#BASE_BDEVS[@]}
    (( ns_count > 0 && READ_CACHE_MIB >= ns_count )) || abort "read cache needs at least 1 MiB per namespace"
    READ_CACHE_MIB=$((READ_CACHE_MIB / ns_count))
    if [[ "$WRITE_ACK_POLICY" == volatile_early_ack_wait_read ]]; then
        (( DIRTY_MIB >= ns_count && MAX_PENDING_WRITES >= ns_count )) ||
            abort "dirty budget needs at least 1 MiB and one write slot per namespace"
        DIRTY_MIB=$((DIRTY_MIB / ns_count))
        MAX_PENDING_WRITES=$((MAX_PENDING_WRITES / ns_count))
    fi
fi'''
    add_ns = '    run_rpc nvmf_subsystem_add_ns "$NQN" "$export_bdev" -n "$nsid"'
    # The wrapper generates a fresh UUID on creation. Publish the underlying
    # SSD's NGUID so cache recreation preserves the master's device identity.
    add_cached_ns = '''    if (( READ_CACHE_MIB > 0 )); then
        local nguid
        nguid=$("$RPC" -s "$RPC_SOCKET" bdev_get_bdevs -b "$base_bdev" |
            python3 -c 'import json,sys,uuid; print(uuid.UUID(json.load(sys.stdin)[0]["uuid"]).hex)') || abort "missing base bdev UUID: $base_bdev"
        [[ "$nguid" != 00000000000000000000000000000000 ]] || abort "empty base bdev UUID: $base_bdev"
        run_rpc nvmf_subsystem_add_ns "$NQN" "$export_bdev" -n "$nsid" -g "$nguid"
    else
''' + '    ' + add_ns + '''
    fi'''
    if (patched.count(single_namespace) != 1 or patched.count(add_ns) != 1
            or 'export_bdev="NoFReadCache${nsid}"' not in patched):
        raise SystemExit("unsupported v4 readcache takeover layout for per-SSD namespaces")
    patched = patched.replace(single_namespace, split_budget).replace(add_ns, add_cached_ns)

output.write_text(patched)
output.chmod(0o700)
print(f"Patched takeover script: {source} -> {output} ({mode}; 2 MiB mount, --huge-dir; VFIO verify, PCI sysfs remount-rw)")
PY
bash -n "$2"
