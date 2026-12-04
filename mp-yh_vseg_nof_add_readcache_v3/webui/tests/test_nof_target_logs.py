"""Build target snapshot commands locally; never contact the controller."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm


class TargetLogTests(unittest.TestCase):
    def test_recall_profiles_collect_both_slots_without_requiring_raid(self):
        for size in ('2node', '16node'):
            with self.subTest(size=size):
                cluster = json.loads((ROOT / 'configs/_k8s' /
                    f'cluster.{size}-nof-recall.json').read_text())
                k8s = cluster['k8s']
                cfg = bm._target_log_config(cluster)
                self.assertEqual(cfg['namespace'], 'mooncake-nof-recall')
                self.assertEqual(k8s['target_pod_label'], 'app=mooncake-store')
                self.assertEqual(k8s['master_pod_label'], 'app=mooncake-master')
                self.assertEqual(k8s['target_log_root'], '/var/log/mooncake/store')
                self.assertTrue(k8s['target_snapshot'])
                self.assertEqual(cfg['raid_bdev'], '')
                self.assert_snapshot_command(cfg, ['bdev_get_iostat'])

    def test_named_and_legacy_filters_are_preserved(self):
        cluster = {'k8s': {'target_namespace': 'test',
                           'controller_workspace': '/work'}}
        cfg = bm._target_log_config(cluster)
        self.assert_snapshot_command(cfg, ['bdev_get_iostat', '--names', 'URMA_RAID0'])
        cluster['k8s']['target_raid_bdev'] = 'Nvme0n1'
        self.assert_snapshot_command(bm._target_log_config(cluster),
                                     ['bdev_get_iostat', '--names', 'Nvme0n1'])

    def test_readcache_stats_are_pulled_per_wrapper(self):
        cfg = {'namespace': 'mooncake-nof-rank', 'log_root': '/var/log/mooncake/store',
               'raid_bdev': 'URMA_RAID0', 'snapshot': True}
        bdevs = json.dumps([
            {'name': 'NoFReadCache1', 'uuid': 'u1',
             'driver_specific': {'readcache': {'base_bdev_name': 'URMA_RAID0'}}},
            {'name': 'URMA_RAID0', 'uuid': 'u2', 'driver_specific': {}},
        ])
        stats = json.dumps({'name': 'NoFReadCache1', 'hits': 123, 'coalesced': 9,
                            'read_requests': 200, 'capacity_bytes': 536870912,
                            'stats_epoch': 1, 'generation': 1})

        def fake_run(controller, args, **kwargs):
            if 'bdev_get_bdevs' in args:
                return (bdevs, 0)
            if 'bdev_readcache_get_stats' in args:
                self.assertIn('NoFReadCache1', args)
                return (stats, 0)
            return ('', 0)

        with tempfile.TemporaryDirectory() as local:
            with patch.object(bm, 'controller_run', side_effect=fake_run) as run, \
                 patch.object(bm, 'controller_exec', side_effect=AssertionError), \
                 patch.object(bm, 'log'):
                bm._pull_one_target_logs({}, cfg, 'target-test', '/stage', local)
            commands = [call.args[1] for call in run.call_args_list]
            pulled = [cmd for cmd in commands if 'bdev_readcache_get_stats' in cmd]
            self.assertEqual(len(pulled), 1)
            self.assertEqual(pulled[0][pulled[0].index('bdev_readcache_get_stats'):],
                             ['bdev_readcache_get_stats', 'NoFReadCache1'])
            target_dir = Path(local) / 'target-test'
            saved = json.loads((target_dir / 'readcache_NoFReadCache1.json').read_text())
            self.assertEqual(saved['hits'], 123)
            self.assertEqual(saved['coalesced'], 9)
            self.assertTrue((target_dir / 'bdev_get_bdevs.json').is_file())
            self.assertFalse((target_dir / 'readcache_URMA_RAID0.json').exists())

    def test_missing_or_malformed_bdevs_never_adds_readcache_calls(self):
        cfg = {'namespace': 'mooncake-nof-rank', 'log_root': '/var/log/mooncake/store',
               'raid_bdev': 'URMA_RAID0', 'snapshot': True}
        for payload in ('', 'not json', '{}', '[{"name": "plain"}]'):
            with self.subTest(payload=payload):
                def fake_run(controller, args, **kwargs):
                    return (payload, 0) if 'bdev_get_bdevs' in args else ('', 0)

                with tempfile.TemporaryDirectory() as local:
                    with patch.object(bm, 'controller_run', side_effect=fake_run) as run, \
                         patch.object(bm, 'controller_exec', side_effect=AssertionError), \
                         patch.object(bm, 'log'):
                        bm._pull_one_target_logs({}, cfg, 'target-test', '/stage', local)
                    commands = [call.args[1] for call in run.call_args_list]
                    self.assertFalse(any('bdev_readcache_get_stats' in c for c in commands))
                    self.assertFalse(list((Path(local) / 'target-test').glob('readcache_*.json')))

    def assert_snapshot_command(self, cfg, expected):
        with tempfile.TemporaryDirectory() as local:
            with patch.object(bm, 'controller_run', return_value=('', 0)) as run, \
                 patch.object(bm, 'controller_exec', side_effect=AssertionError), \
                 patch.object(bm, 'log'):
                bm._pull_one_target_logs({}, cfg, 'target-test', '/stage', local)
            commands = [call.args[1] for call in run.call_args_list]
            iostat = [cmd for cmd in commands if 'bdev_get_iostat' in cmd]
            self.assertEqual(len(iostat), 1)
            cmd = iostat[0]
            self.assertEqual(cmd[cmd.index('bdev_get_iostat'):], expected)
            self.assertTrue((Path(local) / 'target-test' / 'bdev_get_iostat.json').is_file())


if __name__ == '__main__':
    unittest.main()
