import re, glob, os
from collections import defaultdict
import datetime as dt

BASE = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official\target_logs"
HZ = 1e8

# 每个 5s dump 块 -> 时间戳取块前最近的 [TS] 行
# 字段: 各 W 段 ticks/n/avg/total, TOTAL
row_re = re.compile(r'^\s+(W\d+\w?|push JFC wait|release|capsule splits|TOTAL)[^:]*:\s+(\d+) ticks, n=(\d+), avg=(\d+) ns(?:, total=(\d+) ms)?')

stores = sorted(glob.glob(BASE + os.sep + 'mooncake-store-0-*'))
print('stores:', len(stores))

# 先看 bench 窗口 & 每块时间
f = stores[0] + os.sep + 'nvmf_tgt.log'
blocks = []
prev_ts = None
cur = None
for l in open(f, encoding='utf-8', errors='replace'):
    m = re.search(r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[.,]', l)
    if m:
        prev_ts = m.group(1)
        continue
    if 'target timing breakdown' in l:
        cur = {'ts': prev_ts, 'rows': {}}
        blocks.append(cur)
        continue
    if cur is not None:
        rm = row_re.match(l)
        if rm:
            cur['rows'][rm.group(1)] = (int(rm.group(2)), int(rm.group(3)), int(rm.group(4)))
        elif l.startswith('====') and 'breakdown' not in l:
            pass
        # 块在下一个 NOTICE 行(带[ts])之前结束;遇到非缩进行结束
        if not l.startswith(' ') and 'breakdown' not in l and l.strip():
            cur = None

print('blocks:', len(blocks))
# W9 SSD 段时间线: 每 5s 块的 W9 avg_us 与 total_ms；慢窗口在哪
fmt = '%Y-%m-%d %H:%M:%S'
print()
print('ts                 | W9 n    avg_us | TOTAL n  avg_us | W7post | W8JFC')
for b in blocks:
    r = b['rows']
    w9 = r.get('W9 exec->cpl (SSD)'.split()[0] if False else 'W9', (0,0,0))
    # key 名以 row_re group(1) 实际是什么再对
    tot = r.get('TOTAL', (0,0,0))
    print(b['ts'], r.get('W9'), '|', tot)
    if b is blocks[3]: break
