#!/usr/bin/env python3
"""Re-derive the README tables of the four-writer attribution study.

usage: python3 -B verify.py [--check]
Reads raw/run.jsonl (round 0 is warmup and excluded) and
raw/server-metrics.csv. With --check, exits 1 if the output differs from
table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ARMS = ["vb-default", "vb-bytes2m", "vb-bytes4m", "ssh377x4"]
POLICIES = ["default", "default-parallel", "none"]


def load():
    with open(os.path.join(HERE, "raw", "run.jsonl"), encoding="ascii") as stream:
        rows = [json.loads(line) for line in stream if line.startswith('{"round"')]
    return [row for row in rows if row["round"] > 0]


def metric(row, name, field="total"):
    value = row["metrics"].get(name, 0)
    if isinstance(value, dict):
        return value[field]
    return value


def table(rows):
    med = statistics.median
    out = []
    for policy in POLICIES:
        by = {arm: {row["round"]: row for row in rows
                    if row["arm"] == arm and row["policy"] == policy} for arm in ARMS}
        for arm in ARMS:
            trials = list(by[arm].values())
            line = ("%-16s %-10s n=%d complete_mib_s=%.1f wall_s=%.3f "
                    "job_p95_ms=%.2f job_p99_ms=%.2f" % (
                        policy, arm, len(trials),
                        med(row["complete_mib_s"] for row in trials),
                        med(row["wall_s"] for row in trials),
                        med(med(job["clat_p95_ms"] for job in row["jobs"]) for row in trials),
                        med(med(job["clat_p99_ms"] for job in row["jobs"]) for row in trials)))
            if arm.startswith("vb"):
                line += (" fallocate_calls=%g fallocate_sum_ms=%.1f fallocate_max_ms=%.1f"
                         " window_wait_count=%g window_wait_bytes=%g" % (
                             med(metric(r, "client.fuse.fallocate.latency_ns", "count") for r in trials),
                             med(metric(r, "client.fuse.fallocate.latency_ns") for r in trials) / 1e6,
                             med(metric(r, "client.fuse.fallocate.latency_ns", "max") for r in trials) / 1e6,
                             med(metric(r, "client.write.window_wait.count") for r in trials),
                             med(metric(r, "client.write.window_wait.bytes") for r in trials)))
            if arm != "vb-default":
                ratios = [by[arm][r]["complete_mib_s"] / by["vb-default"][r]["complete_mib_s"]
                          for r in sorted(by["vb-default"])]
                line += " paired_vs_vb_default=%.3f favorable=%d/%d" % (
                    med(ratios), sum(x > 1 for x in ratios), len(ratios))
            out.append(line)
    server = {}
    with open(os.path.join(HERE, "raw", "server-metrics.csv"), encoding="ascii") as stream:
        for line in stream:
            parts = line.strip().split(",")
            if len(parts) == 6 and parts[0] == "summary":
                server[parts[1]] = [int(x) for x in parts[2:]]
    for name in ("server.syscall.fallocate_ns", "server.fallocate.lease_acquire_ns",
                 "server.dispatch.FAllocate.latency_ns"):
        count, total, low, high = server[name]
        out.append("%s count=%d mean_ms=%.3f min_ms=%.3f max_ms=%.3f" % (
            name, count, total / count / 1e6, low / 1e6, high / 1e6))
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
        print("OK: table.txt matches raw data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
