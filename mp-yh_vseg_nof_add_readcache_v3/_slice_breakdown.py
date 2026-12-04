import re, os, sys, glob
from datetime import datetime
PODS = sorted(glob.glob("outputs/20261123-1134/logs/target_logs/mooncake-store-0-*"))
tsre = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
num = re.compile(r"(-?\d+) ticks, n=(\d+), avg=(\d+) (ns|us)")
kv = re.compile(r"n=(\d+), miss=(\d+)")
FIELDS = ["W4p","W4a","W4b","W5imp","W6reg","W7","W8","W9","push","W10","rel","TOT"]
HZ = 1e8

def parse(path):
    blocks, cur, last_ts = [], None, None
    for line in open(path, encoding="utf-8", errors="replace"):
        m = tsre.match(line)
        if m:
            last_ts = m.group(1); continue
        if "timing breakdown (hz=" in line:
            if cur: blocks.append(cur)
            cur = {"pod": os.path.basename(os.path.dirname(path)), "ts": last_ts}
            continue
        if cur is None: continue
        s = line.strip()
        for k, pref in (("W4p","W4p"),("W4a","W4a"),("W4b","W4b"),("W5imp","W5 import"),
                        ("W6reg","W6 register"),("W7","W7"),("W8","W8"),("W9","W9"),
                        ("push","push"),("W10","W10"),("rel","release"),("TOT","TOTAL")):
            if s.startswith(pref):
                mm = num.search(s); cur[k] = (int(mm.group(1)), int(mm.group(2))) if mm else (0,0)
        if s.startswith("W5 cache"):
            mm = kv.search(s); cur["W5"] = (int(mm.group(1)), int(mm.group(2))) if mm else (0,0)
        if s.startswith("W6 cache"):
            mm = kv.search(s); cur["W6"] = (int(mm.group(1)), int(mm.group(2))) if mm else (0,0)
    if cur: blocks.append(cur)
    return blocks

lo, hi = "11:35:00", "11:40:00"
if len(sys.argv) > 2: lo, hi = sys.argv[1], sys.argv[2]
sel = []
for p in PODS:
    f = os.path.join(p, "nvmf_tgt.log")
    if not os.path.exists(f): 
        print("MISSING", p); continue
    for b in parse(f):
        t = (b.get("ts") or "")[11:19]
        if lo <= t <= hi and b["TOT"][0] > 0:
            sel.append(b)
print("window %s .. %s  busy blocks=%d  pods=%d" % (lo, hi, len(sel), len({b['pod'] for b in sel})))
if not sel: sys.exit(0)
ts = sorted({b['ts'] for b in sel if b.get('ts')})
print("first=%s last=%s" % (ts[0], ts[-1]))

def s(k, i=0): return sum(b.get(k,(0,0))[i] for b in sel)
tot = s("TOT")
ops = s("TOT",1)
print("ops=%d  avg TOTAL=%.0f us" % (ops, tot/ops/HZ*1e6))
print("\n%-16s %8s %10s %8s" % ("stage","avg_ns","total_ms","share%"))
for k, label in [("W4p","peek->parse"),("W4a","parse capsule"),("W4b","iobuf alloc"),
                 ("W5imp","import_seg"),("W6reg","register miss"),("W7","post WR"),
                 ("W8","JFC wait pull"),("W9","exec->cpl target"),("push","push JFC C2H"),
                 ("W10","send rsp"),("rel","release")]:
    t, n = s(k), s(k,1)
    print("%-16s %8.0f %10.0f %7.2f%%" % (label, (t/n/1e2 if n else 0), t/HZ*1000, 100.0*t/tot))
print("%-16s %8.0f %10.0f" % ("TOTAL", tot/ops/1e2, tot/HZ*1000))
print("\ncache: W5 hit=%d miss=%d (%.4f%% hit)  W6 hit=%d miss=%d" % (
    s("W5"), s("W5",1), 100.0*s("W5")/max(1,s("W5")+s("W5",1)), s("W6"), s("W6",1)))
print("\nper-pod in window:")
for pod in sorted({b['pod'] for b in sel}):
    pb = [b for b in sel if b['pod']==pod]
    t = sum(b["TOT"][0] for b in pb); n = sum(b["TOT"][1] for b in pb)
    w9t = sum(b.get("W9",(0,0))[0] for b in pb); w9n = sum(b.get("W9",(0,0))[1] for b in pb)
    pt = sum(b.get("push",(0,0))[0] for b in pb); pn = sum(b.get("push",(0,0))[1] for b in pb)
    b4 = sum(b.get("W4b",(0,0))[0] for b in pb); n4 = sum(b.get("W4b",(0,0))[1] for b in pb)
    print("  %-26s ops=%8d TOTAL=%7.0fus  W9=%6.0fns W8=%6.0fns push=%6.0fns W4b=%5.0fns(%d)" % (
        pod, n, t/n/HZ*1e6, w9t/max(1,w9n)/1e2, 
        sum(b.get("W8",(0,0))[0] for b in pb)/max(1,sum(b.get("W8",(0,0))[1] for b in pb))/1e2,
        pt/max(1,pn)/1e2, b4/max(1,n4)/1e2, n4))
