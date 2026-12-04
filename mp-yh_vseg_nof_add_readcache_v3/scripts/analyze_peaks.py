#!/usr/bin/env python3
"""Locate and split get_buffer latency peaks for one mp-yh run directory.

Read-only. Three independent data sources, each optional:

  1. logs/rank_official/*.samples.csv   (needs MP_KEEP_KVTEST_RAW=1 to survive
     a successful run) -> per-second get_buffer/upsert latency series and the
     peak windows.
  2. logs/rank_official/*.log.glog      -> sampled `get_breakdown` stages
     (query_us / alloc_us / read_us). Binned by wall clock, so it shows
     *which stage* moves inside a peak.
  3. logs/rank_official/target_logs/**/nvmf_tgt.log (needs
     SPDK_URMA_TARGET_DUMP_SEC on the target) -> cumulative `URMA target
     timing breakdown` dumps. Consecutive dumps are differenced into
     per-interval per-stage averages.

Usage:
  python3 scripts/analyze_peaks.py outputs/20261122-1604
  python3 scripts/analyze_peaks.py outputs/<run> --bin 5 --top 8
  python3 scripts/analyze_peaks.py outputs/<run> --no-glog --no-target
"""
import argparse
import collections
import csv
import glob
import os
import re
import statistics
import sys

OPS = ("get_buffer", "upsert_from")
BREAKDOWN = re.compile(
    r"get_breakdown key\[[^\]]*\] start_time\[([\d\-: .]+)\].*?"
    r"query_us\[(\d+)\].*?alloc_us\[(\d+)\].*?read_us\[(\d+)\].*?"
    r"total_us\[(\d+)\]")
TGT_LINE = re.compile(r"^\s+(.+?):\s+(\d+) ticks, n=(\d+), avg=(\d+) ns")
TGT_HDR = re.compile(r"==== URMA target timing breakdown \(hz=(\d+)\)")
TGT_TIME = re.compile(r"\[?(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d\.\d+)")


def clock_seconds(stamp):
    hh, mm, ss = stamp.split()[1].split(":")
    return int(hh) * 3600 + int(mm) * 60 + float(ss)


def pct(values, p):
    values = sorted(values)
    if not values:
        return 0.0
    return values[min(len(values) - 1, int(p * len(values)))]


