"""Exercise NoF basic config propagation and the controller's real verdict path."""
import contextlib
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm


class NoFBasicTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        previous = os.getcwd()
        os.chdir(ROOT)
        self.addCleanup(os.chdir, previous)

    def test_cluster_raw_selection_reaches_generated_env(self):
        cluster = {"venvs": {}, "k8s": {"urma_dev": "raw"}}
        session = bm.build_cluster_session(cluster, {"master_type": "http"}, "/tmp/bench")
        env = bm.build_k8s_env_content({"SETUP_PROTOCOL": "ub"}, session)
        self.assertIn('export urma_dev="raw"', env)

    def test_nof_basic_pod_has_the_same_device_and_resources_as_deployment(self):
        for size in ("2node", "16node"):
            for role in ("rank", "recall"):
                cluster = json.loads((ROOT / "configs/_k8s" /
                    f"cluster.{size}-nof-{role}.json").read_text())
                _, _, pod = bm._render_pod_yaml(cluster, "test", "simple-get")
                self.assertIn("MC_NOF_VSEGMENT", pod)
                self.assertIn("name: urma_dev", pod)
                self.assertIn('value: ' + json.dumps(cluster['k8s']['urma_dev']), pod)
                self.assertIn("hostNetwork: false", pod)
                self.assertEqual(pod.count("hugepages-2Mi: 2Gi"), 2)
                self.assertIn("mountPath: /dev/hugepages", pod)
                self.assertNotIn("/dev/vfio", pod)
                self.assertNotIn("{{MC_", pod)

    def test_nof_panel_defaults_to_tcp_capsules(self):
        env = dict(os.environ, MC_NOF_VSEGMENT="1", urma_dev="raw",
                   SETUP_UB_DEVICE="udmac0d1e3", MC_EID_INDEX="27", POD_IP="198.51.100.27")
        env.pop("SPDK_URMA_CAPSULE_TRANSPORT", None)
        result = subprocess.run(["bash", "-ec",
            'source scripts/env.mooncake.sh; printf "%s %s %s" '
            '"$SPDK_URMA_CAPSULE_TRANSPORT" "$SPDK_URMA_TRANS_MODE" '
            '"$SPDK_URMA_DEV_NAME"'], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "tcp RM udmac0d1e3")

    def test_real_basic_runner_uses_generated_raw_device_and_tcp_nof_env(self):
        for name in ("run_benchmark_basic.sh", "env.mooncake.sh"):
            shutil.copy(ROOT / "scripts" / name, self.work / name)
        session = bm.build_cluster_session({"venvs": {}, "k8s": {"urma_dev": "raw"}},
                                          {"master_type": "http"}, "/tmp/bench")
        session["ORCH_VENV"] = sys.executable
        (self.work / "env.sh").write_text(bm.build_k8s_env_content({"SETUP_PROTOCOL": "ub"}, session))
        admin = self.work / "urma_admin"
        admin.write_text('#!/bin/sh\n[ "$*" = "show --all" ] || exit 2\n'
                         'printf "%s\\n" "0 bonding_dev_70 UB eid0 4245:0070 ACTIVE" '
                         '"1 udmac0d1e3 UB eid27 0000:0027 ACTIVE"\n')
        admin.chmod(0o700)
        (self.work / "mooncake_benchmark_client.py").write_text(
            'import json,os\nprint(json.dumps(dict(os.environ)))\n')
        log = self.work / "basic.log"
        result = subprocess.run(["bash", str(self.work / "run_benchmark_basic.sh"),
                                 "benchmark", str(log)], text=True, capture_output=True,
            env=dict(os.environ, PATH=str(self.work) + os.pathsep + os.environ["PATH"],
                     MC_NOF_VSEGMENT="1", POD_IP="198.51.100.27"))
        self.assertEqual(result.returncode, 0, result.stderr)
        env = json.loads(log.read_text())
        self.assertEqual(env["SETUP_UB_DEVICE"], "udmac0d1e3")
        self.assertEqual(env["SPDK_URMA_DEV_NAME"], "udmac0d1e3")
        self.assertEqual(env["SPDK_URMA_EID_INDEX"], "27")
        self.assertEqual(env["SPDK_URMA_CAPSULE_TRANSPORT"], "tcp")
        self.assertEqual(env["SPDK_URMA_TRANS_MODE"], "RM")
        self.assertEqual(env["MC_URMA_BONDING_MULTIPATH_ENABLE"], "off")
        self.assertEqual(env["MC_UB_NUMA_AFFINITY_ENABLE"], "off")
        self.assertEqual(env["MC_TCP_BIND_ADDRESS"], "198.51.100.27")
        self.assertIn("SPDK_URMA_CAPSULE_TRANSPORT=tcp", result.stdout)

    def test_negotiated_iobuf_profiles_keep_ceiling_and_support_chunk_override(self):
        for chunk in (None, "131072", "262144", "524288", "1048576", "8388608"):
            with self.subTest(chunk=chunk):
                env = dict(os.environ, MC_NOF_VSEGMENT="1", urma_dev="raw",
                           SETUP_UB_DEVICE="udmac0d1e3", MC_EID_INDEX="27", POD_IP="192.0.2.1")
                env.pop("MC_NOF_SUBMIT_CHUNK_BYTES", None)
                if chunk is not None:
                    env["MC_NOF_SUBMIT_CHUNK_BYTES"] = chunk
                result = subprocess.run(["bash", "-ec",
                    'source scripts/env.mooncake.sh; printf "%s %s" '
                    '"$SPDK_URMA_MAX_IO_SIZE" "$MC_NOF_SUBMIT_CHUNK_BYTES"'],
                    env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "8388608 " + (chunk or "8388608"))

    def run_controller(self, statuses):
        outputs = self.work / "outputs"
        cfg_path = self.work / "simple_get.json"
        cfg = {"scenario": "basic", "operation": "get", "protocol": "ub",
               "client_node": "client0", "data_size": ["1MB"],
               "params": [{"num_clients": 1, "num_threads": 1}]}
        cfg_path.write_text(json.dumps(cfg))
        args = types.SimpleNamespace(stop_file=None, verbose=False, mode="ssh", dry_run=False,
            cluster=str(self.work / "cluster.json"), global_cfg=str(self.work / "global.json"),
            profile=None, result_dir=str(outputs / "run"), no_plot=True, clean_up=False)
        cluster = {"nodes": {"client0": {"ip": "127.0.0.1"}}}
        messages = []

        def run(*_args):
            logdir = outputs / "run/logs/simple_get"
            logdir.mkdir(parents=True, exist_ok=True)
            if statuses is not None:
                body = "".join(f"RESULT\t13:16:22.000000\tget\tkey{i}\t1.0\t{s}\n"
                               for i, s in enumerate(statuses))
                (logdir / "simple_get.benchmark_c1_t1_1MB.log").write_text(body)

        code = 0
        with contextlib.ExitStack() as stack:
            for name in ("discover_store_capacity", "_pipeline_wipe_etcd", "reap_state_entries",
                         "set_detail_log", "_check_stop"):
                stack.enter_context(patch.object(bm, name))
            stack.enter_context(patch.object(bm, "prof_core", None))
            stack.enter_context(patch.object(bm, "RESULTS_DIR", str(outputs)))
            stack.enter_context(patch.object(bm, "load_json", side_effect=[cluster, {"master_type": "etcd",
                "etcd_endpoints": "etcd://127.0.0.1:2379"}]))
            stack.enter_context(patch.object(bm, "load_scenario_config", return_value=cfg))
            stack.enter_context(patch.object(bm, "run_basic_scenario", side_effect=run))
            stack.enter_context(patch.object(bm, "log", side_effect=messages.append))
            try:
                bm.main(args, [str(cfg_path)])
            except SystemExit as exc:
                code = exc.code
        return code, messages, outputs / "run/benchmark_detail.csv"

    def test_all_mismatches_fail_controller_and_preserve_csv(self):
        code, messages, csv_path = self.run_controller(["MISMATCH"] * 1000)
        self.assertEqual(code, 1, "1000 mismatches must not produce all scenarios OK")
        self.assertTrue(any("FAILED" in m for m in messages), messages)
        with csv_path.open() as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual(int(row["ok"]), 0)
        self.assertEqual(int(row["fail"]), 1000)

    def test_partial_failure_is_not_success(self):
        code, _, _ = self.run_controller(["OK", "MISMATCH"])
        self.assertEqual(code, 1)

    def test_missing_samples_are_not_success(self):
        code, _, _ = self.run_controller(None)
        self.assertEqual(code, 1)

    def test_successful_samples_keep_success(self):
        code, messages, _ = self.run_controller(["OK", "OK"])
        self.assertEqual(code, 0)
        self.assertTrue(any("all 1 scenarios OK" in m for m in messages), messages)


if __name__ == "__main__":
    unittest.main()
