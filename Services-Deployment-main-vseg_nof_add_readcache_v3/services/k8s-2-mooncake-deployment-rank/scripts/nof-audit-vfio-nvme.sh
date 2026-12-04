#!/usr/bin/env bash
# Read-only audit: which NVMe controllers are still bound to vfio-pci?
# Safe to run repeatedly. Writes nothing under /sys, kills nothing.
#
# Usage (on any host that can reach the nodes over root SSH):
#   bash nof-audit-vfio-nvme.sh 198.51.100.8
#   bash nof-audit-vfio-nvme.sh 198.51.100.8 198.51.100.9 198.51.100.10
#
# A node is "clean" when VFIO_NVME=0. Any other value means a previous
# SPDK takeover was never released on that node.
set -uo pipefail

NODES="${*:-}"
if [[ -z "$NODES" ]]; then
    echo "usage: $0 <host> [host ...]" >&2
    exit 2
fi

read -r -d '' PROBE <<'EOS'
nvme_total=0
vfio_nvme=0
vfio_list=""
override_list=""
for d in /sys/bus/pci/devices/*; do
    [ "$(cat "$d/class" 2>/dev/null)" = "0x010802" ] || continue
    bdf="$(basename "$d")"
    nvme_total=$((nvme_total + 1))
    drv="$(basename "$(readlink -f "$d/driver" 2>/dev/null)" 2>/dev/null)"
    if [ "$drv" = "vfio-pci" ]; then
        vfio_nvme=$((vfio_nvme + 1))
        vfio_list="$vfio_list $bdf"
    fi
    ov="$(cat "$d/driver_override" 2>/dev/null)"
    [ -n "$ov" ] && [ "$ov" != "(null)" ] && override_list="$override_list $bdf=$ov"
done
vfio_fd=""
for p in /proc/[0-9]*; do
    ls -l "$p/fd" 2>/dev/null | grep -q vfio && vfio_fd="$vfio_fd $p"
done
printf 'NVME_TOTAL=%s VFIO_NVME=%s\n' "$nvme_total" "$vfio_nvme"
printf 'VFIO_BDFS=%s\n' "${vfio_list:- none}"
printf 'DRIVER_OVERRIDE=%s\n' "${override_list:- none}"
printf 'VFIO_FD_HOLDERS=%s\n' "${vfio_fd:- none}"
EOS

printf '%-16s %10s %12s %8s\n' NODE IP VFIO_NVME STATUS
dirty=0
for node in $NODES; do
    out="$(ssh -T -o BatchMode=yes -o ConnectTimeout=10 "root@$node" "$PROBE" 2>&1)"
    if [[ $? -ne 0 ]]; then
        printf '%-16s %10s %12s %8s\n' "$node" - - "SSH_FAIL"
        dirty=1
        continue
    fi
    vfio="$(sed -n 's/^NVME_TOTAL=.* VFIO_NVME=//p' <<<"$out")"
    status="CLEAN"
    if [[ "${vfio:-0}" != "0" ]]; then
        status="DIRTY"
        dirty=1
    fi
    printf '%-16s %10s %12s %8s\n' "$node" "$node" "${vfio:-?}" "$status"
    [[ "$status" == "DIRTY" ]] && sed -n 's/^\(VFIO_BDFS\|DRIVER_OVERRIDE\|VFIO_FD_HOLDERS\)=/  \1=/' <<<"$out"
done

echo
if [[ "$dirty" -eq 0 ]]; then
    echo "所有节点无 vfio-pci 残留 NVMe。"
else
    echo "存在未归还的节点（见上）。归还属于写操作，先确认 VFIO_FD_HOLDERS= none 再动手。"
fi
exit "$dirty"
