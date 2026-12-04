"""Exercise target launchers with fake SPDK RPC; never bind real disks."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
NQN = "nqn.2026-01.io.spdk:urma-gpu-test"
GIB = 1024 ** 3


class TargetCapacityTests(unittest.TestCase):
    def run_target(self, mode, capacities, bdev_mode="nvme", disk_count=None,
                   malformed=None, slot=0, slot_bytes=1048576, transport_override=None):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            scripts = work / "scripts"
            scripts.mkdir()
            spdk = work / "spdk"
            (spdk / "bin").mkdir(parents=True)
            (spdk / "scripts").mkdir()
            source = ROOT / f"services/k8s-2-mooncake-deployment-{mode}/scripts"
            text = (source / "k8s-run_mooncake_nof_target.sh").read_text()
            text = text.replace("BIN=/home/Mooncake/outputs/bin", f"BIN={work}/bin")
            text = text.replace("SPDK=/home/mooncake/spdk", f"SPDK={spdk}")
            text = text.replace("/home/mooncake/scripts", str(scripts))
            text = text.replace("/opt/spdk", str(work / "opt-spdk"))
            text = text.replace("/tmp/nof-target-registered", str(work / "ready"))
            text = text.replace("/tmp/target_nvme_takeover_patched.sh", str(work / "patched.sh"))
            text = text.replace("/var/log/mooncake/store", str(work / "logs"))
            text = text.replace("/var/lib/mooncake/nof-nvme-claims", str(work / "claims"))
            text = text.replace("/tmp/nvmf_tgt.log", str(work / "nvmf_tgt.log"))
            text = text.replace('do sleep 5; done', 'do sleep 0.02; done')
            launcher = scripts / "launch.sh"
            launcher.write_text(text)

            def executable(path, content):
                path.write_text(content)
                path.chmod(0o700)

            (scripts / "nof_iobuf_profile.py").write_text((source / "nof_iobuf_profile.py").read_text())

            # Capacity fixtures run a fake target on arbitrary local hardware.
            # Affinity/daemon tracking are exercised separately by v2 CPU tests.
            (scripts / "nof_cpu_isolation.py").write_text(
                'import os,sys\n'
                'if sys.argv[1]=="exec":\n'
                ' command=sys.argv[sys.argv.index("--")+1:]\n'
                ' os.environ["NOF_CPU_BOUND_GROUP"]=sys.argv[sys.argv.index("--group")+1]\n'
                ' os.execvp(command[0],command)\n'
                'elif sys.argv[1]=="reactors": print("0xfc")\n')

            executable(scripts / "k8s-mooncake_common.sh",
                       'export_urma_device() { export URMA_DEVICE=udmac0d1e3; }\n'
                       'export_nof_urma_env() { :; }\n')
            executable(scripts / "k8s-select_nvme_disks.py",
                       'import json,os,sys\nfrom pathlib import Path\n'
                       'Path(os.environ["TEST_SELECTION"]).write_text(json.dumps(sys.argv[1:]))\n'
                       'print(",".join("nvme%dn1" % i for i in range(int(sys.argv[1]))))\n')
            # Use the real ownership recorder with fake PCI devices. Capacity
            # tests must never write to host sysfs or bind physical SSDs.
            pci, block = work / "pci", work / "block"
            pci.mkdir()
            block.mkdir()
            driver = work / "drivers/nvme"
            driver.mkdir(parents=True)
            for i in range(disk_count or len(capacities)):
                dev = pci / f"0000:{0x30+i:02x}:00.0"
                dev.mkdir()
                for key, value in {"class": "0x010802", "vendor": "0x19e5", "device": "0x3755"}.items():
                    (dev / key).write_text(value)
                (dev / "driver").symlink_to(driver)
                (block / f"nvme{i}n1").symlink_to(dev)
            helper = (source / "nof_nvme_cleanup.py").read_text()
            helper = helper.replace("Path('/sys/bus/pci/devices')", f"Path({str(pci)!r})")
            helper = helper.replace("Path('/sys/block')", f"Path({str(block)!r})")
            helper = helper.replace("'/var/log/mooncake/store'", repr(str(work / "logs")))
            (scripts / "nof_nvme_cleanup.py").write_text(helper)
            executable(scripts / "k8s-patch_target_nvme_takeover.sh",
                       '#!/bin/bash\ncp "$1" "$2"\n')
            executable(spdk / "bin/nvmf_tgt", '#!/bin/sh\nexit 0\n')
            executable(spdk / "target_nvme_takeover.sh",
                       '#!/bin/bash\n# NOF_TARGET_NQN effective_max_io_size\n'
                       'SKIP_VFIO_RESTORE="${NOF_SKIP_VFIO_RESTORE:-0}"\n'
                       'printf "%s\\n" "$TEST_TARGET_PID" > "$NOF_TARGET_PIDFILE"\n'
                       'printf "TAKEOVER_ARG=%s\\n" "$@"\n')

            bdevs = [{"name": f"disk{i}", "block_size": 4096, "num_blocks": size // 4096}
                     for i, size in enumerate(capacities, 1)]
            namespaces = [{"nsid": i, "bdev_name": f"disk{i}"}
                          for i in range(1, len(capacities) + 1)]
            if malformed:
                malformed(namespaces, bdevs)
            fixture = work / "rpc.json"
            transport = {"trtype": "URMA", "max_io_size": 8388608,
                         "effective_max_io_size": slot_bytes,
                         "iobuf_small_bufsize": 8192, "iobuf_large_bufsize": slot_bytes}
            if transport_override is not None:
                transport.update(transport_override)
            fixture.write_text(json.dumps({
                "nvmf_get_transports": [transport],
                "nvmf_get_subsystems": [{"nqn": NQN, "namespaces": namespaces}],
                "bdev_get_bdevs": bdevs}))
            executable(spdk / "scripts/rpc.py",
                       '#!/usr/bin/env python3\nimport json,os,sys\n'
                       'data=json.load(open(os.environ["TEST_RPC"]))\n'
                       'print(json.dumps(data.get(sys.argv[3], [])))\n')
            (work / "bin").mkdir()
            executable(work / "bin/nof_register",
                       '#!/usr/bin/env python3\nimport json,os,sys\n'
                       'with open(os.environ["TEST_REGISTRATIONS"], "a") as f:\n'
                       ' f.write(json.dumps(sys.argv[1:])+"\\n")\n')
            target = subprocess.Popen(["sleep", "30"])
            env = dict(os.environ, POD_IP="198.51.100.17", MASTER_ENDPOINT="master:17701",
                       NOF_NVME_OWNER_UID="11111111-1111-1111-1111-111111111111",
                       POD_UID="22222222-2222-2222-2222-222222222222",
                       BDEV_MODE=bdev_mode, SSD_COUNT=str(disk_count or len(capacities)),
                       DISKS_PER_POD=str(disk_count or len(capacities)), STORE_SLOT=str(slot),
                       TARGET_CAPACITY_BYTES=str(100 * GIB),
                       NOF_IOBUF_LARGE_BUFSIZE=str(slot_bytes),
                       NOF_TARGET_PIDFILE=str(work / "target.pid"),
                       NOF_TARGET_RPC_SOCKET=str(work / "spdk.sock"),
                       TEST_TARGET_PID=str(target.pid), TEST_RPC=str(fixture),
                       TEST_SELECTION=str(work / "selection.json"),
                       TEST_REGISTRATIONS=str(work / "registrations.jsonl"))
            process = subprocess.Popen(["bash", str(launcher)], env=env,
                                       text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 3
                while process.poll() is None and not (work / "ready").exists():
                    if time.monotonic() > deadline:
                        self.fail("target launcher neither became ready nor exited")
                    time.sleep(0.01)
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                output, errors = process.communicate(timeout=6)
                if target.poll() is None:
                    target.terminate()
                target.wait(timeout=2)
            rows = work / "registrations.jsonl"
            registrations = [json.loads(row) for row in rows.read_text().splitlines()] if rows.exists() else []
            log_link = work / "nvmf_tgt.log"
            if (work / "ready").exists():
                self.assertTrue(log_link.is_symlink())
                self.assertTrue(log_link.resolve().is_relative_to(work / "logs"))
            selection = work / "selection.json"
            selected_args = json.loads(selection.read_text()) if selection.exists() else None
            return registrations, selected_args, (work / "ready").exists(), output + errors

    def test_rank_registers_one_namespace_per_ssd(self):
        # No -R: each of the 7 rank SSDs becomes its own NoF segment.
        capacities = [3840755982336] * 6 + [7681501126656]
        rows, selection, ready, logs = self.run_target("rank", capacities, disk_count=7)
        self.assertTrue(ready, logs)
        self.assertEqual([int(row[-1]) for row in rows], capacities)
        self.assertEqual([row[1] for row in rows], [str(i) for i in range(1, 8)])
        self.assertEqual(selection[0], "7")
        self.assertIn("--shared-root", selection)
        self.assertEqual(selection[-2:], ["--store-slot", "0"])
        self.assertNotIn("TAKEOVER_ARG=-R", logs)

    def test_recall_registers_one_namespace_per_ssd(self):
        # Two Store Pods per node, 2 SSDs each -> 4 segments/node.
        capacities = [3840755982336, 3840755982336]
        for slot in (0, 1):
            with self.subTest(slot=slot):
                rows, selection, ready, logs = self.run_target(
                    "recall", capacities, disk_count=2, slot=slot)
                self.assertTrue(ready, logs)
                self.assertEqual([int(row[-1]) for row in rows], capacities)
                self.assertEqual([row[1] for row in rows], ["1", "2"])
                self.assertEqual(selection[0], "2")
                self.assertIn("--shared-root", selection)
                self.assertEqual(selection[-2:], ["--store-slot", str(slot)])
                self.assertNotIn("TAKEOVER_ARG=-R", logs)

    def test_service_variables_encode_eleven_segments_per_node(self):
        rank = json.loads((ROOT / 'services/k8s-2-mooncake-deployment-rank/service.json').read_text())['variables']
        recall = json.loads((ROOT / 'services/k8s-2-mooncake-deployment-recall/service.json').read_text())['variables']
        self.assertEqual(int(rank['SSD_COUNT']) + int(recall['SSD_COUNT']), 11)
        for variables in (rank, recall):
            self.assertNotIn('NOF_RAID_STRIP_KIB', variables)
            self.assertEqual(variables['SSD_COUNT'], variables['VSEGMENT_MEMBER_COUNT'])

    def test_null_registers_actual_bdev_capacity_too(self):
        for mode in ("rank", "recall"):
            with self.subTest(mode=mode):
                rows, _, ready, logs = self.run_target(mode, [1024 * GIB], bdev_mode="null")
                self.assertTrue(ready, logs)
                self.assertEqual(int(rows[0][-1]), 1024 * GIB)

    def test_profiles_check_actual_negotiated_size_before_registration(self):
        for mode in ("rank", "recall"):
            for slot_bytes in (131072, 262144, 524288, 1048576, 8388608):
                with self.subTest(mode=mode, slot_bytes=slot_bytes):
                    rows, _, ready, logs = self.run_target(mode, [32*GIB], slot_bytes=slot_bytes)
                    self.assertTrue(ready, logs)
                    self.assertEqual(len(rows), 1)
            for mismatch in ({"effective_max_io_size": 8388608},
                             {"effective_max_io_size": None},
                             {"iobuf_large_bufsize": 262144}):
                rows, _, ready, logs = self.run_target(
                    mode, [32*GIB], slot_bytes=1048576, transport_override=mismatch)
                self.assertFalse(ready, logs)
                self.assertEqual(rows, [], logs)
                self.assertIn("v4 SPDK mismatch", logs)

    def test_multi_disk_takeover_never_builds_raid(self):
        # VSegment handles striping; the target must pass every disk through
        # as its own namespace and never aggregate them behind URMA_RAID0.
        for mode in ("rank", "recall"):
            for disk_count in (2, 7):
                with self.subTest(mode=mode, disk_count=disk_count):
                    capacities = [(32 + i) * GIB for i in range(disk_count)]
                    _, _, ready, logs = self.run_target(
                        mode, capacities, disk_count=disk_count)
                    self.assertTrue(ready, logs)
                    self.assertIn("TAKEOVER_ARG=-d\n", logs)
                    self.assertNotIn("TAKEOVER_ARG=-R\n", logs)
                    self.assertNotIn("TAKEOVER_ARG=--stripe-kib\n", logs)

    def test_invalid_namespace_inventory_never_registers_partial_capacity(self):
        cases = {
            "missing_bdev": lambda ns, bdevs: bdevs.pop(),
            "zero_capacity": lambda ns, bdevs: bdevs[-1].update(num_blocks=0),
            "missing_namespace": lambda ns, bdevs: ns.pop(),
        }
        for mode in ("rank", "recall"):
            for name, mutate in cases.items():
                with self.subTest(mode=mode, error=name):
                    capacities = [32 * GIB]
                    rows, _, ready, logs = self.run_target(mode, capacities, malformed=mutate)
                    self.assertFalse(ready, logs)
                    self.assertEqual(rows, [], logs)


class DiskSelectionTests(unittest.TestCase):
    def test_smaller_unused_disks_are_selected_but_system_and_busy_disks_are_not(self):
        for mode in ("rank", "recall"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                spec = importlib.util.spec_from_file_location(
                    "selector", ROOT / f"services/k8s-2-mooncake-deployment-{mode}/scripts/k8s-select_nvme_disks.py")
                selector = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(selector)
                root = Path(tmp)
                block = root / "block"
                block.mkdir()
                pci = root / "pci"
                pci.mkdir()
                devices = []
                for i in range(5):
                    name = f"nvme{i}n1"
                    controller = pci / f"0000:0{i}:00.0"
                    namespace = controller / name
                    (namespace / "holders").mkdir(parents=True)
                    (controller / "driver").symlink_to(root / "nvme", target_is_directory=True)
                    (root / "nvme").mkdir(exist_ok=True)
                    (block / name).symlink_to(namespace, target_is_directory=True)
                    devices.append({"name": name, "type": "disk", "size": 32 * GIB})
                devices[0]["children"] = [{"name": "nvme0n1p1", "mountpoints": ["/"]}]
                devices[1]["fstype"] = "LVM2_member"
                devices[2]["ro"] = True
                (block / "nvme3n1" / "holders/dm-0").touch()
                disks = selector.choose_disks(devices, block, pci, 1)
                self.assertEqual([disk[1] for disk in disks], ["nvme4n1"])
                with self.assertRaisesRegex(ValueError, "need 2 unused whole NVMe SSDs, found 1") as error:
                    selector.choose_disks(devices, block, pci, 2)
                self.assertIn("nvme0n1: has partitions", str(error.exception))
                self.assertIn("nvme3n1: held by another block device", str(error.exception))
                self.assertNotIn("of at least", str(error.exception))


if __name__ == "__main__":
    unittest.main()