def load_samples(run_dir):
    """{op: {second: [latency_ms]}} plus a wall-clock offset is unknown, so
    everything is elapsed time since the first sample."""
    data = {op: collections.defaultdict(list) for op in OPS}
    files = sorted(glob.glob(os.path.join(
        run_dir, "logs", "rank_official", "*.samples.csv")))
    if not files:
        return None, 0
    t0 = None
    for path in files:
        with open(path, newline="") as fh:
            for row in csv.DictReader(fh):
                op = row.get("operation")
                if op not in data:
                    continue
                try:
                    us = int(row["elapsed_us"])
                    lat = float(row["latency_ms"])
                except (KeyError, ValueError):
                    continue
                t0 = us if t0 is None or us < t0 else t0
                data[op][us // 1000000].append(lat)
    return data, len(files)


def report_samples(data, bin_s, top):
    print("== samples.csv: per-{}s latency (ms)".format(bin_s))
    n_sec = max((max(d) for d in data.values() if d), default=-1)
    if n_sec < 0:
        print("  (no samples)")
        return []
    rows = []
    for start in range(0, n_sec + 1, bin_s):
        cells = {}
        for op in OPS:
            vals = []
            for s in range(start, start + bin_s):
                vals.extend(data[op].get(s, ()))
            if vals:
                cells[op] = (len(vals), statistics.mean(vals),
                             pct(vals, .5), pct(vals, .9), pct(vals, .99))
        rows.append((start, cells))
    # baseline = median of the per-window get_buffer means; a peak window is
    # any window whose mean exceeds baseline by more than 25%.
    means = [c["get_buffer"][1] for _, c in rows if "get_buffer" in c]
    base = statistics.median(means) if means else 0.0
    print("  window  op          n      avg    p50    p90    p99")
    peaks = []
    for start, cells in rows:
        for op in OPS:
            if op not in cells:
                continue
            n, avg, p50, p90, p99 = cells[op]
            flag = ""
            if op == "get_buffer" and base and avg > base * 1.25:
                flag = "  <== peak"
                peaks.append((start, avg, p50, p99))
            print("  {:>6}  {:<11} {:>6} {:>7.2f} {:>6.2f} {:>6.2f} {:>6.2f}{}"
                  .format(start, op, n, avg, p50, p90, p99, flag))
    if base:
        print("  get_buffer baseline (median window mean) = {:.2f} ms".format(base))
    if peaks:
        print("  peak windows (start s, avg, p50, p99):")
        for p in sorted(peaks, key=lambda r: -r[1])[:top]:
            print("    {:>6}s  avg={:.2f}  p50={:.2f}  p99={:.2f}".format(*p))
    return [p[0] for p in peaks]


def load_breakdown(run_dir):
    rows = []
    for path in sorted(glob.glob(os.path.join(
            run_dir, "logs", "rank_official", "*.log.glog"))):
        with open(path, errors="ignore") as fh:
            for line in fh:
                if "get_breakdown" not in line:
                    continue
                m = BREAKDOWN.search(line)
                if not m:
                    continue
                stamp, query, alloc, read, total = m.groups()
                rows.append((clock_seconds(stamp), int(query), int(alloc),
                             int(read), int(total)))
    rows.sort()
    return rows


def report_breakdown(rows, bin_s, peaks=None):
    print("\n== glog get_breakdown (sampled): stage means (us)")
    if not rows:
        print("  (no sampled get_breakdown lines)")
        return
    t0 = rows[0][0]
    binned = collections.defaultdict(list)
    for t, query, alloc, read, total in rows:
        binned[int((t - t0) // bin_s) * bin_s].append((query, alloc, read, total))
    read_means = [statistics.mean(x[2] for x in v) for v in binned.values()]
    read_base = statistics.median(read_means) if read_means else 0.0
    print("  offset  n   query   alloc     read    total")
    for start in sorted(binned):
        v = binned[start]
        q, a, r, tot = (statistics.mean(x[i] for x in v) for i in range(4))
        flag = ""
        if read_base and r > read_base * 1.3:
            flag = "  <== read-stage peak"
        print("  {:>6} {:>3} {:>7.1f} {:>7.1f} {:>8.1f} {:>8.1f}{}"
              .format(start, len(v), q, a, r, tot, flag))
    if read_base:
        print("  read_us baseline (median window mean) = {:.0f} us".format(read_base))


def parse_target_dumps(text):
    """Return [(stamp_or_None, hz, {stage: (ticks, n)})] from nvmf_tgt output.

    Each dump is cumulative since transport creation, so callers must diff
    consecutive snapshots. Stage lines look like
    "  W9 exec->cpl (target):  1208 ticks, n=12345, avg=1208000 ns, total=..."."""
    snaps = []
    cur = None
    hz = 0
    stamp = None
    for line in text.splitlines():
        m = TGT_HDR.search(line)
        if m:
            if cur:
                snaps.append((stamp, hz, cur))
            cur = {}
            hz = int(m.group(1))
            stamp = TGT_TIME.search(line)
            stamp = stamp.group(1) if stamp else None
            continue
        if cur is None:
            continue
        if stamp is None:
            m = TGT_TIME.search(line)
            if m:
                stamp = m.group(1)
        m = TGT_LINE.match(line)
        if m:
            name, ticks, n, _avg = m.groups()
            cur[name.strip()] = (int(ticks), int(n))
    if cur:
        snaps.append((stamp, hz, cur))
    return snaps


def report_target(run_dir, top_windows):
    files = sorted(glob.glob(os.path.join(
        run_dir, "logs", "rank_official", "target_logs", "**", "nvmf_tgt.log"),
        recursive=True))
    if not files:
        print("\n== target timing: no target_logs/nvmf_tgt.log found")
        return
    for path in files:
        snaps = [s for s in parse_target_dumps(
            open(path, errors="ignore").read()) if s[2]]
        print("\n== target timing deltas: {}".format(
            os.path.relpath(path, run_dir)))
        if len(snaps) < 2:
            print("  need >=2 dumps (set SPDK_URMA_TARGET_DUMP_SEC)")
            continue
        last = None
        for idx, (stamp, hz, cur) in enumerate(snaps):
            if last is not None and hz:
                deltas = []
                for name, (ticks, n) in cur.items():
                    pt, pn = last.get(name, (0, 0))
                    dn = n - pn
                    if dn > 0:
                        us = (ticks - pt) / dn * 1e6 / hz
                        deltas.append((name, us, dn))
                print("  {:<28} {}".format(
                    stamp or "dump#{}".format(idx),
                    "  ".join("{}={:.0f}us(n={})".format(k.split(" ")[0], v, dn)
                              for k, v, dn in deltas)))
            last = cur


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--bin", type=int, default=1, help="bin width in seconds")
    ap.add_argument("--top", type=int, default=8, help="how many peak windows")
    ap.add_argument("--no-samples", action="store_true")
    ap.add_argument("--no-glog", action="store_true")
    ap.add_argument("--no-target", action="store_true")
    args = ap.parse_args()
    if not os.path.isdir(args.run_dir):
        sys.exit("not a directory: {}".format(args.run_dir))
    peaks = []
    if not args.no_samples:
        data, nfiles = load_samples(args.run_dir)
        if data is None:
            print("== samples.csv: none (successful runs delete them unless "
                  "MP_KEEP_KVTEST_RAW=1)")
        else:
            print("== samples.csv: {} instance files".format(nfiles))
            peaks = report_samples(data, args.bin, args.top)
    if not args.no_glog:
        rows = load_breakdown(args.run_dir)
        # glog breakdown is offset from the first sampled request, not from the
        # sample t0; peaks are matched on the same elapsed-time grid because
        # both start at the beginning of the load.
        report_breakdown(rows, args.bin, set(peaks))
    if not args.no_target:
        report_target(args.run_dir, args.top)


if __name__ == "__main__":
    main()
