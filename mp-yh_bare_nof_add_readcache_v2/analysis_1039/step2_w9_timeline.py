import re, glob, os
from collections import defaultdict
import datetime as dt

BASE = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\logs\rank_official\target_logs"

# 完整 dump 块解析: 每行 key = 前缀词, 值 = (ticks, n, avg_ns, total_ms)
row_re = re.compile(r'^\s+([\w >()-]+?):\s+(\d+) ticks, n=(\d+), avg=(\d+) ns(?:, total=(\d+) ms)?')
tot_re = re.compile(r'^\s+TOTAL \(parse->rsp\):\s+(\d+) ticks, n=(\d+), avg=(\d+) us')

def parse_log(path):
    blocks = []
    prev_ts = None
    cur = None
    for l in open(path, encoding='utf-8', errors='replace'):
        m = re.search(r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[.,]', l)
        if m:
            prev_ts = m.group(1)
            if cur is not None:
                cur = None  # 块结束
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

# 主分析: 每 store 每 5s 块, 提取 W9 SSD avg & total, TOTAL avg, W5/W6 cache miss
# bench 窗口先从 bench csv 找
import csv
csvf = r"D:\0_Projects\5_Mooncake\doc\6.mooncake-vesegment\k8s_deploy\Bare_Nof_Without_Vsegment\mp-yh_bare_nof_v3\outputs\20261126-1039-rank-recall\rank\rank_official.csv"
print(open(csvf, encoding='utf-8', errors='replace').read()[:1500])
