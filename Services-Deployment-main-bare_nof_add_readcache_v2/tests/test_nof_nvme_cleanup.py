"""Owned-SSD release regression tests; all PCI writes use a fake sysfs."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'services/k8s-2-mooncake-deployment-rank/scripts/nof_nvme_cleanup.py'


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('nvme_cleanup', SOURCE)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.m.PCI = self.root / 'pci'
        self.m.BLOCK = self.root / 'block'
        self.m.PCI.mkdir()
        self.m.BLOCK.mkdir()
        self.uid = '11111111-1111-1111-1111-111111111111'
        self.pod = '22222222-2222-2222-2222-222222222222'
        self.writes = []
        self.busy = patch.object(self.m, 'check_unused')
        self.busy.start()
        self.addCleanup(self.busy.stop)
        self.writer = patch.object(self.m, 'write_control', side_effect=self.write)
        self.writer.start()
        self.addCleanup(self.writer.stop)

    def device(self, bdf, name, driver='nvme'):
        d = self.m.PCI / bdf
        d.mkdir()
        for key, value in {'class': '0x010802', 'vendor': '0x19e5', 'device': '0x3755'}.items():
            (d / key).write_text(value)
        (self.root / driver).mkdir(exist_ok=True)
        (d / 'driver').symlink_to(self.root / driver)
        (self.m.BLOCK / name).symlink_to(d)
        return d

    def bind(self, bdf, driver):
        link = self.m.PCI / bdf / 'driver'
        link.unlink(missing_ok=True)
        if driver:
            (self.root / driver).mkdir(exist_ok=True)
            link.symlink_to(self.root / driver)

    def write(self, path, value):
        self.writes.append((str(path), value))
        bdf = value.strip()
        if path.name == 'unbind':
            self.bind(bdf, None)
        elif path.name == 'bind':
            self.bind(bdf, path.parent.name)

    def lease(self):
        self.device('0000:27:00.0', 'nvme0n1')
        path = self.m.record(self.root / 'logs', self.uid, self.pod, 'nvme0n1')
        self.bind('0000:27:00.0', 'vfio-pci')
        return self.m.inspect_records([str(self.root / 'logs')], self.uid)

    def test_record_precedes_takeover_and_only_owned_device_is_released(self):
        records = self.lease()
        self.device('0000:28:00.0', 'nvme1n1', 'vfio-pci')
        self.m.restore_records(records, self.uid)
        self.assertEqual(self.m.driver('0000:27:00.0'), 'nvme')
        self.assertEqual(self.m.driver('0000:28:00.0'), 'vfio-pci')
        self.assertTrue(json.loads(Path(records[0]['path']).read_text())['released'])

    def test_busy_device_blocks_all_writes(self):
        records = self.lease()
        with patch.object(self.m, 'check_unused', side_effect=RuntimeError('busy')):
            with self.assertRaisesRegex(RuntimeError, 'busy'):
                self.m.restore_records(records, self.uid)
        self.assertEqual(self.writes, [])

    def test_other_namespace_record_is_rejected(self):
        records = self.lease()
        with self.assertRaises(ValueError):
            self.m.restore_records(records, self.pod)
        self.assertEqual(self.writes, [])

    def test_repeated_stop_does_not_touch_device_reused_after_release(self):
        records = self.lease()
        self.m.restore_records(records, self.uid)
        self.bind('0000:27:00.0', 'vfio-pci')
        self.writes.clear()
        self.m.restore_records(records, self.uid)
        self.assertEqual(self.writes, [])

    def test_hardware_identity_change_is_rejected(self):
        records = self.lease()
        (self.m.PCI / '0000:27:00.0/device').write_text('0xdead')
        with self.assertRaises(ValueError):
            self.m.restore_records(records, self.uid)
        self.assertEqual(self.writes, [])

    def test_bind_failure_can_be_retried_from_unbound_state(self):
        records = self.lease()
        def fail_bind(path, value):
            if path.name == 'bind':
                raise OSError('bind failed')
            self.write(path, value)
        with patch.object(self.m, 'write_control', side_effect=fail_bind):
            with self.assertRaises(OSError):
                self.m.restore_records(records, self.uid)
        self.assertFalse(json.loads(Path(records[0]['path']).read_text())['released'])
        self.m.restore_records(records, self.uid)
        self.assertEqual(self.m.driver('0000:27:00.0'), 'nvme')

    def test_namespace_still_present_blocks_restore(self):
        records = self.lease()
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps(dict(namespace='mooncake-nof-rank', namespace_uid=self.uid,
                                        nodes=[dict(name='worker05', ip='192.0.2.1', records=records)])))
        with patch.object(self.m, 'command', return_value='{}'), patch.object(self.m, 'remote') as remote:
            with self.assertRaisesRegex(RuntimeError, 'namespace still exists'):
                self.m.finish('mooncake-nof-rank', plan)
            remote.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_snapshot_uses_actual_hostpaths_and_keeps_namespace_uid(self):
        records = self.lease()
        namespace = dict(metadata=dict(uid=self.uid, labels={
            'mooncake.openai.com/managed-by': 'nof-vsegment-rank',
            'mooncake.openai.com/bdev-mode': 'nvme'}))
        spec = dict(containers=[dict(env=[dict(name='NOF_NVME_OWNER_UID', value=self.uid)])],
                    volumes=[dict(name='mooncake-logs', hostPath=dict(path=str(self.root/'logs')))])
        ds = dict(spec=dict(template=dict(spec=spec)))
        nodes = [dict(metadata=dict(name='master'), status=dict(
            capacity={'unifiedbus.com/ub_net_device': '1'},
            addresses=[dict(type='InternalIP', address='192.0.2.1')]))]
        plan = self.root/'plan.json'
        with patch.object(self.m, 'command', return_value=json.dumps(namespace)), \
                patch.object(self.m, 'kubectl', side_effect=[dict(items=[ds]), dict(items=[]), dict(items=nodes)]), \
                patch.object(self.m, 'remote', return_value=records) as remote:
            self.m.snapshot('mooncake-nof-rank', plan)
            self.assertEqual(remote.call_args.args,
                ('192.0.2.1', 'node-inspect', dict(roots=[str(self.root/'logs')], uid=self.uid)))
        saved = json.loads(plan.read_text())
        self.assertEqual(saved['namespace_uid'], self.uid)
        self.assertEqual(saved['nodes'][0]['records'], records)

    def test_legacy_nvme_workload_is_rejected_before_namespace_deletion(self):
        namespace = dict(metadata=dict(uid=self.uid, labels={
            'mooncake.openai.com/managed-by': 'nof-vsegment-rank',
            'mooncake.openai.com/bdev-mode': 'nvme'}))
        ds = dict(spec=dict(template=dict(spec=dict(containers=[dict(env=[])], volumes=[]))))
        with patch.object(self.m, 'command', return_value=json.dumps(namespace)), \
                patch.object(self.m, 'kubectl', side_effect=[dict(items=[ds]), dict(items=[])]):
            with self.assertRaisesRegex(ValueError, 'legacy NVMe Store'):
                self.m.snapshot('mooncake-nof-rank', self.root/'plan.json')
        self.assertFalse((self.root/'plan.json').exists())

    def test_lease_created_during_shutdown_is_included_and_plan_is_durable(self):
        records = self.lease()
        plan = self.root/'plan.json'
        plan.write_text(json.dumps(dict(namespace='mooncake-nof-rank', namespace_uid=self.uid,
            roots=[str(self.root/'logs')], nodes=[dict(name='worker05', ip='192.0.2.1', records=[])])))
        def remote(ip, action, payload):
            if action == 'node-inspect':
                return records
            # The late claim must already be in the saved retry plan.
            self.assertEqual(json.loads(plan.read_text())['nodes'][0]['records'], records)
            return self.m.restore_records(payload['records'], payload['uid'])
        with patch.object(self.m, 'command', return_value=''), patch.object(self.m, 'remote', side_effect=remote):
            self.m.finish('mooncake-nof-rank', plan)
        self.assertEqual(self.m.driver('0000:27:00.0'), 'nvme')
        self.assertTrue(json.loads(plan.read_text())['completed'])

    def test_host_vfio_fd_is_detected(self):
        self.lease()
        group = self.root/'groups/7'
        (group/'devices').mkdir(parents=True)
        (self.m.PCI/'0000:27:00.0/iommu_group').symlink_to(group)
        self.m.VFIO = self.root/'vfio'
        self.m.VFIO.mkdir()
        # /dev/null supplies a harmless character-device rdev for the fixture.
        (self.m.VFIO/'7').symlink_to('/dev/null')
        self.m.PROC = self.root/'proc'
        fds = self.m.PROC/'123/fd'
        fds.mkdir(parents=True)
        fd = fds/'4'
        fd.symlink_to('/dev/null')
        original = self.m.os.readlink
        def readlink(path, *args, **kwargs):
            return '/dev/vfio/7' if Path(path) == fd else original(path, *args, **kwargs)
        self.busy.stop()
        with patch.object(self.m.os, 'readlink', side_effect=readlink):
            with self.assertRaisesRegex(RuntimeError, 'SSD still in use'):
                self.m.check_unused({'0000:27:00.0'})


class StopOrderTests(unittest.TestCase):
    def run_stop(self, failure=''):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'bin').mkdir()
            stop = ROOT / 'services/k8s-2-mooncake-deployment-rank/stop.sh'
            (root / 'stop.sh').write_bytes(stop.read_bytes())
            # Emulate API state and record order; never access a cluster.
            (root / 'bin/kubectl').write_text('''#!/bin/bash
case "$1" in
cluster-info) exit 0 ;;
get) [ ! -f "$TEST_ROOT/deleted" ] || exit 1;
     case "$*" in *jsonpath*) echo uid ;; *) echo '{}' ;; esac ;;
delete) echo delete >> "$TEST_ROOT/events"; touch "$TEST_ROOT/deleted" ;;
esac
''')
            (root / 'bin/jq').write_text('#!/bin/sh\nif [ "$2" = .namespace_uid ]; then echo uid; else cat >/dev/null; echo nof-vsegment-rank; fi\n')
            (root / 'scripts/nof_nvme_cleanup.py').write_text('''import os,sys
from pathlib import Path
root=Path(os.environ['TEST_ROOT'])
with (root/'events').open('a') as f: f.write(sys.argv[1]+'\\n')
if sys.argv[1] == os.environ['TEST_FAILURE']: sys.exit(1)
if sys.argv[1] == 'finish' and not (root/'deleted').exists(): sys.exit(8)
''')
            for path in (root / 'bin').iterdir():
                path.chmod(0o700)
            env = dict(os.environ, PATH=str(root/'bin')+os.pathsep+os.environ['PATH'],
                       TEST_ROOT=str(root), TEST_FAILURE=failure)
            proc = subprocess.run(['bash', str(root/'stop.sh')], env=env,
                                  capture_output=True, text=True)
            return proc.returncode, (root/'events').read_text().splitlines()

    def test_webui_waits_for_the_complete_stop_script(self):
        # Run the actual async stop_service body without optional WebUI deps.
        import ast
        import asyncio
        import shlex
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        executor = ast.parse((ROOT/'webui/backend/executor.py').read_text())
        function = next(n for n in executor.body if isinstance(n, ast.AsyncFunctionDef)
                        and n.name == 'stop_service')
        future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
        module = ast.fix_missing_locations(ast.Module(body=[future, function], type_ignores=[]))
        env = dict(shell_ws=lambda x: x, shlex=shlex, ExecError=RuntimeError,
                   build_kill_stop_command=lambda *a, **k: 'kill',
                   build_stop_script_command=lambda *a, **k: 'bash stop.sh')
        exec(compile(module, str(ROOT/'webui/backend/executor.py'), 'exec'), env)
        pool = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(
            ok=True, stdout='', stderr='', exit_code=0)))
        service = SimpleNamespace(workspace='/tmp/service', stop=SimpleNamespace(script='stop.sh', timeout=5))
        asyncio.run(env['stop_service'](pool, SimpleNamespace(), service))
        self.assertEqual(pool.run.call_args_list[-1].kwargs['timeout'], 300)
        self.assertEqual(pool.run.call_args_list[0].kwargs['timeout'], 65)

    def test_restore_happens_only_after_namespace_removal(self):
        code, events = self.run_stop()
        self.assertEqual(code, 0)
        self.assertEqual(events, ['snapshot', 'delete', 'finish'])

    def test_failed_snapshot_leaves_namespace_intact(self):
        code, events = self.run_stop('snapshot')
        self.assertNotEqual(code, 0)
        self.assertEqual(events, ['snapshot'])

    def test_failed_restore_is_reported_as_failed_stop(self):
        code, events = self.run_stop('finish')
        self.assertNotEqual(code, 0)
        self.assertEqual(events, ['snapshot', 'delete', 'finish'])


if __name__ == '__main__':
    unittest.main()
