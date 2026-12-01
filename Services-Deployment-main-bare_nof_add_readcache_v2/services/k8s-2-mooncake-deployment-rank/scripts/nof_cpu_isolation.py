#!/usr/bin/env python3
"""Deterministic node-wide CPU lanes for ReadCache v2; no network/host writes.

Store/client lanes preserve the existing 8/16 logical-CPU budgets. A split
writer+reader pair shares its one client Pod lane. SMT siblings never cross lanes.
The online/topology view must be common to Pods; restricted cgroups fail closed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

SCHEMA = 2
STORE_COUNTS = {'rank': 1, 'recall': 2}
CLIENT_COUNTS = {'rank': 2, 'recall': 6}
STATE = '/tmp/nof_cpu_affinity.json'


def parse_cpus(text):
    result = set()
    for part in text.strip().split(','):
        fields = part.split('-')
        if not part or len(fields) > 2 or any(not x.isascii() or not x.isdigit() for x in fields):
            raise ValueError('invalid CPU list: ' + text)
        lo, hi = int(fields[0]), int(fields[-1])
        if hi < lo or hi > 1048575:
            raise ValueError('invalid CPU range: ' + part)
        result.update(range(lo, hi + 1))
    if not result:
        raise ValueError('CPU list is empty')
    return result


def cpu_text(cpus):
    return ','.join(str(c) for c in sorted(cpus))


def layout(online, siblings=None):
    online = set(online)
    if not online:
        raise ValueError('no online CPUs')
    siblings = siblings or {c: {c} for c in online}
    cores = {}
    for c in sorted(online):
        group = frozenset(siblings[c]) & online
        if c not in group:
            raise ValueError('invalid SMT topology')
        for member in group:
            if (frozenset(siblings[member]) & online) != group:
                raise ValueError('inconsistent SMT topology')
        cores[tuple(sorted(group))] = group
    reserved = set().union(*(g for g in cores.values() if g & {0, 1}))
    available = [set(g) for _, g in sorted(cores.items()) if not g & reserved]
    groups = {}
    for kind, counts, width in [('store', STORE_COUNTS, 8), ('client', CLIENT_COUNTS, 16)]:
        for role, count in counts.items():
            for slot in range(count):
                name = '{}-{}-{}'.format(kind, role, slot)
                selected = set()
                for core in list(available):
                    if len(selected) + len(core) <= width:
                        selected.update(core)
                        available.remove(core)
                    if len(selected) == width:
                        break
                if len(selected) != width:
                    raise ValueError('v2 requires 152 disjoint Store/client logical CPUs plus '
                        'reserved CPU 0/1 and their SMT siblings; insufficient online CPUs '
                        'or incompatible SMT groups while assigning ' + name)
                groups[name] = sorted(selected)
    result = {'schema': SCHEMA, 'groups': groups, 'reserved_cpus': sorted(reserved),
              'online_cpus': sorted(online)}
    result['layout_id'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def node_layout():
    root = Path('/sys/devices/system/cpu')
    online = parse_cpus((root / 'online').read_text())
    siblings = {c: parse_cpus((root / ('cpu' + str(c)) / 'topology/thread_siblings_list').read_text())
                for c in online}
    return layout(online, siblings)


def select(plan, group, allowed):
    if group not in plan['groups']:
        raise ValueError('unknown CPU lane: ' + group)
    cpus = set(plan['groups'][group])
    if not cpus <= set(allowed):
        raise ValueError('{} needs CPUs {}, outside Pod allowed CPUs {}; '
                         'v2 never falls back to overlapping affinity'.format(
                             group, cpu_text(cpus), cpu_text(allowed)))
    return cpus


def reactors(plan, group, allowed, requested='auto'):
    cpus = select(plan, group, allowed)
    if not group.startswith('store-'):
        raise ValueError('reactors require a Store lane')
    chosen = set(sorted(cpus)[:6]) if requested == 'auto' else {
        c for c in range(int(requested, 16).bit_length()) if int(requested, 16) & (1 << c)}
    if len(chosen) != 6 or not chosen <= cpus:
        raise ValueError('TARGET_CPU_MASK must select exactly six reactors within ' + group)
    return hex(sum(1 << c for c in chosen))


def start_time(pid):
    # comm can contain spaces/parentheses; field 22 follows its last ')'.
    return Path('/proc/{}/stat'.format(pid)).read_text().rsplit(')', 1)[1].split()[19]


def write_state(path, plan, group, cpus, pid=None):
    import fcntl
    path = Path(path)
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(path.read_text()) if path.exists() else {}
        roots = []
        for item in old.get('roots', []):
            try:
                if start_time(item['pid']) == item['start_time']:
                    roots.append(item)
            except FileNotFoundError:
                pass
        if roots and (old.get('layout_id') != plan['layout_id'] or old.get('group') != group):
            raise ValueError('Pod already has a different live v2 CPU lane')
        pid = os.getpid() if pid is None else pid
        root = {'pid': pid, 'start_time': start_time(pid)}
        roots = [x for x in roots if x['pid'] != root['pid']] + [root]
        result = {'schema': SCHEMA, 'layout_id': plan['layout_id'], 'group': group,
                  'cpus': sorted(cpus), 'roots': roots, 'groups': plan['groups'],
                  'reserved_cpus': plan['reserved_cpus']}
        temp = path.with_name(path.name + '.{}.tmp'.format(os.getpid()))
        temp.write_text(json.dumps(result, indent=2) + '\n')
        temp.replace(path)


def audit(state, proc=Path('/proc'), affinity=None):
    affinity = affinity or os.sched_getaffinity
    cpus = set(state['cpus'])
    parents, starts = {}, {}
    for p in proc.glob('[0-9]*'):
        try:
            values = (p / 'stat').read_text().rsplit(')', 1)[1].split()
            parents[int(p.name)] = int(values[1])
            starts[int(p.name)] = values[19]
        except (FileNotFoundError, ProcessLookupError):
            continue
    roots = {v['pid'] for v in state['roots'] if starts.get(v['pid']) == v['start_time']}
    members = set(roots)
    while True:
        more = {p for p, parent in parents.items() if parent in members} - members
        if not more:
            break
        members.update(more)
    violations, tids = [], 0
    for pid in sorted(members):
        for task in (proc / str(pid) / 'task').glob('[0-9]*'):
            try:
                actual = set(affinity(int(task.name)))
            except ProcessLookupError:
                continue
            tids += 1
            if not actual <= cpus:
                violations.append({'pid': pid, 'tid': int(task.name), 'cpus': sorted(actual)})
    return {'schema': SCHEMA, 'layout_id': state['layout_id'], 'group': state['group'],
            'cpus': sorted(cpus), 'live_roots': len(roots), 'threads': tids,
            'valid': not violations, 'violations': violations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'exec', 'reactors', 'audit', 'track'])
    parser.add_argument('--group')
    parser.add_argument('--pid', type=int)
    parser.add_argument('--state', default=STATE)
    parser.add_argument('--config')
    parser.add_argument('--requested', default='auto')
    argv = sys.argv[1:]
    sep = argv.index('--') if '--' in argv else len(argv)
    command = argv[sep + 1:]
    args = parser.parse_args(argv[:sep])
    if args.action == 'audit':
        result = audit(json.loads(Path(args.state).read_text()))
        print(json.dumps(result))
        return 0 if result['valid'] else 1
    plan = node_layout()
    if args.action == 'plan':
        print(json.dumps(plan, indent=2))
        return 0
    cpus = select(plan, args.group, os.sched_getaffinity(0))
    if args.action == 'reactors':
        print(reactors(plan, args.group, cpus, args.requested))
        return 0
    if args.action == 'track':
        if args.pid is None or args.pid <= 0:
            raise ValueError('track requires a positive --pid')
        # SPDK is daemonized by takeover and may be reparented to PID 1.
        # Record it explicitly so audits include every reactor and helper.
        if not set(os.sched_getaffinity(args.pid)) <= cpus:
            raise ValueError('tracked workload escaped its assigned CPU lane')
        write_state(args.state, plan, args.group, cpus, args.pid)
        result = audit(json.loads(Path(args.state).read_text()))
        if not result['valid']:
            raise ValueError('tracked workload thread affinity audit failed')
        return 0
    if not command:
        raise ValueError('exec requires a command after --')
    # Apply before exec/library constructors and before any SDK worker starts.
    os.sched_setaffinity(0, cpus)
    if set(os.sched_getaffinity(0)) != cpus:
        raise ValueError('kernel did not apply the complete CPU lane')
    write_state(args.state, plan, args.group, cpus)
    if args.config:
        p = Path(args.config)
        cfg = json.loads(p.read_text())
        cfg['cpu_affinity'] = cpu_text(cpus)
        p.write_text(json.dumps(cfg, indent=2) + '\n')
    os.environ['NOF_CPU_BOUND_GROUP'] = args.group
    print('[cpu-v2] group={} cpus={} layout={}'.format(
        args.group, cpu_text(cpus), plan['layout_id']), file=sys.stderr, flush=True)
    os.execvp(command[0], command)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as exc:
        print('[cpu-v2] FATAL: ' + str(exc), file=sys.stderr)
        raise SystemExit(1)
