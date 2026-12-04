"""Host changes run against fake sysfs/mounts; these tests never touch real nodes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "services/k8s-2-mooncake-deployment-rank/scripts/prepare_nof_hugepages.py"
spec = importlib.util.spec_from_file_location("nof_hugepages", SCRIPT)
hp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)


class HostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sysfs = root / "sysfs"
        self.mount = root / "hugepages"
        self.mount.mkdir()
        self.pool("2048", 0)
        self.pool("524288", 2048)
        self.options = "rw,pagesize=512M"
        self.busy = False
        self.calls = []
        for name, value in (("SYSFS", self.sysfs), ("MOUNT", self.mount),
                            ("LOCK", root / "lock")):
            p = patch.object(hp, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in (patch.object(hp.os, "geteuid", return_value=0),
                  patch.object(hp.shutil, "which", return_value="/mock/bin"),
                  patch.object(hp.subprocess, "run", side_effect=self.command)):
            p.start()
            self.addCleanup(p.stop)

    def pool(self, size, total, free=None, reserved=0):
        path = self.sysfs / ("hugepages-" + size + "kB")
        path.mkdir(parents=True, exist_ok=True)
        for name, value in (("nr_hugepages", total), ("free_hugepages", total if free is None else free),
                            ("resv_hugepages", reserved)):
            (path / name).write_text(str(value))

    def total(self, size):
        return int((self.sysfs / ("hugepages-" + size + "kB") / "nr_hugepages").read_text())

    def command(self, argv, **kwargs):
        self.calls.append(argv)
        code, stdout = 0, ""
        if argv[0] == "findmnt":
            if self.options:
                stdout = json.dumps({"filesystems": [{"fstype": "hugetlbfs", "options": self.options}]})
            else:
                code = 1
        elif argv[0] == "fuser":
            code = 0 if self.busy else 1
        elif argv[0] == "umount":
            self.options = None
        elif argv[0] == "mount":
            self.options = "rw,pagesize=2M"
        elif argv[0] == "systemctl":
            stdout = "active\n"
        else:
            raise AssertionError("unexpected command: " + repr(argv))
        result = subprocess.CompletedProcess(argv, code, stdout, "")
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, argv, output=stdout)
        return result

    def test_first_start_allocates_correct_pool_replaces_mount_and_refreshes(self):
        result = hp.prepare_host(28, False)
        self.assertEqual(self.total("2048"), 14336)
        self.assertEqual(self.total("524288"), 0)
        self.assertEqual(self.options, "rw,pagesize=2M")
        self.assertTrue(result["restarted_kubelet"])
        self.assertIn(["systemctl", "restart", "kubelet"], self.calls)

    def test_ready_host_is_idempotent(self):
        self.pool("2048", 16384, free=10000)
        self.pool("524288", 0)
        self.options = "rw,pagesize=2M"
        result = hp.prepare_host(28, False)
        self.assertEqual(self.total("2048"), 16384)
        self.assertFalse(result["restarted_kubelet"])
        self.assertFalse(any(c[0] in ("mount", "umount") for c in self.calls))

    def test_stale_kubelet_capacity_refreshes_existing_pool(self):
        self.pool("2048", 14336)
        self.pool("524288", 0)
        self.options = "rw,pagesize=2M"
        self.assertTrue(hp.prepare_host(28, True)["restarted_kubelet"])

    def test_non_2mi_pool_in_use_fails_before_any_write(self):
        self.pool("524288", 2048, free=2047)
        with self.assertRaisesRegex(RuntimeError, "is in use"):
            hp.prepare_host(28, False)
        self.assertEqual(self.total("2048"), 0)
        self.assertEqual(self.total("524288"), 2048)

    def test_reserved_non_2mi_pages_are_not_released(self):
        self.pool("524288", 2048, reserved=1)
        with self.assertRaisesRegex(RuntimeError, "is in use"):
            hp.prepare_host(28, False)
        self.assertEqual(self.total("524288"), 2048)

    def test_busy_mount_fails_before_allocating(self):
        self.busy = True
        with self.assertRaisesRegex(RuntimeError, "busy"):
            hp.prepare_host(28, False)
        self.assertEqual(self.total("2048"), 0)

    def test_partial_kernel_allocation_is_reported(self):
        write = Path.write_text

        def partial(path, text, *args, **kwargs):
            if path == self.sysfs / "hugepages-2048kB/nr_hugepages":
                text = "100\n"
            return write(path, text, *args, **kwargs)

        with patch.object(Path, "write_text", partial):
            with self.assertRaisesRegex(RuntimeError, "allocation incomplete"):
                hp.prepare_host(28, False)
        self.assertNotIn(["systemctl", "restart", "kubelet"], self.calls)

    def test_missing_mount_is_created(self):
        self.options = None
        self.assertFalse(hp.prepare_host(28, False)["remount"])
        self.assertFalse(any(c[0] == "umount" for c in self.calls))


class ClaimTests(unittest.TestCase):
    def pod(self, phase="Running", resources=None, path="/dev/hugepages"):
        return {"metadata": {"namespace": "other", "name": "store"},
                "spec": {"nodeName": "worker05", "containers": [{"resources": resources or {}}],
                         "volumes": [{"hostPath": {"path": path}}]},
                "status": {"phase": phase}}

    def plan(self, remount=True, other_total=0):
        return {"remount": remount, "pools": [{"name": "hugepages-524288kB", "total": other_total}]}

    def test_existing_mount_consumer_must_be_recreated(self):
        with self.assertRaisesRegex(RuntimeError, "old hugepage mount"):
            hp.check_pod_claims([self.pod()], "worker05", self.plan())

    def test_correct_mount_can_stay_in_use_during_pool_expansion(self):
        hp.check_pod_claims([self.pod()], "worker05", self.plan(remount=False))

    def test_scheduled_other_size_claim_blocks_release_even_when_pages_are_free(self):
        pod = self.pod(phase="Pending", resources={"requests": {"hugepages-512Mi": "512Mi"}})
        with self.assertRaisesRegex(RuntimeError, "claims non-2Mi"):
            hp.check_pod_claims([pod], "worker05", self.plan(other_total=2048))

    def test_finished_pods_do_not_block_preparation(self):
        hp.check_pod_claims([self.pod(phase="Succeeded")], "worker05", self.plan())


class ClusterTests(unittest.TestCase):
    def node(self, name):
        return {"metadata": {"name": name}, "status": {
            "capacity": {"unifiedbus.com/ub_net_device": "1"},
            "allocatable": {"hugepages-2Mi": "0"},
            "conditions": [{"type": "Ready", "status": "True"}],
            "addresses": [{"type": "InternalIP", "address": "192.0.2.1"}]}}

    def test_all_nodes_inspected_before_first_mutation(self):
        nodes = [self.node("worker05"), self.node("worker10")]
        calls = []

        def command(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["kubectl", "get", "nodes"]:
                return json.dumps({"items": nodes})
            if argv[:3] == ["kubectl", "get", "pods"]:
                return '{"items": []}'
            if argv[0] == "ssh":
                if len([c for c in calls if c[0] == "ssh"]) == 2:
                    raise RuntimeError("worker10 mount busy")
                self.assertIn("--inspect", argv[-1])
                return json.dumps({"pages": 14336, "remount": False, "pools": []})
            raise AssertionError(argv)

        with patch.object(hp, "run", side_effect=command):
            with self.assertRaisesRegex(RuntimeError, "worker10 mount busy"):
                hp.prepare_cluster(type("Args", (), {"gib": 28, "timeout": 10})())
        self.assertTrue(all("--inspect" in c[-1] for c in calls if c[0] == "ssh"))

    def test_waits_for_kubernetes_allocatable_after_refresh(self):
        node = self.node("worker05")
        applied, reads = [], []

        def command(argv, **kwargs):
            if argv[:3] == ["kubectl", "get", "nodes"]:
                return json.dumps({"items": [node]})
            if argv[:3] == ["kubectl", "get", "pods"]:
                return '{"items": []}'
            if argv[:3] == ["kubectl", "get", "node"]:
                reads.append(1)
                if len(reads) == 3:
                    node["status"]["allocatable"]["hugepages-2Mi"] = "28Gi"
                return json.dumps(node)
            if argv[0] == "ssh":
                if "--inspect" not in argv[-1]:
                    self.assertIn("--refresh-kubelet", argv[-1])
                    applied.append(1)
                return json.dumps({"pages": 14336, "remount": False, "pools": [],
                                   "restarted_kubelet": True})
            raise AssertionError(argv)

        with patch.object(hp, "run", side_effect=command), patch.object(hp.time, "sleep") as sleep:
            hp.prepare_cluster(type("Args", (), {"gib": 28, "timeout": 10})())
        self.assertEqual(applied, [1])
        sleep.assert_called_once_with(3)

    def test_quantity_accepts_actual_kubernetes_forms(self):
        for value in ("28Gi", "28672Mi", "30064771072"):
            self.assertEqual(hp.quantity(value), 28 * hp.GIB)


if __name__ == "__main__":
    unittest.main()
