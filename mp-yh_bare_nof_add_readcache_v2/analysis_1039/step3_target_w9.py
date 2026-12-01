import re, glob, os
from collections import defaultdict
import datetime as dt

BASE = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official\target_logs"
TGT_DIR = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v2\analysis_0838"

row_re = re.compile(r'^\s+([\w >()-]+?):\s+(\d+) ticks, n=(\d+), avg=(\d+) ns(?:, total=(\d+) ms)?')
tot_re = re.compile(r'^\s+TOTAL \(parse->rsp\):\s+(\d+) ticks, n=(\d+), avg=(\d+) us')

# 注意打点判读铁律: tick=10ns; 累计不清零(除非建链) —— 每块是自上次以来的累计
# 但 DUMP_SEC 周期 poller 是否清零? 检查: 若不清零, n 应单调增; 若清零, n ~ 每5s ops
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

stores = sorted(glob.glob(BASE + os.sep + 'mooncake-store-0-*'))
store_names = [os.path.basename(s)[-5:] for s in stores]

# 1) 单 store 看 n 是否单调增(判断清零语义)
b0 = parse_log(stores[0] + os.sep + 'nvmf_tgt.log')
print('store', store_names[0], 'blocks:', len(b0))
ns_w9 = [b['rows'].get('W9 exec->cpl (SSD)', (0,0,0,0))[1] for b in b0]
print('W9 n 序列(前20):', ns_w9[:20])
print('W9 n 单调增?', all(b >= a for a, b in zip(ns_w9, ns_w9[1:])))
print('W9 n 差分典型值:', [max(0,b-a) for a,b in zip(ns_w9[:12], ns_w9[1:13])])
print()

# 2) 全 store: W9 的 per-5s 增量 avg (差分 avg 无意义, 用 total_ms 差分 / n 差分 => 平均延迟)
# 若 poller 清零: 直接 avg; 先按单调性判断
