import re, glob, os
from collections import defaultdict
import datetime as dt

BASE = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official\target_logs"

row_re = re.compile(r'^\s+([\w >()-]+?):\s+(\d+) ticks, n=(\d+), avg=(\d+) ns(?:, total=(\d+) ms)?')
tot_re = re.compile(r'^\s+TOTAL \(parse->rsp\):\s+(\d+) ticks, n=(\d+), avg=(\d+) us')
KEYS = ['W4b iobuf alloc', 'W8 JFC wait (pull)', 'W9 exec->cpl (SSD)', 'push JFC wait (C2H)']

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
            cur['rows'][rm.group(1).strip()] = [int(rm.group(2)), int(rm.group(3)), int(rm.group(4)),
                                                int(rm.group(5)) if rm.group(5) else 0]
            continue
        tm = tot_re.match(l)
        if tm:
            cur['rows']['TOTAL'] = [int(tm.group(1)), int(tm.group(2)), int(tm.group(3)), 0]
    return blocks

fmt = '%Y-%m-%d %H:%M:%S'
stores = sorted(glob.glob(BASE + os.sep + 'mooncake-store-0-*'))
names = [os.path.basename(s)[-5:] for s in stores]

# 每相邻块差分 -> 每5s窗口增量 (ticks增量 / n增量 = 窗口内平均)
# 语义统一: 差分 n<0 视为发生了清零/重置, 该窗口跳过
print('%-19s %-6s %9s %9s %9s %9s   (每5s窗口平均延迟 us)' % ('ts', 'store', 'iobuf', 'W8pull', 'W9ssd', 'pushC2H'))
sus = []
for s, nm in zip(stores, names):
    blocks = [b for b in parse_log(s + os.sep + 'nvmf_tgt.log') if b['ts'] and b['rows']]
    blocks.sort(key=lambda b: b['ts'])
    for a, b in zip(blocks, blocks[1:]):
        ta, tb = dt.datetime.strptime(a['ts'], fmt), dt.datetime.strptime(b['ts'], fmt)
        gap = (tb - ta).total_seconds()
        if not (3 <= gap <= 8):   # 只看连续5s窗口
            continue
        win = [tb.strftime('%H:%M:%S'), nm]
        bad = False
        rowv = []
        for k in KEYS:
            ra, rb = a['rows'].get(k), b['rows'].get(k)
            if not ra or not rb: rowv.append(None); continue
            dn = rb[1] - ra[1]
            dtk = rb[0] - ra[0]
            if dn > 0:
                rowv.append(dtk / dn / 1000.0)  # us
            else:
                rowv.append(None)
        vals = [v for v in rowv if v is not None]
        if not vals: continue
        # 慢窗口: 任一段 >5ms
        if any(v and v > 5000 for v in rowv):
            sus.append((tb, nm, rowv))

for tb, nm, rowv in sus:
    print('%s  %-6s %9s %9s %9s %9s' % (tb.strftime('%H:%M:%S'), nm,
        '%.0f' % rowv[0] if rowv[0] is not None else '-',
        '%.0f' % rowv[1] if rowv[1] is not None else '-',
        '%.0f' % rowv[2] if rowv[2] is not None else '-',
        '%.0f' % rowv[3] if rowv[3] is not None else '-'))
print()
print('总慢窗口数(任一段>5ms):', len(sus))
