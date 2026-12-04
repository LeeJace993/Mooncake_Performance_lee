#!/usr/bin/env python3
"""Prepare node hugepages and optional VFIO over existing root SSH.

Run before creating SPDK Pods. --node is the host-side entry sent over stdin;
it never runs inside a target Pod. No pool is shrunk on service shutdown.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from decimal import Decimal

GIB = 1024 ** 3
PAGE = 2 * 1024 ** 2
SYSFS = Path("/sys/kernel/mm/hugepages")
MOUNT = Path("/dev/hugepages")
LOCK = Path("/run/lock/mooncake-nof-hugepages.lock")
VFIO_SYSFS = Path("/sys")


def run(argv, **kwargs):
    try:
        return subprocess.run(argv, check=True, text=True, capture_output=True,
                              timeout=120, **kwargs).stdout
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("{} exited {}: {}".format(
            argv[0], exc.returncode, (exc.stderr or exc.stdout or "").strip())) from exc


def quantity(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei)?", str(value))
    if not match:
        raise ValueError("unsupported Kubernetes byte quantity: {}".format(value))
    power = ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei").index(match[2] or "")
    return int(Decimal(match[1]) * 1024 ** power)


def inspect_host(gib):
    pools = []
    for path in sorted(SYSFS.glob("hugepages-*kB")):
        pools.append({"name": path.name,
                      "total": int((path / "nr_hugepages").read_text()),
                      "free": int((path / "free_hugepages").read_text()),
                      "reserved": int((path / "resv_hugepages").read_text())})
    pool = next((p for p in pools if p["name"] == "hugepages-2048kB"), None)
    if pool is None:
        raise RuntimeError("node has no 2 MiB hugepage pool")
    for other in pools:
        if other is not pool and (other["free"] < other["total"] or other["reserved"]):
            raise RuntimeError("{} is in use; refusing to release it".format(other["name"]))
    result = subprocess.run(
        ["findmnt", "--mountpoint", str(MOUNT), "--json", "-o", "FSTYPE,OPTIONS"],
        text=True, capture_output=True, timeout=10)
    if result.returncode not in (0, 1):
        raise RuntimeError("findmnt failed: " + result.stderr)
    mounts = json.loads(result.stdout)["filesystems"] if result.returncode == 0 else []
    mount = mounts[0] if mounts else None
    if mount and mount["fstype"] != "hugetlbfs":
        raise RuntimeError("{} has a non-hugetlbfs mount".format(MOUNT))
    correct = bool(mount and "pagesize=2M" in mount["options"].split(","))
    if not correct:
        if MOUNT.exists() and any(MOUNT.iterdir()):
            raise RuntimeError("{} is not empty; refusing to replace its mount".format(MOUNT))
        if mount:
            users = subprocess.run(["fuser", "-m", str(MOUNT)],
                                   text=True, capture_output=True, timeout=10)
            if users.returncode != 1:
                raise RuntimeError("{} is busy or fuser failed".format(MOUNT))
    return {"pools": pools, "mounted": bool(mount), "remount": not correct,
            "pages": max(pool["total"], gib * GIB // PAGE)}


def inspect_vfio():
    core = (VFIO_SYSFS / "module/vfio").is_dir()
    driver = (VFIO_SYSFS / "bus/pci/drivers/vfio-pci").is_dir()
    parameter = next((p for p in (
        VFIO_SYSFS / "module/vfio/parameters/enable_unsafe_noiommu_mode",
        VFIO_SYSFS / "module/vfio_iommu_type1/parameters/enable_unsafe_noiommu_mode"
    ) if p.is_file()), None)
    if core and parameter is None:
        raise RuntimeError("VFIO noiommu parameter missing; check CONFIG_VFIO_NOIOMMU")
    missing = ([] if core else ["vfio"]) + ([] if driver else ["vfio-pci"])
    if missing and not shutil.which("modprobe"):
        raise RuntimeError("node requires modprobe to load " + ", ".join(missing))
    for module in missing:
        # Validate availability without loading modules during the inspect pass.
        run(["modprobe", "--dry-run", module])
    return {"core_ready": core, "driver_ready": driver,
            "noiommu_parameter": str(parameter) if parameter else None,
            "noiommu_enabled": bool(parameter and parameter.read_text().strip().lower()
                                    in ("1", "y", "yes", "true"))}


def prepare_vfio():
    state = inspect_vfio()
    if not state["core_ready"]:
        run(["modprobe", "vfio"])
        state = inspect_vfio()
    if not state["noiommu_parameter"]:
        raise RuntimeError("VFIO noiommu parameter missing after loading vfio")
    if not state["noiommu_enabled"]:
        Path(state["noiommu_parameter"]).write_text("1\n")
    if not state["driver_ready"]:
        run(["modprobe", "vfio-pci"])
    verified = inspect_vfio()
    if not verified["core_ready"] or not verified["driver_ready"] or not verified["noiommu_enabled"]:
        raise RuntimeError("vfio-pci/noiommu verification failed: " + json.dumps(verified))
    return verified


def prepare_host(gib, refresh, vfio=False):
    if os.geteuid() != 0:
        raise RuntimeError("node preparation requires root")
    for command in ("findmnt", "fuser", "mount", "umount", "systemctl"):
        if not shutil.which(command):
            raise RuntimeError("missing node command: " + command)
    # A node lock also serializes rank/recall preparations from different controllers.
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = inspect_host(gib)
        run(["systemctl", "is-active", "kubelet"])
        vfio_state = prepare_vfio() if vfio else None
        changed = False
        for pool in plan["pools"]:
            if pool["name"] != "hugepages-2048kB" and pool["total"]:
                path = SYSFS / pool["name"] / "nr_hugepages"
                path.write_text("0\n")
                if int(path.read_text()) != 0:
                    raise RuntimeError("could not release idle " + pool["name"])
                changed = True
        path = SYSFS / "hugepages-2048kB" / "nr_hugepages"
        if int(path.read_text()) < plan["pages"]:
            path.write_text(str(plan["pages"]) + "\n")
            actual = int(path.read_text())
            if actual < plan["pages"]:
                raise RuntimeError("2 MiB allocation incomplete: {} < {} pages; "
                                   "check free/fragmented node memory".format(actual, plan["pages"]))
            changed = True
        if plan["remount"]:
            if plan["mounted"]:
                run(["umount", str(MOUNT)])
            MOUNT.mkdir(parents=True, exist_ok=True)
            run(["mount", "-t", "hugetlbfs", "-o", "pagesize=2M", "none", str(MOUNT)])
        verified = inspect_host(gib)
        if verified["remount"]:
            raise RuntimeError("2 MiB hugetlbfs mount verification failed")
        if changed or refresh:
            run(["systemctl", "restart", "kubelet"])
            run(["systemctl", "is-active", "kubelet"])
        verified["restarted_kubelet"] = changed or refresh
        if vfio_state is not None:
            verified["vfio"] = vfio_state
        return verified


def node_ready(node):
    return any(c["type"] == "Ready" and c["status"] == "True"
               for c in node.get("status", {}).get("conditions", []))


def check_pod_claims(pods, node, plan):
    clearing = any(p["total"] for p in plan["pools"] if p["name"] != "hugepages-2048kB")
    for pod in pods:
        if pod.get("spec", {}).get("nodeName") != node:
            continue
        if pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            continue
        name = pod["metadata"]["namespace"] + "/" + pod["metadata"]["name"]
        containers = pod["spec"].get("containers", []) + pod["spec"].get("initContainers", [])
        if clearing:
            for container in containers:
                resources = container.get("resources", {})
                for resource in (resources.get("requests", {}), resources.get("limits", {})):
                    if any(k.startswith("hugepages-") and k != "hugepages-2Mi" and quantity(v)
                           for k, v in resource.items()):
                        raise RuntimeError(name + " claims non-2Mi hugepages; refusing to release its pool")
        if plan["remount"] and pod.get("status", {}).get("phase") in ("Running", "Unknown"):
            for volume in pod["spec"].get("volumes", []):
                path = volume.get("hostPath", {}).get("path", "").rstrip("/")
                if "hostPath" in volume and (path in ("", "/dev", str(MOUNT)) or
                                             path.startswith(str(MOUNT) + "/")):
                    raise RuntimeError(name + " has the old hugepage mount; stop that workload "
                                       "before preparing nodes, then recreate its Pods")


def projected_node_gib(pods, node, args):
    """Budget current claims plus the configured replacement and paired MP.

    The auto forecast covers 3 targets, 8 MP clients (2Gi each), 2 masters
    (1Gi each), and 2Gi margin. Actual larger peer/MP/other claims are added.
    Only hugepages are counted; CPU and ordinary memory are untouched.
    """
    if not getattr(args, "target_namespace", None):
        return args.gib
    groups = dict(own=0, peer=0, client=0, master=0, other=0)
    for pod in pods:
        spec = pod.get("spec", {})
        if spec.get("nodeName") != node or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            continue
        # Sum init claims conservatively too, including restartable sidecars.
        claimed = 0
        for c in spec.get("containers", []) + spec.get("initContainers", []):
            r = c.get("resources", {})
            claimed += quantity(r.get("requests", {}).get("hugepages-2Mi",
                                r.get("limits", {}).get("hugepages-2Mi", "0")))
        claimed += quantity(spec.get("overhead", {}).get("hugepages-2Mi", "0"))
        meta = pod.get("metadata", {})
        app = meta.get("labels", {}).get("app")
        if app == "mooncake-store":
            key = "own" if meta.get("namespace") == args.target_namespace else "peer"
        elif app == "mooncake-benchmark":
            key = "client"
        elif app == "mooncake-master":
            key = "master"
        else:
            key = "other"
        groups[key] += claimed
    own = max(groups["own"], args.target_count * args.target_gib * GIB)
    peer = max(groups["peer"], max(0, 3 - args.target_count) * args.target_gib * GIB)
    required = own + peer + max(groups["client"], 16 * GIB) + max(groups["master"], 2 * GIB)
    required += groups["other"] + 2 * GIB
    return max(args.gib, (required + GIB - 1) // GIB)


def prepare_cluster(args):
    source = Path(__file__).read_text()
    # Same root SSH access already used by k8s-1 image distribution.
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]

    def remote(ip, gib, inspect=False, refresh=False):
        command = ["python3", "-", "--node", "--gib", str(gib)]
        if getattr(args, "vfio", False):
            command.append("--vfio")
        if inspect:
            command.append("--inspect")
        if refresh:
            command.append("--refresh-kubelet")
        return json.loads(run(ssh + ["root@" + ip, shlex.join(command)], input=source))

    nodes = json.loads(run(["kubectl", "get", "nodes", "-o", "json"]))["items"]
    nodes = [n for n in nodes if int(n.get("status", {}).get("capacity", {}).get(
        "unifiedbus.com/ub_net_device", "0")) > 0]
    if not nodes:
        raise RuntimeError("no Kubernetes nodes advertise URMA devices")
    # Inspect the whole set before changing the first node.
    plans = []
    pods = json.loads(run(["kubectl", "get", "pods", "-A", "-o", "json"]))["items"]
    for node in nodes:
        name = node["metadata"]["name"]
        if not node_ready(node):
            raise RuntimeError(name + " is not Ready")
        ip = next(a["address"] for a in node["status"]["addresses"] if a["type"] == "InternalIP")
        gib = projected_node_gib(pods, name, args)
        plan = remote(ip, gib, inspect=True)
        check_pod_claims(pods, name, plan)
        plans.append((name, ip, plan, gib))
        print("[hugepages] {}: target={} x 2MiB, replace_mount={}".format(
            name, plan["pages"], plan["remount"]), flush=True)
    for name, ip, plan, gib in plans:
        # Recheck claims immediately before touching each node.
        pods = json.loads(run(["kubectl", "get", "pods", "-A", "-o", "json"]))["items"]
        updated_gib = projected_node_gib(pods, name, args)
        if updated_gib > gib:
            gib = updated_gib
            plan = remote(ip, gib, inspect=True)
        check_pod_claims(pods, name, plan)
        node = json.loads(run(["kubectl", "get", "node", name, "-o", "json"]))
        needed = plan["pages"] * PAGE
        refresh = quantity(node["status"].get("allocatable", {}).get("hugepages-2Mi", "0")) < needed
        result = remote(ip, gib, refresh=refresh)
        needed = result["pages"] * PAGE
        deadline = time.monotonic() + args.timeout
        while True:
            node = json.loads(run(["kubectl", "get", "node", name, "-o", "json"]))
            available = quantity(node["status"].get("allocatable", {}).get("hugepages-2Mi", "0"))
            if node_ready(node) and available >= needed:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("{}: kubelet hugepages-2Mi allocatable={} < {} bytes "
                                   "or node not Ready".format(name, available, needed))
            time.sleep(3)
        print("[hugepages] {}: Ready, allocatable={} GiB, kubelet_restarted={}".format(
            name, available // GIB, result["restarted_kubelet"]), flush=True)
        if getattr(args, "vfio", False):
            if not result.get("vfio", {}).get("driver_ready") or not result["vfio"]["noiommu_enabled"]:
                raise RuntimeError(name + ": node VFIO prerequisites not verified")
            print("[vfio] {}: vfio-pci ready, noiommu enabled".format(name), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gib", type=int, default=28)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--vfio", action="store_true", help="prepare VFIO/noiommu for NVMe targets")
    parser.add_argument("--target-namespace", help="namespace being deployed; enables live-claim auto sizing")
    parser.add_argument("--target-count", type=int, default=0, help="target Pods per node in this Service")
    parser.add_argument("--target-gib", type=int, default=0, help="calculated hugepages per target Pod")
    parser.add_argument("--node", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inspect", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--refresh-kubelet", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.gib <= 1048576 or args.timeout < 1:
        parser.error("gib must be positive (at most 1048576), timeout must be positive")
    if args.target_namespace and (args.target_count not in (1, 2) or not 1 <= args.target_gib <= 1048576):
        parser.error("target namespace requires target-count=1/2 and positive target-gib")
    if args.node:
        if args.inspect:
            result = inspect_host(args.gib)
            if args.vfio:
                result["vfio"] = inspect_vfio()
        else:
            result = prepare_host(args.gib, args.refresh_kubelet, args.vfio)
        print(json.dumps(result))
    else:
        prepare_cluster(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, StopIteration, subprocess.SubprocessError) as exc:
        print("[hugepages] preparation failed: {}".format(exc), file=sys.stderr)
        sys.exit(1)
