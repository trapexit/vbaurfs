#!/usr/bin/env python3
"""Re-derive the README table of the coherent-mode writeback-cache A/B.

usage: python3 -B verify.py [--check]
Reads raw/run.jsonl (one JSON object per trial; round 0 is warmup and is
excluded). Prints, per workload and arm, the median/min/max rate, median
client CPU seconds per GiB, and paired ratios against the coherent default.
With --check, exits 1 if the printed table differs from table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ARMS = ["coherent", "coherent-wb", "direct"]
WORKLOADS = ["seq1x4g", "par8x256m", "small4k-64m"]


def load():
    rows = []
    with open(os.path.join(HERE, "raw", "run.jsonl"), encoding="ascii") as stream:
        for line in stream:
            if line.startswith('{"round"'):
                rows.append(json.loads(line))
    return [row for row in rows if row["round"] > 0]


def cpu_per_gib(row):
    counters = row["counters"]
    cpu = (counters["process.cpu.user_us"] + counters["process.cpu.system_us"]) / 1e6
    return cpu / (row["threads"] * row["mib_per_file"] / 1024.0)


def table(rows):
    out = []
    for workload in WORKLOADS:
        by = {arm: {row["round"]: row for row in rows
                    if row["arm"] == arm and row["workload"] == workload}
              for arm in ARMS}
        for arm in ARMS:
            rates = [row["mib_per_s"] for row in by[arm].values()]
            cpu = [cpu_per_gib(row) for row in by[arm].values()]
            line = "%-12s %-11s n=%d median=%.1f min=%.1f max=%.1f cpu_s_per_gib=%.3f" % (
                workload, arm, len(rates), statistics.median(rates), min(rates),
                max(rates), statistics.median(cpu))
            if arm != "coherent":
                ratios = [by[arm][r]["mib_per_s"] / by["coherent"][r]["mib_per_s"]
                          for r in sorted(by["coherent"])]
                line += " paired_vs_coherent=%.3f favorable=%d/%d" % (
                    statistics.median(ratios), sum(x > 1 for x in ratios), len(ratios))
            out.append(line)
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
