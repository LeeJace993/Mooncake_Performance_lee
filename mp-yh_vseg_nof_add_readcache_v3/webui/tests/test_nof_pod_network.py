"""NoF client regression tests; no cluster or URMA hardware is needed."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm


class NoFPodNetworkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def cluster(self):
        return {"_controller": {}, "k8s": {
            "namespace": "bench-nof-rank", "image": "local/test:1", "urma_dev": "bond",
            "bdev_mode": "null", "controller_workspace": "/tmp/controller",
            "pod_workspace": "/tmp/pw", "deployment_template": str(
                ROOT / "configs/_k8s/templates/benchmark-nof-deployment.yaml.tpl")}}

    def test_map_free_config_renders_arbitrary_cluster_size(self):
        _, _, text = bm._render_deployment_yaml(self.cluster(), "test", "rank", "client", 9)
        for expected in ("replicas: 9", "hostNetwork: false", "dnsPolicy: ClusterFirst",
                         "privileged: true", "MC_NOF_VSEGMENT", "name: urma_dev",
                         "whenUnsatisfiable: ScheduleAnyway"):
            self.assertIn(expected, text)
        self.assertEqual(text.count("hugepages-2Mi: 2Gi"), 2)
        for removed in ("MC_NOF_FABRIC_MAP", "MC_NOF_URMA_MAP", "host-sys", "host-vfio",
                        "/dev/vfio", "hostNetwork: true", "{{MC_"):
            self.assertNotIn(removed, text)
        self.assertIn("unifiedbus.com/ub_net_device: 1", text)
        self.assertIn("mountPath: /dev/hugepages", text)

    def test_uses_existing_ready_node_discovery_for_nof(self):
        out = "".join("worker{:02d} True\n".format(i) for i in range(1, 10))
        out += "not-ready False\n"
        with patch.object(bm, "controller_run", return_value=(out, 0)) as call:
            names = bm._k8s_pipeline_nodes(self.cluster())
        self.assertEqual(len(names), 9)
        self.assertIn("jsonpath=", call.call_args.args[1][-1])

    def test_no_ready_nodes_uses_existing_failure(self):
        with patch.object(bm, "controller_run", return_value=("", 0)):
            with self.assertRaisesRegex(RuntimeError, "no Ready k8s nodes"):
                bm._k8s_pipeline_nodes(self.cluster())

    def test_nof_cluster_files_need_no_node_address_or_device_map(self):
        for size in ("2node", "16node"):
            for mode in ("rank", "recall"):
                path = ROOT / ("configs/_k8s/cluster.{}-nof-{}.json".format(size, mode))
                config = json.loads(path.read_text())
                bm.k8s_settings(config)
                self.assertIn(config["k8s"]["urma_dev"], ("raw", "bond"))
                for key in ("nof_nodes", "nof_urma", "fabric_ip", "urma_device"):
                    self.assertNotIn(key, path.read_text())

    def run_client(self, mode, pod_ip, role="writer"):
        work = self.root / (mode + "-" + pod_ip.replace(".", "-"))
        work.mkdir()
        for name in ("run_kvtest.sh", "env.mooncake.sh"):
            shutil.copy(ROOT / "scripts" / name, work / name)
        admin = work / "urma_admin"
        admin.write_text('#!/bin/sh\n[ "$*" = "show --all" ] || exit 2\n'
                         'cat <<\'DEVICES\'\n'
                         'num ubep_dev tp_type eid link\n'
                         '0 udmac0d1e1 UB ACTIVE\n'
                         '1 udmac0d1e2 UB eid0 0000:0002 DOWN\n'
                         '2 udmac0d1e4 UB eid78 0000:0078 ACTIVE\n'
                         '3 udmac0d1e4 UB eid12 0000:0012 ACTIVE\n'
                         '4 bonding_dev_1 UB ACTIVE\n'
                         '5 bonding_dev_41 UB eid0 4245:0041 ACTIVE\n'
                         'DEVICES\n')
        admin.chmod(0o700)
        (work / "env.sh").write_text(bm.build_k8s_env_content({"SETUP_PROTOCOL": "ub"}, {}))
        config = work / "instance.json"
        scenario = bm.load_scenario_config(str(ROOT / "configs/kvtest/nof/rank_smoke.json"))
        globals_cfg = json.loads((ROOT / "configs/_k8s/global.nof-rank.json").read_text())
        plan = bm.kvtest_plan(scenario, node_count=9)
        entry = (plan["writers"] if role == "writer" else plan["readers"])[0]
        entry.update(_lhost_port=12500, _out_dir="/tmp/client-output")
        peers = [{"host": "198.51.100.22", "port": 19201, "iid": 1, "role": "reader"}]
        instance = bm.build_kvtest_instance_config(
            scenario, globals_cfg,
            {"SETUP_ETCD_ENDPOINTS": globals_cfg["etcd_endpoints"]},
            plan, entry, role, "8MB", 16, peers)
        config.write_text(json.dumps(instance))
        binary = work / "kvtest"
        binary.write_text('#!/usr/bin/env python3\nimport json,os,sys\n'
                          'print(json.dumps({"config":json.load(open(sys.argv[1])),"env":'
                          '{k:os.environ.get(k) for k in ("MC_TCP_BIND_ADDRESS","SPDK_URMA_DEV_NAME",'
                          '"MC_YLT_URMA_DEVICE","SPDK_URMA_BONDING_BALANCE",'
                          '"MC_URMA_BONDING_MULTIPATH_ENABLE","SPDK_URMA_NUMA_AFFINITY_ENABLE",'
                          '"SPDK_URMA_ELECTRICAL_NETWORK_ENABLE","MC_EID_INDEX",'
                          '"MC_YLT_URMA_EID_INDEX","SPDK_URMA_EID_INDEX","URMA_RPC_EID_INDEX",'
                          '"MC_URMA_SET_BONDING_MODE","MC_URMA_BONDING_BALANCE",'
                          '"MC_URMA_ACTIVE_PORT","MC_UB_NUMA_NODES","MC_UB_NUMA_AFFINITY_ENABLE",'
                          '"MC_STORE_WARMUP","SPDK_URMA_TRANS_MODE")}}))\n')
        binary.chmod(0o700)
        log = work / "client.log"
        env = dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"],
                   MC_NOF_VSEGMENT="1", urma_dev=mode, POD_IP=pod_ip,
                   MC_EID_INDEX="0", MC_URMA_SET_BONDING_MODE="on",
                   MC_URMA_BONDING_BALANCE="1", MC_URMA_ACTIVE_PORT="0",
                   MC_UB_NUMA_NODES="0", SPDK_URMA_TRANS_MODE="RC")
        result = subprocess.run(["bash", str(work / "run_kvtest.sh"), str(log), str(config), str(binary)],
                                text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(log.read_text())

    def test_writer_and_reader_use_distinct_pod_ips_and_dynamic_bond(self):
        for role, pod_ip in (("writer", "198.51.100.39"), ("reader", "198.51.100.23")):
            value = self.run_client("bond", pod_ip, role)
            self.assertEqual(value["config"]["store"]["local_hostname"], pod_ip + ":12500")
            self.assertEqual(value["config"]["store"]["rdma_devices"], "bonding_dev_41")
            self.assertTrue(value["config"]["store"]["whole_pool_register"])
            self.assertEqual(value["config"]["role"], role)
            self.assertTrue(value["config"]["store"]["metadata_server"].startswith("etcd://"))
            self.assertEqual(value["config"]["store"]["master_server_address"],
                             value["config"]["store"]["metadata_server"])
            self.assertEqual(value["config"]["nodes"][0]["host"], "198.51.100.22")
            self.assertEqual(value["env"]["MC_TCP_BIND_ADDRESS"], pod_ip)
            self.assertEqual(value["env"]["SPDK_URMA_DEV_NAME"], "bonding_dev_41")
            self.assertEqual(value["env"]["MC_YLT_URMA_DEVICE"], "bonding_dev_41")
            self.assertEqual(value["env"]["MC_URMA_BONDING_MULTIPATH_ENABLE"], "on")
            self.assertEqual(value["env"]["SPDK_URMA_NUMA_AFFINITY_ENABLE"], "1")
            self.assertEqual(value["env"]["SPDK_URMA_ELECTRICAL_NETWORK_ENABLE"], "false")
            self.assertEqual(value["env"]["MC_URMA_SET_BONDING_MODE"], "on")
            self.assertEqual(value["env"]["SPDK_URMA_EID_INDEX"], "0")

    def test_raw_client_disables_bonding_flags(self):
        value = self.run_client("raw", "198.51.100.40")
        self.assertEqual(value["config"]["store"]["rdma_devices"], "udmac0d1e4")
        self.assertEqual(value["env"]["SPDK_URMA_BONDING_BALANCE"], "0")
        self.assertEqual(value["env"]["MC_URMA_BONDING_MULTIPATH_ENABLE"], "off")
        self.assertEqual(value["env"]["SPDK_URMA_NUMA_AFFINITY_ENABLE"], "0")
        self.assertEqual(value["env"]["SPDK_URMA_ELECTRICAL_NETWORK_ENABLE"], "false")
        self.assertEqual(value["env"]["MC_UB_NUMA_AFFINITY_ENABLE"], "off")
        for key in ("MC_EID_INDEX", "MC_YLT_URMA_EID_INDEX",
                    "SPDK_URMA_EID_INDEX", "URMA_RPC_EID_INDEX"):
            self.assertEqual(value["env"][key], "12")
        for key in ("MC_URMA_SET_BONDING_MODE", "MC_URMA_BONDING_BALANCE",
                    "MC_URMA_ACTIVE_PORT", "MC_UB_NUMA_NODES"):
            self.assertIsNone(value["env"][key])
        self.assertEqual(value["env"]["MC_STORE_WARMUP"], "1")
        self.assertEqual(value["env"]["SPDK_URMA_TRANS_MODE"], "RM")
        configured = json.loads((ROOT / "configs/_k8s/global.nof-rank.json").read_text())
        self.assertEqual(value["config"]["store"]["local_buffer_size"],
                         bm.parse_size_bytes(configured["local_buffer_size"]))

    def test_probe_rejects_down_empty_and_malformed_eid_rows(self):
        admin = self.root / "urma_admin"
        admin.write_text('#!/bin/sh\ncat <<\'DEVICES\'\n'
                         '0 udmac0d1e1 UB ACTIVE\n'
                         '1 udmac0d1e2 UB eid0 0000:0002 DOWN\n'
                         '2 udmac0d1e3 UB invalid 0000:0003 ACTIVE\n'
                         '3 bonding_dev_1 UB eid0 4245:0001 ACTIVE\n'
                         'DEVICES\n')
        admin.chmod(0o700)
        result = subprocess.run(
            ["bash", "-euc", "\n".join(bm._ub_probe_lines())],
            env=dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                     urma_dev="raw"), text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No ACTIVE raw device with a valid EID", result.stderr)


if __name__ == "__main__":
    unittest.main()
