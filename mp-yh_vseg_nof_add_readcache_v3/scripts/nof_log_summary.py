#!/usr/bin/env python3
"""Stream a client/target log on its source host. Stdout is one compact JSON object."""
import argparse
from collections import Counter
import gzip
import json
import math
import os
from pathlib import Path
import re

EVENT = re.compile(r'\b(get_breakdown|batch_get_breakdown|get_into_breakdown|batch_get_into_breakdown|'
                   r'upsert_from_breakdown|transfer_data_breakdown|batch_get_data_breakdown|'
                   r'batch_get_nof_(?:wait|task)_breakdown|batch_get_slow_task_observed|nof_vsegment_operation|nof_slow_task|vsegment_start_retry|nof_qos_state|'
                   r'URMA_SLOW_IO|URMA_BDEV_DETAIL|URMA_DIAG|URMA_STAGE_BUFFER_V3|'
                   r'readcache_timing|nvme_flush_timing)\b')
VALUE = re.compile(r'\b([a-z][a-z_0-9]*)[=\[](-?\d+(?:\.\d+)?)(?=[\s\],]|$)')
ALLOC = re.compile(r'allocat(?:e|ion) failed|failed to allocat|allocation failure|cannot allocate', re.I)
ERROR = re.compile(r'(?:\*(?:ERROR|WARNING)\*|\b(?:ERROR|FATAL)\b|^[EF]\d{4})')
END_TO_END = {"total_us", "observed_total_us", "roundtrip_us", "max_subio_us"}
HEADER = re.compile(r'URMA target timing breakdown \(hz=(\d+)')
STAGE = re.compile(r'^\s*(W\d+[^:]*|push JFC[^:]*|TOTAL [^:]*|release [^:]*):\s*(\d+) ticks, n=(\d+)')
DIAG = re.compile(r'\b(role|stage|status|opcode)=([\w-]+)')
QOS_FIELDS = {'poll_call_window_max_us', 'poll_between_calls_window_max_us'}
TARGET_FIELDS = {'target_us', 'rx_buffer_us', 'buffer_exec_us', 'bdev_us',
                 'bdev_post_us', 'data_us', 'outside_us', 'residual_us'}


def mark(root, pod):
    files = (Path(root) / pod).glob('run.*/nvmf_tgt.log')
    path = max(files, key=lambda p: p.stat().st_mtime_ns)
    stat = path.stat()
    return dict(path=str(path), dev=stat.st_dev, ino=stat.st_ino, size=stat.st_size)


