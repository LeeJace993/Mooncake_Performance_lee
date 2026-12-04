"""Local replay of compact log transfers. No controller or cluster is used."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm
import utils
from scripts.nof_log_summary import mark, scan
from scripts.nof_log_report import write_report


class SourceLogTests(unittest.TestCase):
    def test_scan_at_source_including_retry_and_smoke_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'outputs'
            base = 'kv0123456789.i0_p123.kvtest_3.5MB'
            log = Path(tmp) / (base + '.log.glog')
            log.write_text('trace_id[abc] get_breakdown key[<key>] read_us[24] total_us[33]\n' +
                           'allocation failed\n' * 2)
            node = {'kind': 'k8s-pod', '_pod': 'pod', '_ns': 'rank', 'ip': 'local-fixture',
                    '_controller': {'_compact_logs': True}}
            def local_python(controller, argv, **kwargs):
                self.assertEqual(argv[:6], ['-n', 'rank', 'exec', 'pod', '--', 'python3'])
                proc = subprocess.run([sys.executable, *argv[6:]], capture_output=True, text=True)
                return proc.stdout + proc.stderr, proc.returncode
            with patch.object(utils, 'ssh_check_output', return_value=str(log)), \
                 patch.object(utils, 'controller_run', side_effect=local_python) as run, \
                 patch.object(utils, 'controller_mkdir', side_effect=AssertionError):
                group = [(node, [str(log)], 'i0')]
                self.assertEqual(bm._pipeline_pull_parallel({}, group, str(out), False), 0)
                self.assertEqual(bm._pipeline_pull_parallel({}, group, str(out), False), 0)
                self.assertEqual(run.call_count, 1)
            saved = out / (log.name + '.diagnostics.json')
            data = json.loads(saved.read_text())
            self.assertEqual(data['allocation_failures'], 2)
            self.assertEqual(data['histograms']['get_breakdown']['total_us'], {'64': 1})
            self.assertFalse((out / log.name).exists())
            (out / (base + '.summary.json')).write_text('{"operations":{"get":{"success":1}}}')
            (out / (base + '.log.diagnostics.json')).write_text('{"allocation_failures":0}')
            with self.assertRaisesRegex(RuntimeError, 'allocation failure'):
                bm._kvtest_require_success_summaries(out, [{'_base': base, '_kvtest_role': 'reader'}], 'put', 'get')
            write_report([saved], out / 'report.html')
            report = (out / 'report.html').read_text()
            self.assertIn('3.5MB · get_breakdown', report)
            self.assertIn('&lt;key&gt;', report)
            self.assertEqual(utils.compact_log_name({}, str(log)), log.name)

    def test_target_window_and_invalid_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'pod/run.1/nvmf_tgt.log'
            path.parent.mkdir(parents=True)
            path.write_text('old error\n')
            cursor = mark(tmp, 'pod')
            with path.open('a') as f:
                for n, ticks in ((30, 100), (40, 400)):
                    f.write(f'==== URMA target timing breakdown (hz=1000000) ====\n'
                            f'  W9 exec->cpl (SSD): {ticks} ticks, n={n}, avg=3000 ns\n')
                f.write('URMA_SLOW_IO opcode=2 trace_seq=9 roundtrip_us=12 target_valid=0 bdev_us=0\n'
                        'URMA_DIAG role=target stage=cr_error status=8\n')
            result = scan(path, cursor)
            self.assertEqual(result['lines'], 6)
            self.assertEqual(result['target_stages']['W9 exec->cpl (target)'],
                             dict(count=10, total_us=300, intervals=1))
            self.assertNotIn('bdev_us', result['metrics']['URMA_SLOW_IO / read / target unavailable'])
            self.assertEqual(result['diagnostics']['target/cr_error/8'], 1)
            path.write_text('rotated\n')
            self.assertTrue(scan(path, cursor)['warnings'])

    def test_compact_service_writes_offline_report_and_bounded_tails(self):
        cluster = {'_controller': {'_compact_logs': True}, 'k8s': {
            'target_namespace': 'rank', 'target_snapshot': False, 'controller_workspace': '/work'}}
        with tempfile.TemporaryDirectory() as d, \
             patch.object(bm, '_kubectl_pod_names', side_effect=[['store'], ['master']]), \
             patch.object(bm, 'pod_log_summary', side_effect=RuntimeError('target rotated')), \
             patch.object(bm, 'controller_run', return_value=('tail', 0)) as run, \
             patch.object(bm, 'controller_exec', side_effect=AssertionError), \
             patch.object(bm, 'controller_get_dir', side_effect=AssertionError):
            bm.pull_service_logs(cluster, d)
            self.assertIn('target rotated', (Path(d) / 'log-report.html').read_text())
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all('--limit-bytes=16384' in call.args[1] for call in run.call_args_list))


if __name__ == '__main__':
    unittest.main()
