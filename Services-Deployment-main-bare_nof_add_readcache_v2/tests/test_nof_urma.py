"""Exercise device selection and the actual Service/MP shell entry points."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "services/k8s-2-mooncake-deployment-rank/scripts"


class UrmaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.devices = self.root / "devices"
        self.devices.mkdir()
        # Reproduce the reported mismatch: only one raw character node, while
        # liburma/urma_admin reports additional provider-created logical devices.
        (self.devices / "udmac0d1e2").symlink_to("/dev/null")
        self.report = self.root / "devices.txt"
        self.report.write_text("num ubep_dev tp_type eid link\n"
                               "0 bonding_dev_10 UB eid0 4245:000a ACTIVE\n"
                               "1 bonding_dev_2 UB eid0 4245:0002 ACTIVE\n"
                               "2 udmac0d1e3 UB eid12 0000:0003 ACTIVE\n"
                               "3 udmac0d1e2 UB eid12 0000:0002 ACTIVE\n"
                               "4 bonding_dev_2 UB eid0 4245:0002 ACTIVE\n")
        admin = self.root / "urma_admin"
        admin.write_text('#!/bin/sh\n[ "$*" = "show --all" ] || exit 2\ncat ' +
                         shlex.quote(str(self.report)) + '\n')
        admin.chmod(0o700)
        env = patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)









    def test_common_shell_uses_the_same_dynamic_selector(self):
        result = subprocess.run(
            ["bash", "-ec", 'source "$1"; export_urma_device; echo "$URMA_DEVICE"',
             "_", str(SCRIPTS / "k8s-mooncake_common.sh")],
            env=dict(os.environ, URMA_DEVICE="", urma_dev="bond"),
            text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.splitlines()[-1], "bonding_dev_2")

    def test_common_shell_rejects_missing_bond_instead_of_falling_back(self):
        self.report.write_text("num dev transport_type\n0 udma0 UB\n")
        result = subprocess.run(
            ["bash", "-ec", 'source "$1"; export_urma_device',
             "_", str(SCRIPTS / "k8s-mooncake_common.sh")],
            env=dict(os.environ, URMA_DEVICE="", urma_dev="bond"),
            text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("none selectable", result.stderr)

    def test_common_shell_ignores_down_and_empty_eid_devices(self):
        self.report.write_text("num ubep_dev tp_type eid link\n"
                               "0 bonding_dev_0 UB ACTIVE\n"
                               "1 bonding_dev_1 UB eid0 4245:0001 DOWN\n"
                               "2 bonding_dev_2 UB eid0 4245:0002 ACTIVE\n")
        result = subprocess.run(
            ["bash", "-ec", 'source "$1"; export_urma_device; echo "$URMA_DEVICE"',
             "_", str(SCRIPTS / "k8s-mooncake_common.sh")],
            env=dict(os.environ, URMA_DEVICE="", urma_dev="bond"),
            text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.strip(), "bonding_dev_2")

    def test_common_shell_rejects_fixed_device_of_wrong_type(self):
        result = subprocess.run(
            ["bash", "-ec", 'source "$1"; export_urma_device',
             "_", str(SCRIPTS / "k8s-mooncake_common.sh")],
            env=dict(os.environ, URMA_DEVICE="udmac0d1e2", urma_dev="bond"),
            text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a reported bond device", result.stderr)




    def test_service_shell_keeps_exports_in_the_parent(self):
        command = ('source "$1"; export_urma_device; export_nof_urma_env; '
                   'python3 -c \'import os,json; print(json.dumps({k:os.environ[k] '
                   'for k in ("URMA_DEVICE","SPDK_URMA_DEV_NAME","SPDK_URMA_BONDING_BALANCE")}))\'')
        result = subprocess.run(["bash", "-ec", command, "_", str(SCRIPTS / "k8s-mooncake_common.sh")],
                                env=dict(os.environ),
                                text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), {
            "URMA_DEVICE": "bonding_dev_2", "SPDK_URMA_DEV_NAME": "bonding_dev_2",
            "SPDK_URMA_BONDING_BALANCE": "1"})

    def test_service_json_variable_selects_bond_or_raw_without_extra_config(self):
        for mode in ("rank", "recall"):
            service = ROOT / ("services/k8s-2-mooncake-deployment-" + mode)
            variables = json.loads((service / "service.json").read_text())["variables"]
            self.assertIn(variables["urma_dev"], ("bond", "raw"))
            self.assertNotIn("NOF_NODE_SSH_USER", variables)
            self.assertNotIn("NOF_NODE_SSH_KEY", variables)
            for choice, expected in (("bond", "bonding_dev_2"), ("raw", "udmac0d1e2")):
                result = subprocess.run(
                    ["bash", "-ec", 'source "$1"; export_urma_device; export_nof_urma_env; '
                     'echo "$URMA_DEVICE $SPDK_URMA_BONDING_BALANCE '
                     '$SPDK_URMA_BONDING_MULTIPATH_ENABLE $SPDK_URMA_NUMA_AFFINITY_ENABLE '
                     '$SPDK_URMA_ELECTRICAL_NETWORK_ENABLE"',
                     "_", str(service / "scripts/k8s-mooncake_common.sh")],
                    env=dict(os.environ, urma_dev=choice, URMA_DEVICE=""),
                    text=True, capture_output=True, check=True)
                balance = int(choice == "bond")
                self.assertEqual(result.stdout.strip(), f"{expected} {balance} 0 {balance} false")

    def test_raw_selection_keeps_eid_and_clears_inherited_bond_settings(self):
        self.report.write_text("0 udmac0d1e1 UB ACTIVE\n"
                               "1 udmac0d1e1 UB eid0 0000:0001 DOWN\n"
                               "2 udmac0d1e2 UB eid78 0000:0078 ACTIVE\n"
                               "3 udmac0d1e2 UB eid45 0000:0045 ACTIVE\n"
                               "4 udmac0d1e2 UB eid12 0000:0012 ACTIVE\n"
                               "5 udmac0d1e2 UB bad0 0000:0000 ACTIVE\n"
                               "6 udmac0d1e3 UB eid7 0000:0007 ACTIVE\n")
        keys = ("URMA_DEVICE", "MC_EID_INDEX", "MC_YLT_URMA_EID_INDEX",
                "SPDK_URMA_EID_INDEX", "MC_URMA_BONDING_MULTIPATH_ENABLE",
                "MC_UB_NUMA_AFFINITY_ENABLE", "MC_URMA_SET_BONDING_MODE",
                "MC_URMA_BONDING_BALANCE", "MC_URMA_ACTIVE_PORT", "MC_UB_NUMA_NODES",
                "SPDK_URMA_BONDING_BALANCE", "SPDK_URMA_TRANS_MODE")
        command = ('source "$1"; export_urma_device; export_nof_urma_env; '
                   'python3 -c ' + shlex.quote(
                       'import os,json; print(json.dumps({k:os.environ.get(k) for k in '
                       + repr(keys) + '}))'))
        for mode in ("rank", "recall"):
            for fixed, expected, eid in (("", "udmac0d1e2", "12"),
                                          ("udmac0d1e3", "udmac0d1e3", "7")):
                with self.subTest(mode=mode, fixed=fixed):
                    script = ROOT / f"services/k8s-2-mooncake-deployment-{mode}/scripts/k8s-mooncake_common.sh"
                    env = dict(os.environ, urma_dev="raw", URMA_DEVICE=fixed,
                               MC_EID_INDEX="0", MC_URMA_SET_BONDING_MODE="on",
                               MC_URMA_BONDING_BALANCE="1", MC_URMA_ACTIVE_PORT="0",
                               MC_UB_NUMA_NODES="0", SPDK_URMA_TRANS_MODE="RC")
                    result = subprocess.run(["bash", "-ec", command, "_", str(script)],
                                            env=env, text=True, capture_output=True, check=True)
                    value = json.loads(result.stdout)
                    self.assertEqual(value["URMA_DEVICE"], expected)
                    for key in ("MC_EID_INDEX", "MC_YLT_URMA_EID_INDEX", "SPDK_URMA_EID_INDEX"):
                        self.assertEqual(value[key], eid)
                    for key in ("MC_URMA_BONDING_MULTIPATH_ENABLE", "MC_UB_NUMA_AFFINITY_ENABLE"):
                        self.assertEqual(value[key], "off")
                    for key in ("MC_URMA_SET_BONDING_MODE", "MC_URMA_BONDING_BALANCE",
                                "MC_URMA_ACTIVE_PORT", "MC_UB_NUMA_NODES"):
                        self.assertIsNone(value[key])
                    self.assertEqual(value["SPDK_URMA_BONDING_BALANCE"], "0")
                    self.assertEqual(value["SPDK_URMA_TRANS_MODE"], "RM")






if __name__ == "__main__":
    unittest.main()
