#!/usr/bin/env python3
"""Record this namespace incarnation's SSDs; release only those SSDs after stop."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import uuid

PCI = Path('/sys/bus/pci/devices')
BLOCK = Path('/sys/block')
PROC = Path('/proc')
VFIO = Path('/dev/vfio')
UID = re.compile(r'[a-fA-F0-9-]{36}\Z')
BDF = re.compile(r'[a-fA-F0-9]{4}:[a-fA-F0-9]{2}:[a-fA-F0-9]{2}\.[0-7]\Z')
IDENTITY = ('class', 'vendor', 'device')


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.write-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def driver(bdf):
    link = PCI / bdf / 'driver'
    return link.resolve(strict=True).name if link.exists() else None


def identity(bdf):
    return {key: (PCI / bdf / key).read_text().strip() for key in IDENTITY}


def validate(data, uid):
    if not UID.fullmatch(uid) or data.get('namespace_uid') != uid or data.get('version') != 1:
        raise ValueError('SSD record namespace UID/version mismatch')
    if not UID.fullmatch(data.get('pod_uid', '')) or type(data.get('released')) is not bool:
        raise ValueError('invalid SSD record owner/state')
    if not isinstance(data.get('devices'), list) or not data['devices']:
        raise ValueError('empty SSD record')
    if data.get('shared_allocation') and (
            type(data.get('store_slot')) is not int or data['store_slot'] not in (0, 1)
            or not Path(data.get('allocation_root', '')).is_absolute()):
        raise ValueError('invalid shared allocation metadata')
    for item in data['devices']:
        if (not BDF.fullmatch(item.get('bdf', '')) or item.get('original_driver') != 'nvme'
                or not str(item.get('class', '')).startswith('0x0108')
                or not all(key in item for key in IDENTITY)):
            raise ValueError('invalid SSD record device')


def record(root, uid, pod_uid, names, slot=0, shared=False):
    devices = []
    for name in names.split(','):
        if not re.fullmatch(r'nvme[0-9]+n[0-9]+', name):
            raise ValueError('invalid selected NVMe name: ' + name)
        matches = [p for p in (BLOCK / name).resolve(strict=True).parts if BDF.fullmatch(p)]
        if not matches or driver(matches[-1]) != 'nvme':
            raise ValueError('selected SSD is not bound to nvme: ' + name)
        bdf = matches[-1]
        if any(d['bdf'] == bdf for d in devices):
            raise ValueError('duplicate selected NVMe controller')
        devices.append(dict(identity(bdf), bdf=bdf, original_driver='nvme'))
    data = dict(version=1, namespace_uid=uid, pod_uid=pod_uid, released=False, devices=devices)
    if shared:
        if slot not in (0, 1):
            raise ValueError('invalid Store slot')
        data.update(shared_allocation=True, allocation_root=str(Path(root)), store_slot=slot)
    validate(data, uid)
    # A new record per attempt preserves partial takeovers across container restarts.
    folder = Path(root) / '.nof-nvme' / uid
    folder.mkdir(parents=True, exist_ok=True)
    name = folder / (pod_uid + '-' + str(uuid.uuid4()) + '.json')
    atomic_json(name, data)
    return str(name)


def inspect_records(roots, uid):
    if not UID.fullmatch(uid):
        raise ValueError('invalid namespace UID')
    records = []
    for root in sorted(set(roots)):
        for path in sorted((Path(root) / '.nof-nvme' / uid).glob('*.json')):
            data = json.loads(path.read_text())
            validate(data, uid)
            if not data['released']:
                records.append(dict(path=str(path), data=data))
    return records


def check_unused(bdfs):
    """Check host processes, including targets left by a force-deleted Pod."""
    rdevs = set()
    for bdf in bdfs:
        dev = PCI / bdf
        nodes = []
        group = dev / 'iommu_group'
        if group.exists():
            gid = group.resolve(strict=True).name
            nodes += [VFIO / gid, VFIO / ('noiommu-' + gid)]
            # Group ownership is shared; do not detach a sibling controller.
            for mate in (group / 'devices').iterdir():
                if mate.name not in bdfs and driver(mate.name) == 'vfio-pci':
                    raise RuntimeError('VFIO group also contains unowned device: ' + mate.name)
        nodes += [VFIO / 'devices' / p.name for p in (dev / 'vfio-dev').glob('vfio*')]
        found = False
        for node in nodes:
            if node.exists() and stat.S_ISCHR(node.stat().st_mode):
                rdevs.add(node.stat().st_rdev)
                found = True
        if driver(bdf) == 'vfio-pci' and not found:
            raise RuntimeError('cannot identify VFIO device node for ' + bdf)
    for process in PROC.glob('[0-9]*'):
        try:
            fds = list((process / 'fd').iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
                # Device FDs obtained by ioctl may outlive the group FD.
                if 'vfio' in target and target.startswith('anon_inode:'):
                    raise RuntimeError('anonymous VFIO device FD still open: ' + str(fd))
                if target.startswith('/dev/vfio/'):
                    info = fd.stat()
                    if stat.S_ISCHR(info.st_mode) and info.st_rdev in rdevs:
                        raise RuntimeError('SSD still in use: ' + str(fd))
            except (FileNotFoundError, ProcessLookupError):
                continue


def write_control(path, value):
    Path(path).write_text(value)


def restore_records(records, uid):
    # Serialize release against selection and binding in both namespaces.
    # All targets use the same hostPath; legacy per-service ledgers still work.
    with contextlib.ExitStack() as stack:
        roots = sorted({entry['data']['allocation_root'] for entry in records
                        if entry['data'].get('shared_allocation')})
        default_root = Path('/var/lib/mooncake/nof-nvme-claims')
        if default_root.exists() and str(default_root) not in roots:
            roots.append(str(default_root))
        for root in sorted(set(roots)):
            for entry in records:
                if entry['data'].get('allocation_root') == root:
                    validate(entry['data'], uid)
                    if not Path(entry['path']).is_relative_to(Path(root) / '.nof-nvme' / uid):
                        raise ValueError('shared allocation ledger path mismatch')
            lock = stack.enter_context(open(Path(root) / 'allocation.lock', 'a+'))
            fcntl.flock(lock, fcntl.LOCK_EX)
            owned = set()
            for entry in records:
                current = json.loads(Path(entry['path']).read_text())
                validate(current, uid)
                if not current['released']:
                    owned.update(d['bdf'] for d in current['devices'])
            for path in (Path(root) / '.nof-nvme').glob('*/*.json'):
                data = json.loads(path.read_text())
                validate(data, path.parent.name)
                if data['released'] or data['namespace_uid'] == uid:
                    continue
                if owned & {d['bdf'] for d in data['devices']}:
                    raise ValueError('SSD is reserved by another namespace; refusing legacy release')
        return restore_records_locked(records, uid)


def restore_records_locked(records, uid):
    pending = []
    for entry in records:
        expected = entry['data']
        validate(expected, uid)
        current = json.loads(Path(entry['path']).read_text())
        validate(current, uid)
        # Retry must never reclaim a disk already released and reused elsewhere.
        comparable = dict(current, released=expected['released'])
        if comparable != expected:
            raise ValueError('SSD record changed: ' + entry['path'])
        if current['released']:
            continue
        for item in current['devices']:
            bdf = item['bdf']
            if identity(bdf) != {k: item[k] for k in IDENTITY}:
                raise ValueError('PCI identity changed: ' + bdf)
            if driver(bdf) not in ('nvme', 'vfio-pci', None):
                raise ValueError('unexpected driver: ' + bdf)
        pending.append((entry['path'], current))
    bdfs = {d['bdf'] for _, data in pending for d in data['devices']}
    if not bdfs:
        return []
    check_unused(bdfs)
    restored = []
    for path, data in pending:
        for item in data['devices']:
            bdf = item['bdf']
            if driver(bdf) != 'nvme':
                write_control(PCI / bdf / 'driver_override', '\n')
                if driver(bdf) == 'vfio-pci':
                    write_control(PCI.parent / 'drivers/vfio-pci/unbind', bdf + '\n')
                write_control(PCI.parent / 'drivers/nvme/bind', bdf + '\n')
            # Also clear an override left by a failure before unbind.
            write_control(PCI / bdf / 'driver_override', '\n')
            if driver(bdf) != 'nvme':
                raise RuntimeError('nvme driver did not bind: ' + bdf)
            restored.append(bdf)
        data['released'] = True
        atomic_json(path, data)
    return sorted(set(restored))


def command(argv, **kwargs):
    return subprocess.check_output(argv, text=True, **kwargs)


def kubectl(*args):
    return json.loads(command(['kubectl', *args]))


def remote(ip, action, payload):
    args = ['python3', '-', action, json.dumps(payload)]
    return json.loads(command(['ssh', '-T', '-o', 'BatchMode=yes', '-o',
                              'ConnectTimeout=10', 'root@' + ip, shlex.join(args)],
                             input=Path(__file__).read_text(), timeout=120))


def snapshot(namespace, output):
    raw = command(['kubectl', 'get', 'namespace', namespace, '--ignore-not-found', '-o', 'json'])
    if not raw.strip():
        if Path(output).exists():
            plan = json.loads(Path(output).read_text())
            if plan['namespace'] != namespace:
                raise ValueError('saved stop plan belongs to another namespace')
        return
    ns = json.loads(raw)
    if ns['metadata'].get('labels', {}).get('mooncake.openai.com/managed-by') not in (
            'nof-vsegment-rank', 'nof-vsegment-recall'):
        raise ValueError('refusing to snapshot an unmanaged namespace')
    uid = ns['metadata']['uid']
    plan = dict(namespace=namespace, namespace_uid=uid, nodes=[])
    if ns['metadata'].get('labels', {}).get('mooncake.openai.com/bdev-mode') == 'nvme':
        roots = set()
        workload = kubectl('get', 'daemonsets', '-n', namespace, '-l', 'app=mooncake-store', '-o', 'json')['items']
        pods = kubectl('get', 'pods', '-n', namespace, '-l', 'app=mooncake-store', '-o', 'json')['items']
        for item in workload + pods:
            spec = item['spec']['template']['spec'] if 'template' in item['spec'] else item['spec']
            env = spec.get('containers', [{}])[0].get('env', [])
            if not any(e['name'] == 'NOF_NVME_OWNER_UID' and e.get('value') == uid for e in env):
                raise ValueError('legacy NVMe Store has no ownership ledger; restore its BDFs manually first')
            roots.update(v['hostPath']['path'] for v in spec.get('volumes', [])
                         if v['name'] in ('mooncake-logs', 'nof-nvme-claims') and 'hostPath' in v)
        if (workload or pods) and not roots:
            raise ValueError('missing Store host log paths')
        plan['roots'] = sorted(roots)
        if roots:
            for node in kubectl('get', 'nodes', '-o', 'json')['items']:
                if not (int(node.get('status', {}).get('capacity', {}).get('unifiedbus.com/ub_net_device', '0'))
                        or any(p['spec'].get('nodeName') == node['metadata']['name'] for p in pods)):
                    continue
                ip = next(a['address'] for a in node['status']['addresses'] if a['type'] == 'InternalIP')
                records = remote(ip, 'node-inspect', dict(roots=sorted(roots), uid=uid))
                plan['nodes'].append(dict(name=node['metadata']['name'], ip=ip, records=records))
    # Preserve an unfinished plan rather than overwrite it with another incarnation.
    if Path(output).exists():
        old = json.loads(Path(output).read_text())
        if old['namespace_uid'] != uid and not old.get('completed'):
            raise ValueError('unfinished SSD stop plan exists for an older namespace UID')
    atomic_json(output, plan)


def finish(namespace, path):
    if not Path(path).exists():
        print('没有 SSD 归还计划；未执行 PCI 操作')
        return
    plan = json.loads(Path(path).read_text())
    if plan['namespace'] != namespace:
        raise ValueError('stop plan namespace mismatch')
    raw = command(['kubectl', 'get', 'namespace', namespace, '--ignore-not-found', '-o', 'json'])
    if raw.strip():
        raise RuntimeError('namespace still exists; refusing SSD release')
    # A Pod may have recorded/bound another SSD while the pre-stop snapshot
    # was being collected. Re-read the persistent ledger AFTER all Pods stop,
    # then save the complete retry plan before the first PCI write.
    if plan.get('roots') and not plan.get('completed'):
        for node in plan['nodes']:
            fresh = remote(node['ip'], 'node-inspect', dict(roots=plan['roots'], uid=plan['namespace_uid']))
            records = {r['path']: r for r in node['records']}
            for entry in fresh:
                if entry['path'] in records and records[entry['path']] != entry:
                    raise ValueError('SSD record changed during stop: ' + entry['path'])
                records[entry['path']] = entry
            node['records'] = list(records.values())
        atomic_json(path, plan)
    for node in plan['nodes']:
        if not node['records']:
            continue
        restored = remote(node['ip'], 'node-restore', dict(records=node['records'], uid=plan['namespace_uid']))
        print('[nvme] ' + node['name'] + ': restored ' + ', '.join(restored), flush=True)
    plan['completed'] = True
    atomic_json(path, plan)


def purge_records(roots, live_uids):
    """Retire claims of namespaces that no longer exist and whose SSDs are back on nvme."""
    live = set(live_uids)
    purged, skipped = [], []
    for root in sorted(set(roots)):
        base = Path(root) / '.nof-nvme'
        if not base.is_dir():
            continue
        with open(Path(root) / 'allocation.lock', 'a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for folder in sorted(base.iterdir()):
                uid = folder.name
                if not UID.fullmatch(uid) or uid in live or not folder.is_dir():
                    continue
                for path in sorted(folder.glob('*.json')):
                    data = json.loads(path.read_text())
                    validate(data, uid)
                    if data['released']:
                        continue
                    if all(identity(d['bdf']) == {k: d[k] for k in IDENTITY}
                           and driver(d['bdf']) == 'nvme' for d in data['devices']):
                        data['released'] = True
                        atomic_json(path, data)
                        purged.append(str(path))
                    else:
                        # Never erase the ledger of an SSD still bound to vfio-pci;
                        # it stays recoverable via a manual node-restore.
                        skipped.append(str(path))
    return dict(purged=purged, skipped=skipped)


def purge(plan_path):
    live_uids = {ns['metadata']['uid'] for ns in kubectl('get', 'namespaces', '-o', 'json')['items']}
    roots = ['/var/lib/mooncake/nof-nvme-claims']
    if plan_path and Path(plan_path).exists():
        plan = json.loads(Path(plan_path).read_text())
        roots += plan.get('roots', [])
    for node in kubectl('get', 'nodes', '-o', 'json')['items']:
        if not int(node.get('status', {}).get('capacity', {}).get('unifiedbus.com/ub_net_device', '0')):
            continue
        ip = next(a['address'] for a in node['status']['addresses'] if a['type'] == 'InternalIP')
        result = remote(ip, 'node-purge', dict(roots=roots, live_uids=sorted(live_uids)))
        print('[nvme] ' + node['metadata']['name'] + ': purged ' +
              str(len(result['purged'])) + ' orphan claim(s)', flush=True)
        for path in result['skipped']:
            print('[nvme] WARN ' + node['metadata']['name'] +
                  ': orphan claim still holds a non-nvme SSD; left intact: ' + path,
                  file=sys.stderr, flush=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('node-inspect', 'node-restore', 'node-purge'):
        payload = json.loads(sys.argv[2])
        if sys.argv[1] == 'node-inspect':
            result = inspect_records(payload['roots'], payload['uid'])
        elif sys.argv[1] == 'node-restore':
            result = restore_records(payload['records'], payload['uid'])
        else:
            result = purge_records(payload['roots'], payload['live_uids'])
        print(json.dumps(result))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['record', 'snapshot', 'finish', 'purge'])
    parser.add_argument('--namespace')
    parser.add_argument('--plan')
    parser.add_argument('--disks')
    parser.add_argument('--shared-root')
    parser.add_argument('--slot', type=int, choices=(0, 1), default=0)
    args = parser.parse_args()
    if args.action == 'record':
        print(record(args.shared_root or '/var/log/mooncake/store',
                     os.environ['NOF_NVME_OWNER_UID'], os.environ['POD_UID'], args.disks,
                     slot=args.slot, shared=bool(args.shared_root)))
    elif args.action == 'snapshot':
        snapshot(args.namespace, args.plan)
    elif args.action == 'purge':
        purge(args.plan)
    else:
        finish(args.namespace, args.plan)


if __name__ == '__main__':
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError, StopIteration, subprocess.SubprocessError) as exc:
        print('[nvme] ' + str(exc), file=sys.stderr)
        sys.exit(1)
