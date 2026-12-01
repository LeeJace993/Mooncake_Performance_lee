#!/usr/bin/env python3
"""Read-only Kubernetes cache snapshots and guarded before/after comparison."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess


COUNTERS = ('read_requests', 'hits', 'coalesced', 'miss_leaders', 'bypasses',
            'read_bytes', 'hit_bytes', 'coalesced_bytes', 'miss_bytes', 'bypass_bytes',
            'fill_errors', 'io_errors', 'evictions', 'invalidations', 'write_fills',
            'bypass_disabled', 'bypass_oversize', 'bypass_mutation', 'bypass_budget',
            'bypass_alloc', 'bypass_invalid', 'bypass_external')


def command_json(argv):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f'command failed rc={result.returncode}: {result.stderr[-600:]}')
    return json.loads(result.stdout)


def snapshot(namespaces, context=None, rpc_path='/home/mooncake/spdk/scripts/rpc.py',
             rpc_socket='/var/tmp/spdk.sock', require_cache=False, run=command_json):
    kubectl = ['kubectl'] + (['--context', context] if context else [])
    result = {'schema': 1, 'created_utc': datetime.now(timezone.utc).isoformat(),
              'targets': {}, 'errors': []}
    for namespace in namespaces:
        try:
            pods = run(kubectl + ['-n', namespace, 'get', 'pods', '-l',
                                  'app=mooncake-store', '-o', 'json'])['items']
            if not pods:
                raise ValueError('no target Pods found')
        except (RuntimeError, ValueError, KeyError) as exc:
            result['errors'].append(f'{namespace}: {exc}')
            continue
        for pod in pods:
            name = pod['metadata']['name']
            key = f'{namespace}/{name}'
            try:
                if pod.get('status', {}).get('phase') != 'Running':
                    raise ValueError('target Pod is not Running')
                prefix = kubectl + ['-n', namespace, 'exec', name, '--', rpc_path, '-s', rpc_socket]
                bdevs = run(prefix + ['bdev_get_bdevs'])
                io = run(prefix + ['bdev_get_iostat'])
                wrappers = {}
                for bdev in bdevs:
                    driver = bdev.get('driver_specific', {}).get('readcache')
                    if driver is None:
                        continue
                    wrappers[bdev['name']] = {
                        'uuid': bdev['uuid'], 'base_bdev': driver['base_bdev_name'],
                        'stats': run(prefix + ['bdev_readcache_get_stats', bdev['name']])}
                if require_cache and not wrappers:
                    raise ValueError('no readcache bdev exported by this target')
                containers = pod.get('status', {}).get('containerStatuses', [])
                identity = sorted((c['name'], c.get('imageID'), c.get('restartCount'),
                                   c.get('state', {}).get('running', {}).get('startedAt'))
                                  for c in containers)
                result['targets'][key] = {'uid': pod['metadata']['uid'],
                    'containers': identity, 'caches': wrappers, 'iostat': io}
            except (RuntimeError, ValueError, KeyError, TypeError) as exc:
                result['errors'].append(f'{key}: {exc}')
    return result


def nonnegative_int(value, key):
    if type(value) is not int or value < 0:
        raise ValueError(f'invalid nonnegative counter {key}')
    return value


def compare(before, after, minimum_avoidance=0.0):
    report = {'valid': True, 'errors': [], 'caches': {}}
    report['errors'].extend(before.get('errors', []) + after.get('errors', []))
    if before.get('schema') != 1 or after.get('schema') != 1:
        report['errors'].append('unsupported snapshot schema')
    old_targets, new_targets = before.get('targets', {}), after.get('targets', {})
    if set(old_targets) != set(new_targets):
        report['errors'].append('target set changed between snapshots')
    for key in sorted(set(old_targets) & set(new_targets)):
        old, new = old_targets[key], new_targets[key]
        if old['uid'] != new['uid'] or old['containers'] != new['containers']:
            report['errors'].append(f'{key}: Pod/container restarted or image changed')
            continue
        if set(old['caches']) != set(new['caches']):
            report['errors'].append(f'{key}: cache bdev set changed')
            continue
        for name in old['caches']:
            label = key + '/' + name
            a, b = old['caches'][name], new['caches'][name]
            try:
                if a['uuid'] != b['uuid'] or a['base_bdev'] != b['base_bdev']:
                    raise ValueError('bdev identity changed')
                s0, s1 = a['stats'], b['stats']
                for field in ('stats_epoch', 'generation', 'enabled', 'populate_on_write',
                              'capacity_bytes', 'max_io_bytes'):
                    if s0[field] != s1[field]:
                        raise ValueError(f'{field} changed; start a new measurement window')
                for field in ('write_ack_policy', 'read_commit_level'):
                    if s0.get(field, 'backend_complete') != s1.get(field, 'backend_complete'):
                        raise ValueError(f'{field} changed; start a new measurement window')
                delta = {}
                for field in COUNTERS:
                    delta[field] = nonnegative_int(s1[field], field) - nonnegative_int(s0[field], field)
                    if delta[field] < 0:
                        raise ValueError(f'counter {field} decreased')
                for suffix, fields in [('requests', ('hits', 'coalesced', 'miss_leaders', 'bypasses')),
                                       ('bytes', ('hit_bytes', 'coalesced_bytes', 'miss_bytes', 'bypass_bytes'))]:
                    if delta['read_' + suffix] != sum(delta[f] for f in fields):
                        raise ValueError(f'read {suffix} accounting mismatch')
                if delta['fill_errors'] or delta['io_errors']:
                    raise ValueError('cache/backend read failures occurred')
                if nonnegative_int(s1['allocated_bytes'], 'allocated_bytes') > s1['capacity_bytes']:
                    raise ValueError('live allocation exceeds cache budget')
                if nonnegative_int(s1['pinned_bytes'], 'pinned_bytes') > s1['allocated_bytes']:
                    raise ValueError('pinned bytes exceed live allocation')
                if not delta['read_bytes']:
                    raise ValueError('no read bytes observed; cannot assess cache')
                avoided = (delta['hit_bytes'] + delta['coalesced_bytes']) / delta['read_bytes']
                if avoided < minimum_avoidance:
                    raise ValueError(f'accounted read avoidance {avoided:.3f} below {minimum_avoidance:.3f}')
                entry = {'delta': delta, 'accounted_read_avoidance': avoided,
                         'allocated_bytes': s1['allocated_bytes'], 'pinned_bytes': s1['pinned_bytes']}
                # RAID-level bytes and member-SSD bytes must not be added together.
                # Report only this wrapper's immediate base for each window.
                base = a['base_bdev']
                i0 = {d['name']: d for d in old['iostat']['bdevs']}[base]
                i1 = {d['name']: d for d in new['iostat']['bdevs']}[base]
                entry['base_iostat_delta'] = {}
                for field in ('bytes_read', 'bytes_written', 'num_read_ops'):
                    value = nonnegative_int(i1[field], field) - nonnegative_int(i0[field], field)
                    if value < 0:
                        raise ValueError(f'base {field} decreased')
                    entry['base_iostat_delta'][field] = value
                report['caches'][label] = entry
            except (ValueError, KeyError, TypeError) as exc:
                report['errors'].append(f'{label}: {exc}')
    if not report['caches']:
        report['errors'].append('no comparable cache read activity')
    report['valid'] = not report['errors']
    return report



def profiling_delta(old, new):
    """Sampled wall-time counters; nested stage totals must not be added."""
    for field in ("schema", "sample_interval", "clock", "counter_scope"):
        if old[field] != new[field]:
            raise ValueError("profiling {} changed".format(field))
    if old["schema"] != 1 or old["sample_interval"] <= 0:
        raise ValueError("unsupported profiling schema/sample interval")
    if set(old["stages"]) != set(new["stages"]):
        raise ValueError("profiling stage set changed")
    def delta(a, b, key):
        value = nonnegative_int(b[key], key) - nonnegative_int(a[key], key)
        if value < 0:
            raise ValueError("profiling {} decreased".format(key))
        return value
    stages = {}
    for name, b in new["stages"].items():
        a = old["stages"][name]
        d = {key: delta(a, b, key) for key in ("samples", "total_ns", "units")}
        if len(a["histogram"]) != 16 or len(b["histogram"]) != 16:
            raise ValueError("invalid profiling histogram")
        d["histogram"] = [delta({"bin": x}, {"bin": y}, "bin")
                          for x, y in zip(a["histogram"], b["histogram"])]
        d["average_ns"] = d["total_ns"] / d["samples"] if d["samples"] else None
        d["lifetime_max_ns_after"] = nonnegative_int(b["max_ns"], "max_ns")
        stages[name] = d
    return {"sample_interval": new["sample_interval"],
            "sampled_calls": delta(old, new, "sampled_calls"), "stages": stages}


def compare_target_windows(before, after):
    """Compare automatic quiesced kvtest endpoints, including plain targets.

    CPU/reactor numbers are deltas, unlike the legacy end-only target logs.
    Endpoint capture is sequential; timestamps identify its collection bounds.
    """
    have_cache = any(t.get("caches") for t in before.get("targets", {}).values())
    report = compare(before, after) if have_cache else {
        "valid": True, "errors": list(before.get("errors", [])) + list(after.get("errors", [])),
        "caches": {}}
    report["targets"] = {}
    if before.get("schema") != 1 or after.get("schema") != 1:
        report["errors"].append("unsupported snapshot schema")
    if before.get("phase") != "before" or after.get("phase") != "after":
        report["errors"].append("expected before/after measurement endpoints")
    if before.get("quiesced") is not True or after.get("quiesced") is not True:
        report["errors"].append("measurement endpoint is not quiesced")
    olds, news = before.get("targets", {}), after.get("targets", {})
    if not olds or set(olds) != set(news):
        report["errors"].append("empty or changed target set")
    for label in sorted(set(olds) & set(news)):
        a, b = olds[label], news[label]
        try:
            for field in ("uid", "containers", "bdev_identity"):
                if not a[field] or a[field] != b[field]:
                    raise ValueError("target {} missing or changed".format(field))
            if set(a["caches"]) != set(b["caches"]):
                raise ValueError("cache bdev set changed")
            def deltas(x, y):
                if set(x) != set(y):
                    raise ValueError("counter field/identity set changed")
                d = {k: nonnegative_int(y[k], k) - nonnegative_int(x[k], k) for k in x}
                if any(v < 0 for v in d.values()):
                    raise ValueError("window counter decreased")
                return d
            cpu = deltas(a["cpu"], b["cpu"])
            cores = []
            for source, key, identity in (("reactors", "reactors", "lcore"),
                                          ("threads", "threads", "id")):
                x, y = a[source], b[source]
                hz = nonnegative_int(x["tick_rate"], "tick_rate")
                if not hz or hz != y["tick_rate"]:
                    raise ValueError("{} tick rate changed".format(source))
                old_map = {v[identity]: v for v in x[key]}
                new_map = {v[identity]: v for v in y[key]}
                if set(old_map) != set(new_map):
                    raise ValueError("{} identity set changed".format(source))
                values = []
                for ident, v in old_map.items():
                    w = new_map[ident]
                    d = deltas({k: v[k] for k in ("busy", "idle")},
                               {k: w[k] for k in ("busy", "idle")})
                    total = d["busy"] + d["idle"]
                    values.append({identity: ident, "name": w.get("name"),
                        "busy_ticks": d["busy"], "idle_ticks": d["idle"],
                        "observed_seconds": total / hz,
                        "busy_fraction": d["busy"] / total if total else None})
                cores.append((source, values))
            profile = {}
            for name, old_cache in a["caches"].items():
                x = old_cache["stats"].get("profiling")
                y = b["caches"][name]["stats"].get("profiling")
                if x is None and y is None:
                    profile[name] = {"available": False}
                elif x is None or y is None:
                    raise ValueError("profiling support changed")
                else:
                    profile[name] = profiling_delta(x, y)
            io0, io1 = a["iostat"], b["iostat"]
            disks0 = {d["name"]: d for d in io0["bdevs"]}
            disks1 = {d["name"]: d for d in io1["bdevs"]}
            if set(disks0) != set(disks1):
                raise ValueError("iostat bdev set changed")
            io_delta = {}
            for name, old_disk in disks0.items():
                new_disk = disks1[name]
                fields = [k for k in ("bytes_read", "bytes_written", "num_read_ops",
                    "num_write_ops", "read_latency_ticks", "write_latency_ticks")
                    if k in old_disk and k in new_disk]
                io_delta[name] = deltas({k: old_disk[k] for k in fields},
                                        {k: new_disk[k] for k in fields})
            report["targets"][label] = dict(cores, cpu_delta=cpu, profiling=profile,
                                             bdev_iostat_delta=io_delta)
        except (KeyError, TypeError, ValueError) as exc:
            report["errors"].append("{}: {}".format(label, exc))
    report["valid"] = bool(report["targets"]) and not report["errors"]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    capture = commands.add_parser('snapshot')
    capture.add_argument('--namespace', action='append', required=True)
    capture.add_argument('--context')
    capture.add_argument('--rpc-path', default='/home/mooncake/spdk/scripts/rpc.py')
    capture.add_argument('--rpc-socket', default='/var/tmp/spdk.sock')
    capture.add_argument('--require-cache', action='store_true')
    capture.add_argument('--output', type=Path, required=True)
    diff = commands.add_parser('compare')
    diff.add_argument('before', type=Path)
    diff.add_argument('after', type=Path)
    diff.add_argument('--minimum-avoidance', type=float, default=0.0)
    diff.add_argument('--output', type=Path)
    diff.add_argument('--writeback', action='store_true',
                      help='Also require W2 activity, drain, accounting and error checks')
    args = parser.parse_args()
    if args.action == 'snapshot':
        data = snapshot(args.namespace, args.context, args.rpc_path, args.rpc_socket, args.require_cache)
        valid = not data['errors']
    else:
        if not 0 <= args.minimum_avoidance <= 1:
            parser.error('--minimum-avoidance must be between 0 and 1')
        before, after = json.loads(args.before.read_text()), json.loads(args.after.read_text())
        data = (compare_target_windows(before, after) if "phase" in before or "phase" in after
                else compare(before, after, args.minimum_avoidance))
        if "phase" in before or "phase" in after:
            for label, cache in data["caches"].items():
                if cache["accounted_read_avoidance"] < args.minimum_avoidance:
                    data["errors"].append(label + ": read avoidance below minimum")
                    data["valid"] = False
        if args.writeback:
            from readcache_writeback_check import check
            data['writeback'] = check(before, after)
            data['errors'].extend(data['writeback']['errors'])
            data['valid'] = data['valid'] and data['writeback']['valid']
        valid = data['valid']
    text = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text)
    print(text, end='')
    raise SystemExit(0 if valid else 1)


if __name__ == '__main__':
    main()
