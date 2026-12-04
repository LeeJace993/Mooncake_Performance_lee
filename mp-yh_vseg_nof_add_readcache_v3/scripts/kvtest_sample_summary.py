"""Reduce a completed kvtest measurement CSV in the client Pod."""
import argparse
import csv
import gzip
import json
import math
import os
from pathlib import Path
import tempfile


def reduce_samples(source):
    operations = {}
    with open(source, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        required = {"operation", "status", "elapsed_us", "latency_ms", "bytes"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("unsupported kvtest sample columns")
        for row in reader:
            op = operations.setdefault(row["operation"], {"latencies_ms": [], "bytes": 0,
                                                         "errors": 0, "seconds": {}})
            second = int(row["elapsed_us"]) // 1_000_000
            point = op["seconds"].setdefault(second, [0, 0, 0., 0.])
            if row["status"] != "OK":
                op["errors"] += 1
                point[1] += 1
                continue
            latency = float(row["latency_ms"])
            if not math.isfinite(latency) or latency < 0:
                raise ValueError("invalid kvtest latency")
            op["latencies_ms"].append(latency)
            op["bytes"] += int(row["bytes"])
            point[0] += 1
            point[2] += latency
            point[3] = max(point[3], latency)
    for op in operations.values():
        # Sorted values compress well and preserve exact cross-Pod percentiles.
        op["latencies_ms"].sort()
    return {"schema": 1, "operations": operations}


def write_summary(source, output):
    data = reduce_samples(source)
    fd, temp = tempfile.mkstemp(dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as raw:
            with gzip.open(raw, "wt", encoding="utf-8", compresslevel=3) as stream:
                json.dump(data, stream, separators=(",", ":"), allow_nan=False)
        os.replace(temp, output)
    finally:
        Path(temp).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    write_summary(args.source, args.output)
