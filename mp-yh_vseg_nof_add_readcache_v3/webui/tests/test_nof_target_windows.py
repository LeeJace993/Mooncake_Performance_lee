"""Exercise target-window collection/comparison with local RPC fixtures only."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm
from scripts.readcache_report import render_report, histogram_cells
from scripts.readcache_experiment import COUNTERS, compare_target_windows, profiling_delta


def endpoint(phase, busy, idle, throttled):
    return {'schema': 1, 'phase': phase, 'quiesced': True, 'errors': [], 'targets': {
        'rank/store': {'uid': 'pod', 'containers': [['target', 'image', 0, 'started']],
            'bdev_identity': [['disk', 'uuid']], 'caches': {},
            'iostat': {'bdevs': [{'name': 'disk', 'bytes_read': busy * 4096,
                'bytes_written': busy * 4096, 'num_read_ops': busy}]},
            'cpu': {'nr_periods': busy + idle, 'nr_throttled': throttled},
            'reactors': {'tick_rate': 100, 'reactors': [
                {'lcore': 2, 'busy': busy, 'idle': idle}]},
            'threads': {'tick_rate': 100, 'threads': [
                {'id': 1, 'name': 'poller', 'busy': busy, 'idle': idle}]}}}}


def profile(samples):
    return {'schema': 1, 'sample_interval': 1024, 'clock': 'monotonic_wall_ns',
            'counter_scope': 'bdev_lifetime', 'sampled_calls': samples,
            'stages': {'lock_wait': {'samples': samples, 'total_ns': samples * 50,
                'units': 0, 'max_ns': 50 if samples else 0,
                'histogram': [samples] + [0] * 15}}}


class TargetWindowTests(unittest.TestCase):
    def test_plain_target_uses_window_delta_not_lifetime_busy(self):
        a = endpoint('before', 100, 9900, 10)
        b = endpoint('after', 900, 10100, 12)
        result = compare_target_windows(a, b)
        self.assertTrue(result['valid'], result)
        target = result['targets']['rank/store']
        self.assertEqual(target['cpu_delta']['nr_throttled'], 2)
        self.assertEqual(target['bdev_iostat_delta']['disk']['bytes_read'], 800 * 4096)
        self.assertEqual(target['reactors'][0]['busy_fraction'], .8)
        self.assertEqual(target['reactors'][0]['observed_seconds'], 10)
        for mutation in ['uid', 'containers', 'bdev_identity']:
            bad = copy.deepcopy(b)
            bad['targets']['rank/store'][mutation] = ['replacement']
            self.assertFalse(compare_target_windows(a, bad)['valid'], mutation)
        for mutation in ['errors', 'quiesced', 'phase']:
            bad = copy.deepcopy(b)
            bad[mutation] = {'errors': ['RPC failed'], 'quiesced': False,
                             'phase': 'before'}[mutation]
            self.assertFalse(compare_target_windows(a, bad)['valid'], mutation)

    def test_sampled_histograms_and_counter_reset_are_explicit(self):
        p = profiling_delta(profile(10), profile(30))
        self.assertEqual(p['sampled_calls'], 20)
        stage = p['stages']['lock_wait']
        self.assertEqual(stage['histogram'], [20] + [0] * 15)
        self.assertEqual(stage['average_ns'], 50)
        self.assertEqual(stage['lifetime_max_ns_after'], 50)
        self.assertIsNone(profiling_delta(profile(0), profile(0))['stages']['lock_wait']['average_ns'])
        with self.assertRaises(ValueError):
            profiling_delta(profile(30), profile(10))
        bad = profile(30)
        bad['sample_interval'] = 64
        with self.assertRaises(ValueError):
            profiling_delta(profile(10), bad)

    def test_capture_keeps_after_endpoint_and_deltas_without_log_pull(self):
        cluster = {'_controller': {}, 'k8s': {'target_namespace': 'rank',
            'controller_workspace': '/work', 'target_snapshot': True}}
        pod = {'metadata': {'name': 'store', 'uid': 'pod'}, 'status': {'phase': 'Running', 'podIP': '10.1.0.1',
            'containerStatuses': [{'name': 'target', 'imageID': 'image', 'restartCount': 0,
                                  'state': {'running': {'startedAt': 'started'}}}]}}
        tick = [100]
        def run(controller, argv, **kwargs):
            if argv[-1] == 'jsonpath={.items[*].metadata.name}':
                return 'master', 0
            if 'python3' in argv:
                return json.dumps({'views': [{'vsegment_id': 'v0', 'members': [{'segment_id': 's0'}]}],
                                   'endpoints': {'s0': 'traddr:10.1.0.1 ns:1'}}), 0
            if 'nvmf_get_subsystems' in argv:
                return json.dumps([{'nqn': 'nqn:test', 'namespaces': [{'nsid': 1, 'bdev_name': 'disk'}]}]), 0
            if argv[2:4] == ['get', 'pods']:
                return json.dumps({'items': [pod]}), 0
            if 'bdev_get_bdevs' in argv:
                return json.dumps([{'name': 'disk', 'uuid': 'uuid', 'product_name': 'NVMe disk'}]), 0
            if 'bdev_get_iostat' in argv:
                self.assertNotIn('--names', argv)
                return json.dumps({'tick_rate': 100, 'bdevs': [{'name': 'disk', 'bytes_written': tick[0]}]}), 0
            if 'framework_get_reactors' in argv:
                return json.dumps({'tick_rate': 100, 'reactors': [
                    {'lcore': 2, 'busy': tick[0], 'idle': 1000}]}), 0
            if 'thread_get_stats' in argv:
                return json.dumps({'tick_rate': 100, 'threads': [
                    {'id': 1, 'name': 'poller', 'busy': tick[0], 'idle': 1000}]}), 0
            if 'sh' in argv:
                return 'nr_periods {}\nnr_throttled 0\n'.format(tick[0]), 0
            self.fail('unexpected remote command: ' + repr(argv))
        with tempfile.TemporaryDirectory() as local, \
             patch.object(bm, 'controller_run', side_effect=run), \
             patch.object(bm, 'controller_exec', side_effect=AssertionError), \
             patch.object(bm, 'log'):
            bm.capture_target_window(cluster, local, '8MB', 'before')
            tick[0] = 200
            bm.capture_target_window(cluster, local, '8MB', 'after')
            root = Path(local) / 'target_windows/8MB'
            after = json.loads((root / 'after.json').read_text())
            self.assertFalse(after['errors'], after)
            result = json.loads((root / 'compare.json').read_text())
            self.assertTrue(result['valid'], result)
            disk, = result['ssd_distribution']
            self.assertEqual((disk['before_first'], disk['after_members'], disk['write_bytes']), (1, 1, 100))
            self.assertIn('窗口校验通过', (root / 'compare.html').read_text())
            self.assertEqual(result['targets']['rank/store']['reactors'][0]['busy_ticks'], 100)
            bm.capture_target_window(cluster, local, '8MB', 'after', quiesced=False)
            result = json.loads((root / 'compare.json').read_text())
            self.assertFalse(result['valid'])
            self.assertIn('窗口校验失败', (root / 'compare.html').read_text())

    def test_cache_window_retains_profile_deltas_and_rejects_clean_reset(self):
        a = endpoint('before', 100, 9900, 0)
        b = endpoint('after', 200, 9950, 0)
        for item, n in [(a, 0), (b, 10)]:
            t = item['targets']['rank/store']
            stats = dict.fromkeys(COUNTERS, 0)
            stats.update(stats_epoch=1, generation=1, enabled=True, populate_on_write=False,
                capacity_bytes=65536, max_io_bytes=4096, allocated_bytes=16384,
                pinned_bytes=0, read_requests=n, miss_leaders=n, read_bytes=n*4096,
                miss_bytes=n*4096, profiling=profile(n))
            t['caches'] = {'cache': {'uuid': 'cache', 'base_bdev': 'disk', 'stats': stats}}
            t['iostat'] = {'bdevs': [{'name': 'disk', 'bytes_read': n*4096,
                'bytes_written': n*4096, 'num_read_ops': n}]}
        result = compare_target_windows(a, b)
        self.assertTrue(result['valid'], result)
        self.assertEqual(result['targets']['rank/store']['profiling']['cache']['sampled_calls'], 10)
        stats = b['targets']['rank/store']['caches']['cache']['stats']
        stats.update(read_requests=0, miss_leaders=0, read_bytes=0, miss_bytes=0)
        write_only = compare_target_windows(a, b)
        self.assertTrue(write_only['valid'], write_only)
        self.assertIsNone(write_only['caches']['rank/store/cache']['accounted_read_avoidance'])
        stats['stats_epoch'] = 2
        self.assertFalse(compare_target_windows(a, b)['valid'])

    def test_leaf_latency_and_real_nvme_flush_are_window_deltas(self):
        before, after = endpoint('before', 10, 1000, 0), endpoint('after', 20, 2000, 0)
        for item, n in ((before, 10), (after, 30)):
            t = item['targets']['rank/store']
            t['iostat'] = {'tick_rate': 2_000_000, 'bdevs': [
                {'name': 'disk', 'num_read_ops': 1, 'read_latency_ticks': 200,
                 'num_write_ops': n, 'write_latency_ticks': n * 6}]}
            t['bdev_details'] = {'disk': {'uuid': 'uuid', 'product': 'NVMe disk',
                'nvme_flush': {'enable_flush': True, 'write_cache': True,
                               'completions': n, 'total_ticks': n * 40}}}
        result = compare_target_windows(before, after)
        self.assertTrue(result['valid'], result)
        t = result['targets']['rank/store']
        self.assertEqual(t['bdev_latency_us']['disk'], {'read': None, 'write': 3.0})
        self.assertEqual(t['nvme_flush']['disk']['completions'], 20)
        self.assertEqual(t['nvme_flush']['disk']['average_us'], 20.0)
        self.assertIn('NVMe disk', render_report(result))
        after['targets']['rank/store']['iostat']['tick_rate'] *= 2
        self.assertFalse(compare_target_windows(before, after)['valid'])

    def test_histogram_percentiles_show_bucket_bounds_and_overflow(self):
        v = {'samples': 100, 'histogram': [50, 45] + [0] * 13 + [5]}
        html = histogram_cells(v)
        self.assertIn('<td>≤ 1.024</td><td>≤ 2.048</td><td>> 16,777.216</td>', html)
        v['samples'] = 101
        self.assertNotIn('<meter', histogram_cells(v))
        self.assertIn('&lt;broken&gt;', render_report({'errors': ['<broken>']}))

    def test_partial_capture_is_saved_as_error_instead_of_zero_activity(self):
        cluster = {'_controller': {}, 'k8s': {'target_namespace': 'rank',
            'controller_workspace': '/work', 'target_snapshot': True}}
        with tempfile.TemporaryDirectory() as local, \
             patch.object(bm, 'controller_run', return_value=('RPC unavailable', 1)), \
             patch.object(bm, 'log'):
            bm.capture_target_window(cluster, local, '8MB', 'before')
            data = json.loads((Path(local) / 'target_windows/8MB/before.json').read_text())
            self.assertTrue(data['errors'])
            self.assertFalse(data['targets'])


if __name__ == '__main__':
    unittest.main()
