"""Replay the real kvtest launcher and inspect the parallel profile budget."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ParallelRuntimeTests(unittest.TestCase):
    def test_launcher_leaves_vsegment_replica_count_in_scenario(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            for name in ('run_kvtest.sh', 'env.mooncake.sh'):
                shutil.copy2(ROOT / 'scripts' / name, work / name)
            (work / 'env.sh').write_text('export MC_NOF_VSEGMENT=1 urma_dev=bond\n'
                'export SETUP_UB_DEVICE=bonding_dev_70 MC_EID_INDEX=0 POD_IP=192.0.2.1\n')
            binary = work / 'kvtest'
            binary.write_text('#!/usr/bin/env python3\nimport json,os\n'
                'print(json.dumps({k:os.environ.get(k) for k in '
                '("MC_NOF_REPLICA_NUM","MC_MEM_REPLICA_NUM","SPDK_URMA_CAPSULE_TRANSPORT")}))\n')
            binary.chmod(0o700)
            for count in (1, 2):
                config, log = work / f'{count}.json', work / f'{count}.log'
                config.write_text(json.dumps({'store': {'replica_num': count}}))
                result = subprocess.run(['bash', str(work / 'run_kvtest.sh'), str(log),
                    str(config), str(binary)], text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(log.read_text())
                self.assertIsNone(data['MC_NOF_REPLICA_NUM'])
                self.assertIsNone(data['MC_MEM_REPLICA_NUM'])
                self.assertEqual(data['SPDK_URMA_CAPSULE_TRANSPORT'], 'tcp')
                self.assertEqual(Path(str(log) + '.exitrc').read_text().strip(), '0')

    def test_parallel_profile_keeps_user_scenario_and_separates_clusters(self):
        rank = json.loads((ROOT / 'configs/kvtest/nof/rank_official.json').read_text())
        official = json.loads((ROOT / 'configs/kvtest/nof/recall_official.json').read_text())
        parallel = json.loads((ROOT / 'configs/kvtest/nof/recall_parallel_120s.json').read_text())
        self.assertEqual(rank['base_qps'], 105)
        self.assertGreater(official['duration'], 0)
        self.assertEqual(parallel, dict(official, duration=120,
            kvtest=dict(official['kvtest'], replica_num=2)))
        for size in ('2node', '16node'):
            recall = json.loads((ROOT / f'configs/_k8s/cluster.{size}-nof-recall.json').read_text())
            self.assertIn(recall['k8s']['urma_dev'], ('raw', 'bond'))
            self.assertEqual(recall['k8s']['target_namespace'], 'mooncake-nof-recall')
        for name in ('benchmark-nof-deployment.yaml.tpl', 'benchmark-nof-pod.yaml.tpl'):
            text = (ROOT / 'configs/_k8s/templates' / name).read_text()
            self.assertEqual(text.count('hugepages-2Mi: 2Gi'), 2)


if __name__ == '__main__':
    unittest.main()
