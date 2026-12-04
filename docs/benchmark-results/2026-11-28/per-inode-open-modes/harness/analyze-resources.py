#!/usr/bin/env python3
"""Per-mount client resource use from xh-v1 metrics CSVs.

usage: analyze-resources.py METRICS_DIR

Each metrics-<round>-<arm>.csv is one client mount that ran all five
workloads (identical work in every arm), dumped at unmount. Reports, per
arm, the median over rounds of peak RSS (VmHWM), CPU (user+system), user,
system and voluntary context switches, plus each arm's paired ratio to
`base` (median, range, rounds higher). Figures are per mount, not per
workload: peak RSS is one high-water mark for the whole session."""
import collections
import os
import statistics
import sys

directory = sys.argv[1]
values = collections.defaultdict(dict)
for name in sorted(os.listdir(directory)):
    if not (name.startswith("metrics-") and name.endswith(".csv")):
        continue
    rnd, arm = name[len("metrics-"):-len(".csv")].split("-", 1)
    metric = {}
    for line in open(os.path.join(directory, name)):
        parts = line.rstrip("\n").split(",")
        if len(parts) >= 4 and parts[1].startswith("process."):
            metric[parts[1]] = int(parts[3])
    values[arm][int(rnd)] = {
        "peak RSS MiB": metric["process.rss_peak_bytes"] / 2**20,
        "CPU s": (metric["process.cpu.user_us"] + metric["process.cpu.system_us"]) / 1e6,
        "user s": metric["process.cpu.user_us"] / 1e6,
        "system s": metric["process.cpu.system_us"] / 1e6,
        "voluntary ctx switches": metric["process.ctx_switches.voluntary"],
    }

arms = ("base", "base-placebo", "cand", "base-fast")
print("| metric | " + " | ".join("%s median" % a for a in arms) +
      " | placebo / base | cand / base (rounds higher) | base-fast / base (rounds higher) |")
print("|---|" + "---:|" * len(arms) + "---|---|---|")
for key in next(iter(values["base"].values())):
    medians = [statistics.median(v[key] for v in values[a].values()) for a in arms]

    def paired(arm):
        ratios = [values[arm][r][key] / values["base"][r][key]
                  for r in values["base"] if r in values[arm]]
        return ("%.3f (%.3f-%.3f)" % (statistics.median(ratios), min(ratios), max(ratios)),
                sum(1 for x in ratios if x > 1), len(ratios))
    placebo, cand, fast = paired("base-placebo"), paired("cand"), paired("base-fast")
    print("| %s | %s | %s | %s %d/%d | %s %d/%d |" % (
        key, " | ".join("%.1f" % m if m < 1000 else "%.0f" % m for m in medians),
        placebo[0], cand[0], cand[1], cand[2], fast[0], fast[1], fast[2]))
