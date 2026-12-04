"""VFIO prerequisites use fake sysfs; no modules or physical disks are touched."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "services/k8s-2-mooncake-deployment-rank/scripts"
spec = importlib.util.spec_from_file_location("nof_vfio", SCRIPTS / "prepare_nof_hugepages.py")
node = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node)


class NodeVFIOTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        for mock in (patch.object(node, "VFIO_SYSFS", self.root, create=True),
                     patch.object(node.shutil, "which", return_value="/host/modprobe"),
                     patch.object(node, "run", side_effect=self.command)):
            mock.start()
            self.addCleanup(mock.stop)

    def core(self, value="N"):
        knob = self.root / "module/vfio/parameters/enable_unsafe_noiommu_mode"
        knob.parent.mkdir(parents=True, exist_ok=True)
        knob.write_text(value)
        return knob

    def driver(self):
        (self.root / "bus/pci/drivers/vfio-pci").mkdir(parents=True, exist_ok=True)

    def command(self, argv, **kwargs):
        self.calls.append(argv)
        if argv == ["modprobe", "vfio"]:
            self.core()
        elif argv == ["modprobe", "vfio-pci"]:
            self.driver()
        return ""

    def test_inspection_never_loads_modules(self):
        state = node.inspect_vfio()
        self.assertFalse(state["driver_ready"])
        self.assertTrue(self.calls)
        self.assertTrue(all("--dry-run" in c for c in self.calls))
        self.assertFalse((self.root / "module").exists())

    def test_missing_modules_are_loaded_on_node_and_flag_is_verified(self):
        state = node.prepare_vfio()
        self.assertTrue(state["driver_ready"])
        self.assertTrue(state["noiommu_enabled"])
        self.assertIn(["modprobe", "vfio"], self.calls)
        self.assertIn(["modprobe", "vfio-pci"], self.calls)

    def test_ready_builtin_or_loaded_driver_needs_no_kmod(self):
        knob = self.core("Y\n")
        self.driver()
        with patch.object(node.shutil, "which", return_value=None):
            self.assertTrue(node.prepare_vfio()["noiommu_enabled"])
        self.assertEqual(knob.read_text(), "Y\n")
        self.assertEqual(self.calls, [])

    def test_missing_host_kmod_fails_before_changes(self):
        with patch.object(node.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "modprobe"):
                node.prepare_vfio()
        self.assertEqual(self.calls, [])

    def test_success_exit_without_driver_does_not_pass(self):
        self.core("1")
        with patch.object(node, "run", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "vfio-pci"):
                node.prepare_vfio()

    def test_loaded_core_without_noiommu_support_is_rejected(self):
        (self.root / "module/vfio").mkdir(parents=True)
        self.driver()
        with self.assertRaisesRegex(RuntimeError, "CONFIG_VFIO_NOIOMMU"):
            node.prepare_vfio()
        self.assertEqual(self.calls, [])

    def test_noiommu_write_must_change_the_actual_flag(self):
        knob = self.core("N")
        self.driver()
        original = Path.write_text

        def ignore_write(path, value, *args, **kwargs):
            return len(value) if path == knob else original(path, value, *args, **kwargs)

        with patch.object(Path, "write_text", ignore_write):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                node.prepare_vfio()


class PodVFIOTests(unittest.TestCase):
    def test_preloaded_host_passes_without_container_kmod(self):
        self.run_patched(ready=True)

    def test_missing_host_driver_is_not_hidden_by_a_shim(self):
        self.run_patched(ready=False)

    def run_patched(self, ready):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sysfs = root / "sys"
            for name in ("module/vfio", "module/vfio_pci", "bus/pci/drivers/nvme"):
                (sysfs / name).mkdir(parents=True, exist_ok=True)
            device = sysfs / "devices/pci0000:20/0000:27:00.0"
            device.mkdir(parents=True)
            (device / "class").write_text("0x010802")
            (device / "driver_override").touch()
            devices = sysfs / "bus/pci/devices"
            devices.mkdir(parents=True)
            (devices / "0000:27:00.0").symlink_to(device)
            knob = sysfs / "module/vfio/parameters/enable_unsafe_noiommu_mode"
            knob.parent.mkdir()
            knob.write_text("Y\n")
            if ready:
                (sysfs / "bus/pci/drivers/vfio-pci").mkdir()
                (sysfs / "bus/pci/drivers/vfio-pci/bind").touch()
                (sysfs / "bus/pci/drivers/vfio-pci/unbind").touch()
            (sysfs / "bus/pci/drivers/nvme/unbind").touch()
            (sysfs / "bus/pci/drivers/nvme/bind").touch()
            tools = root / "bin"
            tools.mkdir()
            for command in ("lsmod", "modprobe", "lspci", "mount"):
                path = tools / command
                path.write_text('#!/bin/sh\n' + ('exit 0\n' if command == 'lspci' else
                                'echo unexpected-kmod >&2\nexit 91\n'))
                path.chmod(0o700)
            source = root / "takeover.sh"
            source.write_text('''#!/bin/bash
set -eu
abort() { echo "ABORT: $*" >&2; exit 1; }
ok() { :; }
info() { :; }
HUGE_DIR=/dev/hugepages
RPC_SOCKET=/tmp/rpc.sock
COREMASK=0x3
HUGE_PAGES=2048
NOF_HUGEPAGES_MODE=verify
HP_2M_DIR=/sys/kernel/mm/hugepages/hugepages-2048kB
TGT_ARGS=(-m "$COREMASK" --huge-dir "$HUGE_DIR" -r "$RPC_SOCKET")
declare -a BDFS=(0000:27:00.0)
lsmod | grep -q '^vfio_pci' || modprobe vfio-pci || abort "modprobe vfio-pci 失败"
lsmod | grep -q '^vfio'     || modprobe vfio     || abort "modprobe vfio 失败"
NOIOMMU=/sys/module/vfio/parameters/enable_unsafe_noiommu_mode
if [ "$(cat "$NOIOMMU")" != "1" ]; then
    echo 1 > "$NOIOMMU" 2>/dev/null || abort "写 $NOIOMMU 失败"
    ok "noiommu 模式已开启（$NOIOMMU=1）"
else
    info "noiommu 模式已是 1（$NOIOMMU）"
fi
''')
            output = root / "patched.sh"
            env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"])
            patcher = subprocess.run(["bash", str(SCRIPTS / "k8s-patch_target_nvme_takeover.sh"),
                                      str(source), str(output)], env=env, capture_output=True, text=True)
            self.assertEqual(patcher.returncode, 0, patcher.stderr)
            output.write_text(output.read_text().replace("/sys/", str(sysfs) + "/"))
            result = subprocess.run(["bash", str(output)], env=env, capture_output=True, text=True)
            self.assertNotIn("unexpected-kmod", result.stderr)
            if ready:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(knob.read_text(), "Y\n")
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("宿主机", result.stderr)

    def test_urma_sysfs_view_is_not_overlaid(self):
        for role in ("rank", "recall"):
            yaml = (ROOT / f"services/k8s-2-mooncake-deployment-{role}/04-store-daemonset.yaml").read_text()
            self.assertNotIn("mountPath: /sys", yaml)
            self.assertNotIn("host-sys", yaml)
            self.assertIn("unifiedbus.com/ub_net_device: 1", yaml)


class ClusterVFIOTests(unittest.TestCase):
    def test_nvme_flag_reaches_inspection_and_preparation_over_existing_ssh(self):
        calls = []
        ready = {"metadata": {"name": "worker05"}, "status": {
            "capacity": {"unifiedbus.com/ub_net_device": "1"},
            "allocatable": {"hugepages-2Mi": "28Gi"},
            "conditions": [{"type": "Ready", "status": "True"}],
            "addresses": [{"type": "InternalIP", "address": "192.0.2.1"}]}}

        def command(argv, **kwargs):
            if argv[:3] == ["kubectl", "get", "nodes"]:
                return json.dumps({"items": [ready]})
            if argv[:3] == ["kubectl", "get", "pods"]:
                return '{"items": []}'
            if argv[:3] == ["kubectl", "get", "node"]:
                return json.dumps(ready)
            self.assertEqual(argv[0], "ssh")
            self.assertIn("--vfio", argv[-1])
            calls.append(argv[-1])
            return json.dumps({"pages": 14336, "remount": False, "pools": [],
                               "restarted_kubelet": False,
                               "vfio": {"driver_ready": True, "noiommu_enabled": True}})

        args = type("Args", (), {"gib": 28, "timeout": 10, "vfio": True})()
        with patch.object(node, "run", side_effect=command):
            node.prepare_cluster(args)
        self.assertEqual(len(calls), 2)
        self.assertIn("--inspect", calls[0])
        self.assertNotIn("--inspect", calls[1])


if __name__ == "__main__":
    unittest.main()
