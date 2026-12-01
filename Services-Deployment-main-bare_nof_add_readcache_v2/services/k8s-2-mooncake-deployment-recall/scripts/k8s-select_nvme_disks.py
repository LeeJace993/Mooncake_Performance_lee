#!/usr/bin/env python3
"""Select N unused whole NVMe SSDs for SPDK takeover.

The takeover script independently checks mounts, swap, LVM, md and protected
PCI controllers immediately before binding. This selector fails closed if an
NVMe controller is already bound to vfio-pci; a restart must not silently pick
different disks.
"""

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path


NVME_NAME = re.compile(r"nvme[0-9]+n[0-9]+\Z")
BDF = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]")


def choose_disks(devices, sys_block, pci_devices, count, excluded_bdfs=()):
    eligible = []
    rejected = []
    used_bdfs = set()
    for disk in devices:
        name = disk.get("name", "")
        if not NVME_NAME.fullmatch(name) or disk.get("type") != "disk":
            continue
        if disk.get("children"):
            rejected.append(f"{name}: has partitions/child devices")
            continue
        if disk.get("fstype") or any(disk.get("mountpoints") or []):
            rejected.append(f"{name}: filesystem, mount or swap signature")
            continue
        if str(disk.get("ro", False)).lower() in ("1", "true"):
            rejected.append(f"{name}: read-only")
            continue
        try:
            size = int(disk.get("size") or 0)
        except (TypeError, ValueError):
            rejected.append(f"{name}: invalid size")
            continue
        if size <= 0:
            rejected.append(f"{name}: empty device")
            continue
        path = sys_block / name
        if not path.exists():
            rejected.append(f"{name}: missing sysfs device")
            continue
        holders = path / "holders"
        if holders.exists() and any(holders.iterdir()):
            rejected.append(f"{name}: held by another block device")
            continue
        bdfs = BDF.findall(str(path.resolve()))
        if not bdfs or bdfs[-1] in used_bdfs:
            rejected.append(f"{name}: missing or already selected PCI controller")
            continue
        bdf = bdfs[-1]
        if bdf in excluded_bdfs:
            rejected.append(f"{name}: reserved by an unreleased NoF claim")
            continue
        driver = pci_devices / bdf / "driver"
        if not driver.exists() or driver.resolve().name != "nvme":
            rejected.append(f"{name}: not bound to the nvme driver")
            continue
        used_bdfs.add(bdf)
        eligible.append((bdf, name, size))
    eligible.sort()
    if len(eligible) < count:
        raise ValueError(
            f"need {count} unused whole NVMe SSDs, found {len(eligible)}; "
            f"rejected: {'; '.join(rejected) or 'no whole NVMe devices reported by lsblk'}"
        )
    return eligible[:count]


def reject_existing_vfio_nvme(pci_devices, owned_bdfs=()):
    for path in pci_devices.iterdir():
        cls = path / "class"
        driver = path / "driver"
        if (cls.exists() and cls.read_text().strip().startswith("0x0108") and
                driver.exists() and driver.resolve().name == "vfio-pci" and
                path.name not in owned_bdfs):
            raise ValueError(
                f"NVMe controller {path.name} is already bound to vfio-pci; "
                "inspect or restore it before automatic selection"
            )


def claimed_devices(root, pci_devices, owner_uid, slot):
    """Read claims while the launcher holds the shared host allocation lock."""
    spec = importlib.util.spec_from_file_location(
        "nof_claim_validation", Path(__file__).with_name("nof_nvme_cleanup.py"))
    cleanup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cleanup)
    if not cleanup.UID.fullmatch(owner_uid):
        raise ValueError("invalid NoF allocation owner UID")
    claimed = set()
    for path in sorted((Path(root) / '.nof-nvme').glob('*/*.json')):
        data = json.loads(path.read_text())
        cleanup.validate(data, path.parent.name)
        if data['released']:
            continue
        if (not data.get('shared_allocation') or
                data.get('allocation_root') != str(Path(root))):
            raise ValueError('unrecognized shared NoF claim: ' + str(path))
        if data['namespace_uid'] == owner_uid and data.get('store_slot', 0) == slot:
            raise ValueError('unreleased SSD claim for this namespace/slot; '
                             'stop and clean up the previous target before retrying')
        for item in data['devices']:
            bdf = item['bdf']
            actual = {key: (pci_devices / bdf / key).read_text().strip()
                      for key in cleanup.IDENTITY}
            if actual != {key: item[key] for key in cleanup.IDENTITY}:
                raise ValueError('claimed PCI identity changed: ' + bdf)
            if bdf in claimed:
                raise ValueError('conflicting active SSD claims: ' + bdf)
            claimed.add(bdf)
    return claimed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("count", type=int)
    parser.add_argument("--shared-root", type=Path)
    parser.add_argument("--owner-uid", default="")
    parser.add_argument("--store-slot", type=int, choices=(0, 1), default=0)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count must be positive")
    try:
        pci_devices = Path("/sys/bus/pci/devices")
        excluded = (claimed_devices(args.shared_root, pci_devices,
                                   args.owner_uid, args.store_slot)
                    if args.shared_root else set())
        reject_existing_vfio_nvme(pci_devices, excluded)
        result = subprocess.run(
            ["lsblk", "--json", "--bytes", "--output",
             "NAME,TYPE,FSTYPE,MOUNTPOINTS,RO,SIZE"],
            capture_output=True, text=True, check=True,
        )
        disks = choose_disks(json.loads(result.stdout)["blockdevices"],
                             Path("/sys/block"), pci_devices,
                             args.count, excluded)
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"automatic NVMe selection failed: {exc}", file=sys.stderr)
        return 1
    for bdf, name, size in disks:
        print(f"selected {name} BDF={bdf} size={size}", file=sys.stderr)
    print(",".join(name for _, name, _ in disks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
