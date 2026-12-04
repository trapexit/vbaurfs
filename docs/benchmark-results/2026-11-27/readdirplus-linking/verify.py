#!/usr/bin/env python3
"""Re-derive the README table of the READDIRPLUS linking A/B.

usage: python3 -B verify.py [--check]
Reads raw/ab-run.jsonl (round 0 is warmup and excluded). For each pattern:
median wall ms per arm, the median of the per-round off/on wall ratio,
how many rounds favor the linked arm, and the median GetAttr RPC count per
arm. With --check, exits 1 if the output differs from table.txt.
"""
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    with open(os.path.join(HERE, "raw", "ab-run.jsonl"), encoding="ascii") as stream:
        rows = [json.loads(line) for line in stream if line.startswith("{")]
    return [row for row in rows if row["round"] > 0]


def render(rows):
    out = ["| Pattern | linked (on) ms | unlinked (off) ms | off/on paired ratio | rounds on faster | GetAttr on | GetAttr off |",
           "|---|---:|---:|---:|---:|---:|---:|"]
    for pattern in ("interleaved", "readall"):
        by = {}
        for row in rows:
            if row["pattern"] == pattern:
                by.setdefault(row["round"], {})[row["arm"]] = row
        paired = [r for r in sorted(by) if {"on", "off"} <= set(by[r])]
        on = [by[r]["on"]["wall_ms"] for r in paired]
        off = [by[r]["off"]["wall_ms"] for r in paired]
        ratios = [b / a for a, b in zip(on, off)]
        faster = sum(1 for a, b in zip(on, off) if a < b)
        ga_on = statistics.median(by[r]["on"]["rpcs"].get("GetAttr", 0) for r in paired)
        ga_off = statistics.median(by[r]["off"]["rpcs"].get("GetAttr", 0) for r in paired)
        out.append("| %s | %.1f | %.1f | %.2fx | %d/%d | %g | %g |" % (
            pattern, statistics.median(on), statistics.median(off),
            statistics.median(ratios), faster, len(paired), ga_on, ga_off))
    return "\n".join(out) + "\n"


def main():
    text = render(load())
    if "--check" in sys.argv[1:]:
        with open(os.path.join(HERE, "table.txt"), encoding="ascii") as stream:
            if stream.read() != text:
                sys.stdout.write(text)
                print("MISMATCH: table.txt differs from raw/ab-run.jsonl", file=sys.stderr)
                return 1
        print("OK: table.txt re-derived from raw/ab-run.jsonl")
        return 0
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
