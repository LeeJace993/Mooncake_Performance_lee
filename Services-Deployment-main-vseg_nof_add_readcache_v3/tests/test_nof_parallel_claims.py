"""Exercise shared selection/ownership without accessing real disks or nodes."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RANK = '11111111-1111-1111-1111-111111111111'
RECALL = '22222222-2222-2222-2222-222222222222'
POD = '33333333-3333-3333-3333-333333333333'


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ParallelClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pci = self.root / 'pci'
        self.block = self.root / 'block'
        self.shared = self.root / 'shared'
        for folder in (self.pci, self.block, self.shared,
                       self.root / 'drivers/nvme', self.root / 'drivers/vfio-pci'):
            folder.mkdir(parents=True, exist_ok=True)
        self.devices = []
        for i in range(7):
            dev = self.pci / f'0000:{0x30+i:02x}:00.0'
            (dev / 'ns/holders').mkdir(parents=True)
            for key, value in {'class': '0x010802', 'vendor': '0x19e5', 'device': '0x3755'}.items():
                (dev / key).write_text(value)
            (dev / 'driver').symlink_to(self.root / 'drivers/nvme')
            (self.block / f'nvme{i}n1').symlink_to(dev / 'ns')
            self.devices.append(dict(name=f'nvme{i}n1', type='disk', size=32 * 2**30))
        self.scripts = ROOT / 'services/k8s-2-mooncake-deployment-rank/scripts'
        self.selector = load(self.scripts / 'k8s-select_nvme_disks.py')
        self.cleanup = load(self.scripts / 'nof_nvme_cleanup.py')
        self.cleanup.PCI, self.cleanup.BLOCK = self.pci, self.block

    def acquire(self, count, uid, slot):
        with open(self.shared / 'allocation.lock', 'a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            owned = self.selector.claimed_devices(self.shared, self.pci, uid, slot)
            self.selector.reject_existing_vfio_nvme(self.pci, owned)
            selected = self.selector.choose_disks(self.devices, self.block, self.pci, count, owned)
            names = ','.join(disk[1] for disk in selected)
            record = self.cleanup.record(self.shared, uid, POD, names, slot=slot, shared=True)
            return selected, Path(record)

    def bind(self, disks):
        for bdf, _, _ in disks:
            link = self.pci / bdf / 'driver'
            link.unlink()
            link.symlink_to(self.root / 'drivers/vfio-pci')

    def test_seven_disks_split_three_two_two_and_restart_fails_closed(self):
        rank, _ = self.acquire(3, RANK, 0)
        self.bind(rank)
        first, _ = self.acquire(2, RECALL, 0)
        self.bind(first)
        second, _ = self.acquire(2, RECALL, 1)
        groups = [set(d[0] for d in disks) for disks in (rank, first, second)]
        self.assertEqual(len(set.union(*groups)), 7)
        self.assertFalse(groups[0] & groups[1] or groups[0] & groups[2] or groups[1] & groups[2])
        with self.assertRaisesRegex(ValueError, 'unreleased SSD claim'):
            self.acquire(3, RANK, 0)

    def test_pending_claims_are_reserved_before_binding(self):
        rank, _ = self.acquire(3, RANK, 0)
        recall, _ = self.acquire(2, RECALL, 0)
        self.assertFalse({d[0] for d in rank} & {d[0] for d in recall})

    def test_more_than_seven_disks_and_physical_exhaustion(self):
        for i in range(7, 11):
            dev = self.pci / f'0000:{0x30+i:02x}:00.0'
            (dev / 'ns/holders').mkdir(parents=True)
            for key, value in {'class': '0x010802', 'vendor': '0x19e5', 'device': '0x3755'}.items():
                (dev / key).write_text(value)
            (dev / 'driver').symlink_to(self.root / 'drivers/nvme')
            (self.block / f'nvme{i}n1').symlink_to(dev / 'ns')
            self.devices.append(dict(name=f'nvme{i}n1', type='disk', size=32 * 2**30))
        groups = [self.acquire(count, uid, slot)[0]
                  for count, uid, slot in ((7, RANK, 0), (2, RECALL, 0), (2, RECALL, 1))]
        self.assertEqual(len({d[0] for group in groups for d in group}), 11)
        with self.assertRaisesRegex(ValueError, 'need 1 unused whole NVMe SSDs, found 0'):
            self.acquire(1, POD, 0)

    def test_concurrent_claims_use_disjoint_disks(self):
        results, errors = [], []
        barrier = threading.Barrier(3)

        def worker(count, uid, slot):
            try:
                barrier.wait()
                results.append(self.acquire(count, uid, slot)[0])
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=args)
                   for args in ((3, RANK, 0), (2, RECALL, 0), (2, RECALL, 1))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        bdfs = [d[0] for disks in results for d in disks]
        self.assertEqual(len(bdfs), 7)
        self.assertEqual(len(set(bdfs)), 7)

    def test_unknown_vfio_and_changed_identity_are_rejected(self):
        self.bind([('0000:30:00.0', '', 0)])
        with self.assertRaisesRegex(ValueError, 'already bound'):
            self.acquire(2, RECALL, 0)
        (self.pci / '0000:30:00.0/driver').unlink()
        (self.pci / '0000:30:00.0/driver').symlink_to(self.root / 'drivers/nvme')
        disks, _ = self.acquire(3, RANK, 0)
        (self.pci / disks[0][0] / 'device').write_text('0xffff')
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.acquire(2, RECALL, 0)

    def test_release_rank_only_preserves_recall_disks_and_claims(self):
        rank, _ = self.acquire(3, RANK, 0)
        self.bind(rank)
        recall, _ = self.acquire(2, RECALL, 0)
        self.bind(recall)
        writes = []

        def write(path, value):
            path = Path(path)
            if path.name in ('bind', 'unbind'):
                bdf = value.strip()
                writes.append(bdf)
                link = self.pci / bdf / 'driver'
                if link.exists():
                    link.unlink()
                if path.name == 'bind':
                    link.symlink_to(self.root / 'drivers/nvme')
            else:
                writes.append(path.parent.name)

        records = self.cleanup.inspect_records([self.shared], RANK)
        with patch.object(self.cleanup, 'check_unused'), patch.object(self.cleanup, 'write_control', write):
            self.cleanup.restore_records(records, RANK)
        self.assertEqual(set(writes), {d[0] for d in rank})
        self.assertEqual(self.cleanup.inspect_records([self.shared], RANK), [])
        self.assertEqual(len(self.cleanup.inspect_records([self.shared], RECALL)), 1)
        for bdf, _, _ in recall:
            self.assertEqual((self.pci / bdf / 'driver').resolve().name, 'vfio-pci')
        # A repeated stop must not reclaim former rank disks after recall
        # has acquired them. The saved stop plan still contains old records.
        reused, _ = self.acquire(2, RECALL, 1)
        self.bind(reused)
        writes.clear()
        with patch.object(self.cleanup, 'check_unused'), patch.object(self.cleanup, 'write_control', write):
            self.assertEqual(self.cleanup.restore_records(records, RANK), [])
        self.assertEqual(writes, [])


class CoexistenceGuardTests(unittest.TestCase):
    def run_guard(self, role, peer_count='4', allocator='shared-ledger-v1'):
        path = ROOT / f'services/k8s-2-mooncake-deployment-{role}/start.sh'
        text = path.read_text()
        begin = text.index('other_ns_json=')
        end = text.index('INFO "自动准备 URMA', begin)
        peer = {'metadata': {'labels': {
            'mooncake.openai.com/bdev-mode': 'nvme',
            'mooncake.openai.com/nvme-allocation': allocator,
            'mooncake.openai.com/ssd-count': peer_count}}}
        script = '''set -euo pipefail
kubectl() { printf '%s' "$TEST_PEER"; }
die() { echo "$*" >&2; exit 1; }
''' + text[begin:end]
        # The local test host need not have jq. This fixture only implements
        # label lookup; the actual shell coexistence decisions run unchanged.
        with tempfile.TemporaryDirectory() as tmp:
            jq = Path(tmp) / 'jq'
            jq.write_text('#!/usr/bin/env python3\nimport json,re,sys\n'
                'key=re.search(r\'labels\\["([^"]+)"\\]\',sys.argv[-1]).group(1)\n'
                'print(json.load(sys.stdin)["metadata"]["labels"].get(key,""))\n')
            jq.chmod(0o700)
            return subprocess.run(['bash', '-c', script], text=True, capture_output=True,
                env=dict(os.environ, BDEV_MODE='nvme', SSD_COUNT='3',
                         TEST_PEER=json.dumps(peer),
                         PATH=tmp + os.pathsep + os.environ['PATH']))

    def test_real_guard_allows_user_counts_and_rejects_legacy(self):
        for role in ('rank', 'recall'):
            result = self.run_guard(role)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.run_guard(role, peer_count='7')
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.run_guard(role, allocator='')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('compatible allocation ledger', result.stderr)


if __name__ == '__main__':
    unittest.main()
