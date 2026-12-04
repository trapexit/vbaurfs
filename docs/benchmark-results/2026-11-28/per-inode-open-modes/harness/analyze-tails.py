#!/usr/bin/env python3
"""Plan section 2 adoption gate for xh-v1.py results.

usage: analyze.py RESULTS_JSONL

Per workload, against `base`:
- rate: median paired cand/base ratio, rounds favoring cand, and the
  same-binary placebo's paired ratio range;
- tails: for each latency series and percentile (p95, p99; fsync, close,
  syncfs as recorded), the median paired cand/base ratio, rounds where
  cand was not worse, and the placebo's paired range. A tail counts as a
  regression when the cand median ratio exceeds the placebo's maximum
  paired ratio, or when cand is worse in at least 7 of 9 rounds and its
  median ratio exceeds the placebo's median (a consistent shift that one
  wild placebo round would otherwise hide); lower is better.
Prints a table and exits 0."""
import collections
import json
import statistics
import sys

rows = [json.loads(line) for line in open(sys.argv[1])]
res = collections.defaultdict(dict)
for r in rows:
    if "workload" in r:
        res[(r["workload"], r["arm"])][r["round"]] = r


def paired(arm, base, get):
    out = []
    for rnd, b in base.items():
        a = arm.get(rnd)
        if a is None:
            continue
        x, y = get(a), get(b)
        if x is None or y is None or y == 0:
            continue
        out.append(x / y)
    return out


def fmt(values):
    if not values:
        return "-"
    return "%.3f (%.3f-%.3f)" % (statistics.median(values), min(values), max(values))


workloads = sorted({w for (w, _a) in res}, key=lambda w: ["seq-wronly", "par8-wronly",
                    "seq-rdwr", "create4k", "rewrite4k"].index(w))
print("| workload | metric | base median | cand median | cand/base median (range) | rounds cand not worse | placebo/base (range) | verdict |")
print("|---|---|---:|---:|---:|---:|---:|---|")
for w in workloads:
    base = res[(w, "base")]
    cand = res[(w, "cand")]
    plac = res[(w, "base-placebo")]
    rate = lambda r: r["rate"]
    rc, rp = paired(cand, base, rate), paired(plac, base, rate)
    favor = sum(1 for x in rc if x > 1)
    verdict = ("gain" if statistics.median(rc) > max(rp) and favor >= 7 else
               "regress" if statistics.median(rc) < min(rp) else "within placebo")
    print("| %s | rate | %.1f | %.1f | %s | %d/%d | %s | %s |" % (
        w, statistics.median(rate(x) for x in base.values()),
        statistics.median(rate(x) for x in cand.values()), fmt(rc), favor, len(rc), fmt(rp), verdict))
    series = sorted(next(iter(base.values()))["latency_us"])
    for s in series:
        for q in ("p95", "p99"):
            get = (lambda s, q: lambda r: (r["latency_us"].get(s) or {}).get(q))(s, q)
            if any(get(x) is None for x in base.values()):
                continue
            n = next(iter(base.values()))["latency_us"][s]["n"]
            if n < 20 and q == "p95":
                continue
            label = "%s %s" % (s, q if n >= 20 else "(n=%d each)" % n)
            tc, tp = paired(cand, base, get), paired(plac, base, get)
            notworse = sum(1 for x in tc if x <= 1)
            worse = len(tc) - notworse
            verdict = ("REGRESS" if statistics.median(tc) > max(tp) or
                       (worse >= 7 and statistics.median(tc) > statistics.median(tp)) else
                       "better" if statistics.median(tc) < min(tp) else "within placebo")
            print("| | %s | %.0f | %.0f | %s | %d/%d | %s | %s |" % (
                label, statistics.median(get(x) for x in base.values()),
                statistics.median(get(x) for x in cand.values()), fmt(tc), notworse, len(tc),
                fmt(tp), verdict))
