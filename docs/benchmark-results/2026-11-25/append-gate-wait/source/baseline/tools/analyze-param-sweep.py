#!/usr/bin/env python3
"""Analyze vbaurfs param-sweep results-raw.csv.

Produces, for read and write throughput SEPARATELY:
  * factorial: main effect of each boolean (mean MiB/s when on - when off),
    plus the best/worst boolean combination.
  * ofat: for each numeric param, the median-per-level curve and the
    sensitivity swing (best level - worst level).
  * A combined parameter rank ordering by |effect| / swing.

Median is used across reps to suppress outliers. Negative, non-numeric, and
non-finite metric values are ignored per metric. Rows with one valid metric
still contribute to that metric; rows with no valid metrics are dropped.
"""
import csv
import itertools
import math
import statistics
import sys
from collections import defaultdict

path = sys.argv[1] if len(sys.argv) > 1 else "results-raw.csv"

METRICS = ("write_mibps", "read_mibps")
BOOLS = ["direct_read", "direct_write", "kwb_cache", "keep_cache"]
PARAMS = [
    "read_ahead",
    "prefetch",
    "write_coalesce",
    "write_inflight",
    "max_pages",
    "read_threads",
]
REQUIRED_COLUMNS = [
    "phase", "param", "label", *BOOLS, *PARAMS, "rep",
    "write_mibps", "read_mibps",
]

def warn(message):
    print(f"warning: {message}", file=sys.stderr)

