#!/usr/bin/env python3
"""Re-derive the README table of the writer/reader coupling study.

usage: python3 -B verify.py [--check]
Reads raw/{before,after,before-high-load}/run.jsonl (round 0 is warmup and
excluded). Reader throughput is reads completed per second of the scenario:
6 s for reader-only, the writer's elapsed time for mixed. With --check, exits
1 if the output differs from table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WRITER_MIB = 4096
READER_ONLY_S = 6.0


def load(part):
    with open(os.path.join(HERE, "raw", part, "run.jsonl"), encoding="ascii") as stream:
        rows = [json.loads(line) for line in stream if line.startswith('{"round"')]
    return [row for row in rows if row["round"] > 0]


def duration(row):
    if row["writer_mib_s"]:
        return WRITER_MIB / row["writer_mib_s"]
    return READER_ONLY_S


def table():
    med = statistics.median
    out = []
    for part in ("before", "after", "before-high-load"):
        rows = load(part)
        for scenario in ("reader", "writer", "mixed"):
            trials = [row for row in rows if row["scenario"] == scenario]
            rates = [row["reads"] / duration(row) for row in trials]
            out.append(
                "%-16s %-6s n=%d reads_per_s=%.0f read_p50_ms=%.3f read_p99_ms=%.3f "
                "read_max_ms=%.1f stat_p50_ms=%.3f stat_p99_ms=%.3f writer_mib_s=%.0f "
                "writer_min=%.0f writer_max=%.0f" % (
                    part, scenario, len(trials), med(rates),
                    med(row["read_p50_ms"] for row in trials),
                    med(row["read_p99_ms"] for row in trials),
                    med(row["read_max_ms"] for row in trials),
                    med(row["stat_p50_ms"] for row in trials),
                    med(row["stat_p99_ms"] for row in trials),
                    med(row["writer_mib_s"] for row in trials),
                    min(row["writer_mib_s"] for row in trials),
                    max(row["writer_mib_s"] for row in trials)))
        loads = [row["server_load_start"] for row in rows]
        out.append("%-16s server_load_start min=%.2f max=%.2f" % (part, min(loads), max(loads)))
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
