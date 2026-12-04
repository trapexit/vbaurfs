#!/usr/bin/env python3
"""Paired adoption-gate report for a scorecard run with a candidate arm.

usage: python3 -B tools/scorecard_gate.py RUN_DIR CANDIDATE [--baseline vb] [--placebo vb-placebo]

For every cell and every RTT suffix present (LAN, @rttNms), pairs the
candidate with the baseline within each measured round and reports:
- the median of the per-round candidate/baseline rate ratios;
- how many rounds favor the candidate;
- the same ratio for the placebo arm (same binary and flags as the
  baseline), whose spread bounds run-to-run noise;
- median p99 latency of each arm.
It reads the per-trial values tools/scorecard_analyze.py aggregates, so
the medians match scorecard.md.
"""
import argparse
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scorecard_analyze as sa  # noqa: E402


def p99_us(rows):
    values = [d["p99_ns"] for d in rows.values() if d.get("p99_ns")]
    return "%.0f" % (statistics.median(values) / 1e3) if values else ""


def paired(numer, denom):
    return [numer[r]["rate"] / denom[r]["rate"] for r in sorted(set(numer) & set(denom))
            if numer[r].get("rate") and denom[r].get("rate")]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir")
    parser.add_argument("candidate")
    parser.add_argument("--baseline", default="vb")
    parser.add_argument("--placebo", default="vb-placebo")
    args = parser.parse_args(argv)

    results = sa.load(args.run_dir)
    by = {}
    for t in results["trials"]:
        if not t["measured"] or t["instrumented"] or t["status"] != "ok":
            continue
        arm, _, rtt = t["arm"].partition("@")
        by.setdefault((t["cell"], rtt, arm), {})[t["round"]] = t["derived"]

    out = ["| cell | rtt | candidate/baseline (median paired) | rounds favoring | "
           "placebo/baseline | placebo range | p99 baseline us | p99 candidate us |",
           "|---|---|---:|---:|---:|---|---:|---:|"]
    for cell, rtt in sorted({(c, r) for (c, r, _a) in by}):
        base = by.get((cell, rtt, args.baseline), {})
        cand = by.get((cell, rtt, args.candidate), {})
        plac = by.get((cell, rtt, args.placebo), {})
        ratios = paired(cand, base)
        if not ratios:
            continue
        placebo = paired(plac, base)
        out.append("| %s | %s | %.3f | %d/%d | %s | %s | %s | %s |" % (
            cell, rtt or "lan", statistics.median(ratios),
            sum(1 for x in ratios if x > 1), len(ratios),
            "%.3f" % statistics.median(placebo) if placebo else "",
            "%.3f-%.3f" % (min(placebo), max(placebo)) if placebo else "",
            p99_us(base), p99_us(cand)))
    sys.stdout.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
