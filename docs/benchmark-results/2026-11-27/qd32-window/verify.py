#!/usr/bin/env python3
"""Re-derive the README tables of the QD32 write-window study.

usage: python3 -B verify.py [--check]
Reads raw/run.jsonl (round 0 is warmup and excluded). With --check, exits 1
if the output differs from table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ARMS = ["vb-default", "vb-w32", "vb-w64", "ssh373", "ssh377x4"]
COUNTERS = ["client.write.window_wait.count", "client.write.window_wait.bytes",
            "client.write.window_wait.range", "client.write.window_wait.other",
            "client.write.inflight_depth.le_8", "client.write.inflight_depth.le_16",
            "client.write.inflight_depth.le_32", "client.write.inflight_depth.le_64"]


def load():
    with open(os.path.join(HERE, "raw", "run.jsonl"), encoding="ascii") as stream:
        rows = [json.loads(line) for line in stream if line.startswith('{"round"')]
    return [row for row in rows if row["round"] > 0]


def table(rows):
    out = []
    by = {arm: {row["round"]: row for row in rows if row["arm"] == arm} for arm in ARMS}
    for arm in ARMS:
        trials = list(by[arm].values())
        med = lambda key: statistics.median(row[key] for row in trials)
        line = ("%-10s n=%d iops_median=%.0f iops_min=%.0f iops_max=%.0f "
                "p50_us=%.0f p95_us=%.0f p99_us=%.0f" % (
                    arm, len(trials), med("write_iops"),
                    min(row["write_iops"] for row in trials),
                    max(row["write_iops"] for row in trials),
                    med("clat_p50_us"), med("clat_p95_us"), med("clat_p99_us")))
        if arm != "vb-default":
            ratios = [by[arm][r]["write_iops"] / by["vb-default"][r]["write_iops"]
                      for r in sorted(by["vb-default"])]
            line += " paired_vs_vb_default=%.3f favorable=%d/%d" % (
                statistics.median(ratios), sum(x > 1 for x in ratios), len(ratios))
        out.append(line)
    for arm in ARMS[:3]:
        trials = list(by[arm].values())
        parts = []
        for name in COUNTERS:
            values = [row["metrics"].get(name, 0) for row in trials]
            parts.append("%s=%g" % (name.split("client.write.")[1], statistics.median(values)))
        out.append("%-10s median_counters %s" % (arm, " ".join(parts)))
    loads = [row["server_load_start"] for row in rows]
    out.append("server_load_start min=%.2f max=%.2f" % (min(loads), max(loads)))
    return "\n".join(out) + "\n"


def main():
    text = table(load())
    sys.stdout.write(text)
    if "--check" in sys.argv[1:]:
        with open(os.path.join(HERE, "table.txt"), encoding="ascii") as stream:
            if stream.read() != text:
                print("MISMATCH: table.txt differs from raw data", file=sys.stderr)
                return 1
        print("OK: table.txt matches raw/run.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
