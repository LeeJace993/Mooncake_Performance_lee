import re, glob, os
from collections import defaultdict
import datetime as dt

BASE = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official\target_logs"
CLIENT = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official"

row_re = re.compile(r'^\s+([\w >()-]+?):\s+(\d+) ticks, n=(\d+), avg=(\d+) ns(?:, total=(\d+) ms)?')
tot_re = re.compile(r'^\s+TOTAL \(parse->rsp\):\s+(\d+) ticks, n=(\d+), avg=(\d+) us')
KEYS = ['W4p peek->parse', 'W4a parse capsule', 'W4b iobuf alloc', 'W5 import_seg',
        'W6 register (miss)', 'W7 post WR', 'W8 JFC wait (pull)', 'W9 exec->cpl (SSD)',
        'push JFC wait (C2H)', 'W10 send rsp', 'release (unreg+unimport)']

def parse_log(path):
    blocks = []
    prev_ts = None
    cur = None
    for l in open(path, encoding='utf-8', errors='replace'):
        m = re.search(r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[.,]', l)
        if m:
            prev_ts = m.group(1)
            if cur is not None: cur = None
            continue
        if 'target timing breakdown' in l:
            cur = {'ts': prev_ts, 'rows': {}}
            blocks.append(cur)
            continue
        if cur is None: continue
        rm = row_re.match(l)
        if rm:
            cur['rows'][rm.group(1).strip()] = (int(rm.group(2)), int(rm.group(3)), int(rm.group(4)),
                                                int(rm.group(5)) if rm.group(5) else 0)
            continue
        tm = tot_re.match(l)
        if tm:
            cur['rows']['TOTAL'] = (int(tm.group(1)), int(tm.group(2)), int(tm.group(3)), 0)
    return blocks

fmt = '%Y-%m-%d %H:%M:%S'
stores = sorted(glob.glob(BASE + os.sep + 'mooncake-store-0-*'))
names = [os.path.basename(s)[-5:] for s in stores]

# client 侧逐秒慢读矩阵（对齐 0838 方法）
cfmt = '%Y%m%d %H:%M:%S'
pat = re.compile(r'^I(\d{8} \d{2}:\d{2}:\d{2})\.(\d+).*get_breakdown key\[mooncake_kvtest_(\d+)_(\d+)\].*?read_us\[(\d+)\].*?traddr:([\d.]+)')
cfiles = sorted(glob.glob(CLIENT + r'\kv*_p19201*.log.glog'))
samples = []
for f in cfiles:
    for l in open(f, encoding='utf-8', errors='replace'):
        if 'get_breakdown' not in l: continue
        m = pat.match(l)
        if not m: continue
        ts = dt.datetime.strptime(m.group(1), cfmt)
        samples.append((ts, int(m.group(5)), m.group(6)))
tmin = min(s[0] for s in samples)
slow = [s for s in samples if s[1] > 50000]
print('client reads:', len(samples), 'slow>50ms:', len(slow), '(%.2f%%)' % (100*len(slow)/len(samples)))
print('client tmin(时钟):', tmin)

# 30s 分箱慢计数时间线
by_bin = defaultdict(int)
for ts, ru, tr in samples:
    off = int((ts - tmin).total_seconds())//30*30
    by_bin[off] += 0
slow_bin = defaultdict(int)
for ts, ru, tr in slow:
    off = int((ts - tmin).total_seconds())//30*30
    slow_bin[off] += 1
print('client slow per 30s bin:')
for off in sorted(slow_bin):
    print('  t+%3ds n=%d' % (off, slow_bin[off]))
print()

# target 侧: 每 store 每 5s 块, W9 avg_us 与主导段
print('=== target W9 SSD avg 时间线 (us; 每 30s 汇总: max over stores) ===')
tl = defaultdict(dict)  # ts -> store -> rows
for s, nm in zip(stores, names):
    for b in parse_log(s + os.sep + 'nvmf_tgt.log'):
        if b['ts'] is None: continue
        tl[b['ts']][nm] = b['rows']

for ts in sorted(tl):
    t = dt.datetime.strptime(ts, fmt)
    line = '%s ' % ts
    worst = []
    for nm in names:
        rows = tl[ts].get(nm, {})
        w9 = rows.get('W9 exec->cpl (SSD)', (0,0,0,0))
        if w9[1] > 0 and w9[2]/1000.0 > 1000:  # >1ms
            worst.append('%s:%.0fus(n=%d)' % (nm, w9[2]/1000.0, w9[1]))
    if worst:
        print(line, ' '.join(worst[:5]))
print()
print('=== 全时段各段 avg 贡献汇总 (跨 store, 按 avg_us 降序 Top 块) ===')
seg_stats = defaultdict(list)
for ts in tl:
    for nm in names:
        rows = tl[ts].get(nm, {})
        for k in KEYS + ['TOTAL']:
            v = rows.get(k)
            if v and v[1] > 0:
                seg_stats[k].append(v[2]/1000.0)
for k in KEYS + ['TOTAL']:
    vals = seg_stats[k]
    if not vals: continue
    vals.sort()
    print('%-24s n_blocks=%4d  avg=%7.1fus  p50=%7.1f  p90=%7.1f  max=%9.1f' % (
        k, len(vals), sum(vals)/len(vals), vals[len(vals)//2], vals[int(len(vals)*0.9)], vals[-1]))