def scan(path, cursor=None):
    path = Path(path)
    result = dict(source=str(path), bytes=0, lines=0, events=Counter(), metrics={},
                  diagnostics=Counter(), errors=[], error_lines=0, allocation_failures=0,
                  examples={}, target_stages={}, snapshots={}, histograms={}, qos_delta=Counter(), warnings=[])
    previous = {}
    qos_previous = {}
    hz = 0
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rb') as stream:
        stat = os.fstat(stream.fileno())
        if cursor:
            if (str(path), stat.st_dev, stat.st_ino) != (cursor['path'], cursor['dev'], cursor['ino']) or stat.st_size < cursor['size']:
                result['warnings'].append('日志已轮转或截断，显示当前文件，起点未验证')
            else:
                stream.seek(cursor['size'])
        # An active target may keep appending. Fix the end before scanning.
        left = None if path.suffix == '.gz' else stat.st_size - stream.tell()
        for raw in iter(lambda: stream.readline(-1 if left is None else left), b''):
            if left is not None:
                left -= len(raw)
            result['lines'] += 1
            result['bytes'] += len(raw)
            line = raw.decode('utf-8', 'replace').rstrip()
            if ALLOC.search(line):
                result['allocation_failures'] += 1
            if ERROR.search(line):
                result['error_lines'] += 1
                if len(result['errors']) < 5:
                    result['errors'].append(line[:480])
            m = EVENT.search(line)
            if not m:
                if 'timing breakdown (hz=' in line:
                    header = HEADER.search(line)
                    hz = int(header[1]) if header else 0
                elif hz and ' ticks, n=' in line:
                    stage = STAGE.match(line)
                    if stage:
                        name, ticks, n = stage[1], int(stage[2]), int(stage[3])
                        name = name.replace("W9 exec->cpl (SSD)", "W9 exec->cpl (target)")
                        prev = previous.get(name)
                        summary = result['target_stages'].setdefault(name, dict(count=0, total_us=0, intervals=0))
                        if prev and prev[2] == hz and ticks >= prev[0] and n >= prev[1]:
                            summary['count'] += n - prev[1]
                            summary['total_us'] += (ticks - prev[0]) * 1e6 / hz
                            summary['intervals'] += 1
                        previous[name] = ticks, n, hz
                continue
            event = m[1]
            result['events'][event] += 1
            payload = line[m.end():]
            if event == 'URMA_DIAG':
                fields = dict(DIAG.findall(payload))
                group = '/'.join(fields.get(k, '?')[:40] for k in ('role', 'stage', 'status'))
                result['diagnostics'][group] += 1
                continue
            if event in ('readcache_timing', 'nvme_flush_timing', 'URMA_STAGE_BUFFER_V3'):
                # These are lifetime snapshots or buffer footers, not per-I/O observations.
                key = ' '.join(re.findall(r'\b(?:side|bdev|stage)=[^\s]+', payload))
                result['snapshots'][event+' '+key] = line[m.start():][:400]
                continue
            fields = dict(VALUE.findall(payload))
            if event == 'nof_qos_state':
                # QoS totals are lifetime counters of each worker/lane.
                lane = re.search(r'\bio_lane=([^\s]+)', payload)
                lane_id = (fields.get('worker_idx'), lane[1] if lane else fields.get('lane'))
                keys = ('first_submit_count', 'first_submit_wait_us', 'completion_latency_samples',
                        'completion_latency_us', 'submit_eagain', 'submit_enomem')
                now = {k: int(fields[k]) for k in keys if k in fields}
                prev = qos_previous.get(lane_id)
                if prev and prev.keys() == now.keys() and all(now[k] >= prev[k] for k in now):
                    result['qos_delta'].update({k: now[k] - prev[k] for k in now})
                    result['qos_delta']['intervals'] += 1
                qos_previous[lane_id] = now
            group = event
            if event == 'vsegment_start_retry':
                group += ' / ' + ('timeout' if fields.get('pending') == '1' else 'completed')
            if event == 'URMA_SLOW_IO':
                group += ' / ' + {'1':'write', '2':'read'}.get(fields.get('opcode'), 'other')
                if fields.get('target_valid') != '1':
                    group += ' / target unavailable'
                    for key in TARGET_FIELDS:
                        fields.pop(key, None)
            for key, value in fields.items():
                if not key.endswith('_us') or (event == 'nof_qos_state' and key not in QOS_FIELDS):
                    continue
                number = float(value)
                if not math.isfinite(number) or (number < 0 and '_minus_' not in key):
                    continue
                metric = result['metrics'].setdefault(group, {}).setdefault(key, [0, 0, number])
                metric[0] += 1
                metric[1] += number
                metric[2] = max(metric[2], number)
                if key in END_TO_END:
                    us = math.ceil(number)
                    upper = 1 << (us - 1).bit_length() if us else 0
                    bins = result['histograms'].setdefault(group, {}).setdefault(key, Counter())
                    bins[upper] += 1
            score = float(fields.get('total_us', fields.get('roundtrip_us', fields.get('observed_total_us', fields.get('bdev_us', 0)))))
            if group not in result['examples'] or score > result['examples'][group][0]:
                result['examples'][group] = [score, line[:3000]]
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest='command', required=True)
    cmds.add_parser('scan').add_argument('path')
    for name in ('mark', 'target'):
        sub = cmds.add_parser(name)
        sub.add_argument('root')
        sub.add_argument('pod')
        if name == 'target':
            sub.add_argument('--cursor', type=json.loads)
    args = parser.parse_args()
    if args.command == 'scan':
        out = scan(args.path)
    else:
        try:
            current = mark(args.root, args.pod)
        except ValueError:
            parser.exit(1, 'nvmf_tgt.log not found\n')
        out = current if args.command == 'mark' else scan(current['path'], args.cursor)
        if args.command == 'target' and not args.cursor:
            out['warnings'].append('当前 target 启动以来的日志，未记录实验起点')
    print(json.dumps(out, ensure_ascii=False, allow_nan=False))