def parse_metric(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed

def metric_value(row, metric):
    return row.get(f"_{metric}")

rows = []
with open(path) as fh:
    reader = csv.DictReader(fh)
    missing = [col for col in REQUIRED_COLUMNS if col not in (reader.fieldnames or [])]
    if missing:
        print(f"missing required column(s): {', '.join(missing)}", file=sys.stderr)
        sys.exit(2)
    dropped = 0
    partial = 0
    invalid_metric_counts = {metric: 0 for metric in METRICS}
    for r in reader:
        valid_metric_count = 0
        for metric in METRICS:
            value = parse_metric(r.get(metric))
            r[f"_{metric}"] = value
            if value is None:
                invalid_metric_counts[metric] += 1
            else:
                valid_metric_count += 1
        if valid_metric_count == 0:
            dropped += 1
            continue
        if valid_metric_count < len(METRICS):
            partial += 1
        rows.append(r)
    if dropped:
        warn(f"dropped {dropped} row(s) with no valid metrics")
    if partial:
        details = ", ".join(
            f"{metric}={count}" for metric, count in invalid_metric_counts.items() if count
        )
        warn(
            f"kept {partial} partial row(s); invalid metric values are ignored per metric"
            f" ({details})"
        )

if not rows:
    print("no rows with valid metrics")
    sys.exit(1)

def median_by_config(rows, keyfields, metric):
    """Median metric grouped by the tuple of keyfields."""
    groups = defaultdict(list)
    for r in rows:
        value = metric_value(r, metric)
        if value is None:
            continue
        key = tuple(r[k] for k in keyfields)
        groups[key].append(value)
    return {k: statistics.median(v) for k, v in groups.items()}

def boolean_effects(cfg_med):
    """Per-bool main effect (on-mean minus off-mean) in BOOLS order."""
    effects = []
    for idx, b in enumerate(BOOLS):
        on_vals = [v for k, v in cfg_med.items() if k[idx] == "1"]
        off_vals = [v for k, v in cfg_med.items() if k[idx] == "0"]
        if on_vals and off_vals:
            effects.append((b, statistics.mean(on_vals) - statistics.mean(off_vals),
                            statistics.mean(on_vals), statistics.mean(off_vals)))
    return effects

# ---------- FACTORIAL ----------
fact = [r for r in rows if r["phase"] == "factorial"]
if fact:
    expected = set(itertools.product(("0", "1"), repeat=len(BOOLS)))
    seen = {
        tuple(r[b] for b in BOOLS)
        for r in fact
        if all(r[b] in ("0", "1") for b in BOOLS)
    }
    missing = sorted(expected - seen)
    if missing:
        preview = ", ".join("".join(bits) for bits in missing[:8])
        suffix = "..." if len(missing) > 8 else ""
        warn(f"factorial phase has {len(seen)}/16 boolean configs; missing {preview}{suffix}")
print("=" * 64)
print("FACTORIAL — boolean main effects (median MiB/s: ON minus OFF)")
print("=" * 64)
factorial_effects = {"READ": [], "WRITE": []}
for metric, label in (("read_mibps", "READ"), ("write_mibps", "WRITE")):
    print(f"\n[{label}]")
    # median per full boolean config first (collapse reps)
    cfg_med = median_by_config(fact, BOOLS, metric)
    if not cfg_med:
        print("  no factorial rows; skipping")
        continue
    effects = boolean_effects(cfg_med)
    factorial_effects[label] = effects
    computed = {e[0] for e in effects}
    for b in BOOLS:
        if b not in computed:
            warn(f"cannot compute {label} effect for {b}: need both on and off configs")
    if effects:
        ranked_effects = sorted(effects, key=lambda x: abs(x[1]), reverse=True)
        for rank, (b, eff, on, off) in enumerate(ranked_effects, 1):
            sign = "+" if eff >= 0 else ""
            print(f"  {rank}. {b:<22} {sign}{eff:8.1f}   (on={on:7.1f} off={off:7.1f})")
    else:
        print("  no boolean effects could be computed from the available rows")
    # best / worst combos
    best = max(cfg_med.items(), key=lambda kv: kv[1])
    worst = min(cfg_med.items(), key=lambda kv: kv[1])
    def fmt(k):
        return ",".join(f"{n}={v}" for n, v in zip(BOOLS, k))
    print(f"  best : {best[1]:7.1f}  [{fmt(best[0])}]")
    print(f"  worst: {worst[1]:7.1f}  [{fmt(worst[0])}]")

# ---------- OFAT ----------
ofat = [r for r in rows if r["phase"] == "ofat"]
if ofat:
    seen_params = {r["param"] for r in ofat}
    missing_params = sorted(set(PARAMS) - seen_params)
    if missing_params:
        warn(f"ofat phase is missing parameter sweep(s): {', '.join(missing_params)}")
print("\n" + "=" * 64)
print("OFAT — numeric param sensitivity (median MiB/s per level)")
print("=" * 64)
swing_rank = {"READ": [], "WRITE": []}
for metric, label in (("read_mibps", "READ"), ("write_mibps", "WRITE")):
    print(f"\n[{label}]")
    if not ofat:
        print("  no ofat rows; skipping")
        continue
    for param in PARAMS:
        sub = [r for r in ofat if r["param"] == param]
        if not sub:
            continue
        # group by the numeric column value
        levels = defaultdict(list)
        for r in sub:
            value = metric_value(r, metric)
            if value is None:
                continue
            try:
                levels[int(r[param])].append(value)
            except (TypeError, ValueError):
                warn(f"skipping non-numeric {param} level in row label={r.get('label', '')!r}")
        if not levels:
            warn(f"no usable levels for {param} in {label}")
            continue
        curve = sorted((lvl, statistics.median(v)) for lvl, v in levels.items())
        vals = [v for _, v in curve]
        swing = max(vals) - min(vals)
        best_lvl = max(curve, key=lambda x: x[1])
        swing_rank[label].append((param, swing, best_lvl))
        curve_str = "  ".join(f"{lvl}:{v:.0f}" for lvl, v in curve)
        print(f"  {param:<16} swing={swing:7.1f}  best={best_lvl[0]}({best_lvl[1]:.0f})")
        print(f"      {curve_str}")

print("\n" + "=" * 64)
print("PARAMETER RANK ORDERING (by throughput swing/effect)")
print("=" * 64)
for label in ("READ", "WRITE"):
    print(f"\n[{label}] — most to least impactful")
    # combine: boolean effects (recompute abs) + numeric swings
    combined = [(b, abs(eff), "bool") for b, eff, _on, _off in factorial_effects[label]]
    for param, swing, _ in swing_rank[label]:
        combined.append((param, swing, "numeric"))
    combined.sort(key=lambda x: x[1], reverse=True)
    if not combined:
        print("  no comparable factorial or ofat effects in this input")
        continue
    for rank, (name, impact, kind) in enumerate(combined, 1):
        print(f"  {rank:2}. {name:<18} |Δ|={impact:8.1f} MiB/s   ({kind})")
