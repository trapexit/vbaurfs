#!/usr/bin/env python3
"""Re-derive the README tables of the write-window study.

usage: python3 -B verify.py [--check]
Reads raw/sweep/run.jsonl (4 arms, 7 measured rounds) and
raw/confirm/run.jsonl (3 arms incl. a same-binary placebo, 9 measured rounds).
Round 0 of each is warmup and excluded. With --check, exits 1 if the output
differs from table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
METRICS = {"qd32": ("iops", ["p50_us", "p95_us", "p99_us"]),
           "mw4": ("complete_mib_s", ["p50_us", "p95_us", "p99_us"]),
           "seq1": ("mib_s", [])}


def load(part):
    with open(os.path.join(HERE, "raw", part, "run.jsonl"), encoding="ascii") as stream:
        rows = [json.loads(line) for line in stream if line.startswith('{"round"')]
    return [row for row in rows if row["round"] > 0]


def section(name, rows, arms, base):
    med = statistics.median
    out = ["[%s]" % name]
    for workload, (rate, lats) in METRICS.items():
        by = {arm: {row["round"]: row for row in rows
                    if row["arm"] == arm and row["workload"] == workload} for arm in arms}
        for arm in arms:
            trials = list(by[arm].values())
            line = "%-5s %-12s n=%d %s=%.1f" % (workload, arm, len(trials), rate,
                                               med(row[rate] for row in trials))
            for lat in lats:
                line += " %s=%.0f" % (lat, med(row[lat] for row in trials))
            if arm != base:
                keys = sorted(by[base])
                ratios = [by[arm][k][rate] / by[base][k][rate] for k in keys]
                line += " rate_paired=%.3f favorable=%d/%d" % (
                    med(ratios), sum(x > 1 for x in ratios), len(ratios))
                for lat in lats[1:]:
                    lr = [by[arm][k][lat] / by[base][k][lat] for k in keys]
                    line += " %s_paired=%.2f lower=%d/%d" % (
                        lat, med(lr), sum(x < 1 for x in lr), len(lr))
            out.append(line)
    loads = [row["server_load_start"] for row in rows]
    out.append("server_load_start min=%.2f max=%.2f" % (min(loads), max(loads)))
    return out


def table():
    out = section("sweep", load("sweep"), ["w16", "w32", "w64-b4m", "w64-b8m"], "w16")
    out += section("confirm", load("confirm"), ["w16", "w16-placebo", "w64-b8m"], "w16")
    return "\n".join(out) + "\n"


def main():
    text = table()
    sys.stdout.write(text)
    if "--check" in sys.argv[1:]:
        with open(os.path.join(HERE, "table.txt"), encoding="ascii") as stream:
            if stream.read() != text:
                print("MISMATCH: table.txt differs from raw data", file=sys.stderr)
                return 1
        print("OK: table.txt matches raw data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
