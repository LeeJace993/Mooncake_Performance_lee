"""Run the real master launcher with fake discovery, health checks and binary."""
import json
from itertools import product
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MasterUrmaSelectionTests(unittest.TestCase):
    def test_master_uses_reported_device_instead_of_first_dev_filename(self):
        for mode, choice in product(("rank", "recall"), ("bond", "raw")):
            with self.subTest(mode=mode, choice=choice), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                scripts = ROOT / ("services/k8s-2-mooncake-deployment-" + mode) / "scripts"
                for source in scripts.iterdir():
                    if source.is_file():
                        shutil.copy(source, work / source.name)
                devices = work / "uburma"
                devices.mkdir()
                for name in ("bonding_dev_1", "bonding_dev_54"):
                    (devices / name).symlink_to("/dev/null")
                admin = work / "urma_admin"
                admin.write_text('#!/bin/sh\nprintf "num ubep_dev tp_type eid link\\n'
                                 '0 bonding_dev_54 UB eid0 4245:0036 ACTIVE\\n'
                                 '1 udmac0d1e3 UB eid12 0000:0003 ACTIVE\\n"\n')
                admin.chmod(0o700)
                # No network/cluster access: exercise only the launcher's device/env wiring.
                timeout = work / "timeout"
                timeout.write_text('#!/bin/sh\nprintf "127.0.0.1 STREAM etcd\\n"\n')
                timeout.chmod(0o700)
                etcdctl = work / "etcdctl"
                etcdctl.write_text('#!/bin/sh\necho healthy\n')
                etcdctl.chmod(0o700)
                binary = work / "master"
                binary.write_text('#!/usr/bin/env python3\nimport json,os\n'
                                  'print(json.dumps({k:os.environ.get(k) for k in '
                                  '("URMA_DEVICE","SPDK_URMA_DEV_NAME","MC_YLT_URMA_DEVICE",'
                                  '"MC_EID_INDEX","MC_YLT_URMA_EID_INDEX","SPDK_URMA_EID_INDEX",'
                                  '"MC_URMA_SET_BONDING_MODE",'
                                  '"SPDK_URMA_NUMA_AFFINITY_ENABLE",'
                                  '"SPDK_URMA_ELECTRICAL_NETWORK_ENABLE")}))\n')
                binary.chmod(0o700)
                launcher = work / "k8s-run_mooncake_store_master_ha.sh"
                text = launcher.read_text().replace(
                    'MOONCAKE_MASTER="/home/Mooncake/outputs/bin/mooncake_master"',
                    'MOONCAKE_MASTER="' + str(binary) + '"')
                text = text.replace('export MC_LOG_DIR="/var/log/mooncake/master"',
                                    'export MC_LOG_DIR="' + str(work / "logs") + '"')
                launcher.write_text(text)
                env = dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"],
                           NOF_UBURMA_DIR=str(devices), urma_dev=choice, URMA_DEVICE="",
                           MC_EID_INDEX="0", MC_URMA_SET_BONDING_MODE="on",
                           POD_NAME="master-test", POD_IP="198.51.100.30", NODE_NAME="master")
                result = subprocess.run(["bash", str(launcher)], env=env, text=True,
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                selected = json.loads(result.stdout.splitlines()[-1])
                device = "bonding_dev_54" if choice == "bond" else "udmac0d1e3"
                eid = "0" if choice == "bond" else "12"
                self.assertEqual(selected, {"URMA_DEVICE": device,
                                            "SPDK_URMA_DEV_NAME": device,
                                            "MC_YLT_URMA_DEVICE": device,
                                            "MC_EID_INDEX": eid,
                                            "MC_YLT_URMA_EID_INDEX": eid,
                                            "SPDK_URMA_EID_INDEX": eid,
                                            "MC_URMA_SET_BONDING_MODE": "on" if choice == "bond" else None,
                                            "SPDK_URMA_NUMA_AFFINITY_ENABLE": "1" if choice == "bond" else "0",
                                            "SPDK_URMA_ELECTRICAL_NETWORK_ENABLE": "false"})


if __name__ == "__main__":
    unittest.main()
