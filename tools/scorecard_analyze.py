#!/usr/bin/env python3
"""Summarize, render and verify a vbaurfs scorecard run directory.

usage:
  scorecard_analyze.py RUN_DIR            print scorecard.md (re-rendered from results.json)
  scorecard_analyze.py --render RUN_DIR   rewrite cells.csv and scorecard.md from results.json
  scorecard_analyze.py --verify RUN_DIR   re-derive every trial number from the raw files
                                          (fio JSON, latency arrays, /proc samples, metrics
                                          dumps), rebuild cells.csv and scorecard.md, and exit 1
                                          on any mismatch

tools/scorecard.py imports this module, so the published numbers and the
verifier share one derivation.
"""
import argparse
import json
import math
import pathlib
import statistics
import sys

MIB = 1 << 20
GIB = 1 << 30
SCHEMA = "vbaurfs-scorecard/1"


def percentile(values, probability):
    """Nearest-rank percentile of a non-empty sequence."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(probability * len(ordered)) - 1)]


def cpu_seconds(before, after, clk_tck):
    """CPU seconds consumed between two /proc sample lists.

    Each sample is {"pid", "start", "ticks", ...}; (pid, start) identifies a
    process instance. A process present only in `after` contributes all of its
    ticks (it started during the window)."""
    if before is None or after is None:
        return None
    if not before and not after:
        return None
    base = {(row["pid"], row["start"]): row["ticks"] for row in before}
    total = 0
    for row in after:
        total += row["ticks"] - base.get((row["pid"], row["start"]), 0)
    return total / clk_tck


def peak_rss(samples):
    """Sum of VmHWM over the sampled processes, in bytes."""
    if not samples:
        return None
    values = [row["hwm"] for row in samples if row.get("hwm") is not None]
    return sum(values) if values else None


def parse_metrics_file(path):
    """Return {opcode: requests} from a vbaurfs metrics CSV dump."""
    counts = {}
    with open(path, "r", encoding="ascii", errors="replace") as stream:
        for line in stream:
            parts = line.strip().split(",")
            if len(parts) != 6 or parts[0] != "counter":
                continue
            name = parts[1]
            if name.startswith("client.rpc.") and name.endswith(".requests"):
                counts[name[len("client.rpc."):-len(".requests")]] = int(parts[3])
    return counts


def derive_phases(phases):
    """Per-phase op count, ops/s and nearest-rank latency percentiles; 'order'
    keeps the execution order because results.json is written with sorted keys."""
    result = {"order": [phase["name"] for phase in phases]}
    for phase in phases:
        values = phase.get("latencies_ns") or []
        elapsed = phase["end_ns"] - phase["start_ns"]
        row = {"ops": len(values), "elapsed_ns": elapsed,
               "ops_per_s": (len(values) * 1e9 / elapsed) if elapsed > 0 else None}
        for label, probability in (("p50_ns", 0.50), ("p95_ns", 0.95), ("p99_ns", 0.99)):
            row[label] = percentile(values, probability) if values else None
        result[phase["name"]] = row
    return result


def derive_trial(trial, run_dir):
    """Re-derive every published number of one trial from its raw inputs."""
    run_dir = pathlib.Path(run_dir)
    raw = trial["raw"]
    measure = trial["measure"]
    out = {}
    with open(run_dir / raw["file"], "r", encoding="ascii") as stream:
        text = stream.read()
    # fio can print warnings ahead of its JSON document; parse from the first brace.
    data = json.loads(text[text.find("{"):])
    if raw["kind"] == "fio":
        jobs = data["jobs"]
        if len(jobs) != 1:
            raise ValueError("fio output must be group-reported: %d jobs" % len(jobs))
        operation = jobs[0][raw["direction"]]
        elapsed_ns = operation["runtime"] * 1000000
        ops = operation["total_ios"]
        units = operation["io_bytes"] if measure == "bytes" else ops
        pct = operation["clat_ns"]["percentile"]
        out["p50_ns"] = pct["50.000000"]
        out["p95_ns"] = pct["95.000000"]
        out["p99_ns"] = pct["99.000000"]
        out["latency_source"] = "fio clat"
        wall_ns = raw["process_wall_ns"]
    else:
        elapsed_ns = data["end_ns"] - data["start_ns"]
        ops = data["ops"]
        units = data["units"]
        latencies = data.get("latencies_ns")
        phases = data.get("phases") or []
        if latencies is None:
            latencies = [value for phase in phases for value in phase.get("latencies_ns", [])]
        if phases:
            out["phases"] = derive_phases(phases)
        wall_ns = elapsed_ns
        if latencies:
            out["p50_ns"] = percentile(latencies, 0.50)
            out["p95_ns"] = percentile(latencies, 0.95)
            out["p99_ns"] = percentile(latencies, 0.99)
            out["latency_source"] = data.get("latency_scope", "per-op")
        else:
            out["p50_ns"] = out["p95_ns"] = out["p99_ns"] = None
            out["latency_source"] = None
    out["elapsed_ns"] = elapsed_ns
    out["wall_ns"] = wall_ns
    out["ops"] = ops
    out["units"] = units
    seconds = elapsed_ns / 1e9
    if seconds <= 0:
        raise ValueError("non-positive elapsed time")
    out["rate"] = (units / MIB) / seconds if measure == "bytes" else units / seconds
    samples = trial.get("cpu_samples") or {}
    before = samples.get("before") or {}
    after = samples.get("after") or {}
    out["cpu_client_s"] = cpu_seconds(before.get("client"), after.get("client"), trial["clk_tck"])
    out["cpu_server_s"] = cpu_seconds(before.get("server"), after.get("server"), trial["server_clk_tck"])
    out["cpu_relay_s"] = cpu_seconds(before.get("relay"), after.get("relay"), trial["clk_tck"])
    scale = (units / GIB) if measure == "bytes" else (units / 1000.0)
    for side in ("client", "server"):
        value = out["cpu_%s_s" % side]
        out["cpu_%s_per_unit" % side] = (value / scale) if (value is not None and scale > 0) else None
    if out["cpu_client_s"] is not None and out["cpu_server_s"] is not None and scale > 0:
        out["cpu_total_per_unit"] = (out["cpu_client_s"] + out["cpu_server_s"]) / scale
    else:
        out["cpu_total_per_unit"] = None
    out["peak_rss_client"] = peak_rss(after.get("client"))
    out["peak_rss_server"] = peak_rss(after.get("server"))
    if trial.get("metrics_file"):
        counts = parse_metrics_file(run_dir / trial["metrics_file"])
        base = {}
        if trial.get("metrics_baseline_file"):
            base = parse_metrics_file(run_dir / trial["metrics_baseline_file"])
        net = {name: counts.get(name, 0) - base.get(name, 0) for name in set(counts) | set(base)}
        net = {name: value for name, value in net.items() if value != 0}
        total = sum(net.values())
        out["rpc_counts"] = dict(sorted(net.items()))
        out["rpc_total"] = total
        out["rpc_per_op"] = (total / ops) if ops else None
    return out


def fmt(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return "%.6g" % value
    return str(value)


def _median(values):
    values = [value for value in values if value is not None]
    return statistics.median(values) if values else None


def _max(values):
    values = [value for value in values if value is not None]
    return max(values) if values else None


CSV_COLUMNS = [
    "arm", "cell", "unit", "n", "rate_median", "rate_min", "rate_max",
    "p50_us", "p95_us", "p99_us", "latency_source", "wall_s", "ops",
    "cpu_unit", "cpu_client_s", "cpu_server_s", "cpu_relay_s",
    "cpu_client_per_unit", "cpu_server_per_unit", "cpu_total_per_unit",
    "peak_rss_client_mib", "peak_rss_server_mib",
    "rpc_per_op", "rpc_detail", "rpc_instrumented_n", "errors",
]


def build_cells(results):
    """One row per arm x cell: medians over measured, uninstrumented, ok trials."""
    rows = []
    cell_meta = {cell["name"]: cell for cell in results["cells"]}
    for arm in results["arms"]:
        for cell_name in results["cell_order"]:
            cell = cell_meta[cell_name]
            trials = [t for t in results["trials"]
                      if t["arm"] == arm["name"] and t["cell"] == cell_name]
            if not trials:
                continue
            timing = [t["derived"] for t in trials
                      if t["measured"] and not t["instrumented"] and t["status"] == "ok"]
            diag = [t["derived"] for t in trials if t["instrumented"] and t["status"] == "ok"]
            errors = sum(1 for t in trials if t["status"] != "ok" and (t["measured"] or t["instrumented"]))
            rates = [d["rate"] for d in timing]
            row = {
                "arm": arm["name"], "cell": cell_name, "unit": cell["rate_unit"],
                "n": len(timing),
                "rate_median": _median(rates),
                "rate_min": min(rates) if rates else None,
                "rate_max": max(rates) if rates else None,
                "p50_us": _scale(_median([d["p50_ns"] for d in timing]), 1e-3),
                "p95_us": _scale(_median([d["p95_ns"] for d in timing]), 1e-3),
                "p99_us": _scale(_median([d["p99_ns"] for d in timing]), 1e-3),
                "latency_source": timing[0]["latency_source"] if timing else None,
                "wall_s": _scale(_median([d["wall_ns"] for d in timing]), 1e-9),
                "ops": _median([d["ops"] for d in timing]),
                "cpu_unit": "s/GiB" if cell["measure"] == "bytes" else "s/kop",
                "cpu_client_s": _median([d["cpu_client_s"] for d in timing]),
                "cpu_server_s": _median([d["cpu_server_s"] for d in timing]),
                "cpu_relay_s": _median([d["cpu_relay_s"] for d in timing]),
                "cpu_client_per_unit": _median([d["cpu_client_per_unit"] for d in timing]),
                "cpu_server_per_unit": _median([d["cpu_server_per_unit"] for d in timing]),
                "cpu_total_per_unit": _median([d["cpu_total_per_unit"] for d in timing]),
                "peak_rss_client_mib": _scale(_max([d["peak_rss_client"] for d in timing]), 1.0 / MIB),
                "peak_rss_server_mib": _scale(_max([d["peak_rss_server"] for d in timing]), 1.0 / MIB),
                "rpc_per_op": _median([d.get("rpc_per_op") for d in diag]),
                "rpc_detail": _rpc_detail(diag),
                "rpc_instrumented_n": len(diag),
                "errors": errors,
            }
            rows.append(row)
            rows.extend(_phase_rows(arm["name"], cell_name, timing))
    return rows


def _phase_rows(arm_name, cell_name, timing):
    """Extra rows (cell 'NAME/PHASE') for python cells that time phases separately."""
    names = []
    for derived in timing:
        for name in derived.get("phases", {}).get("order", []):
            if name not in names:
                names.append(name)
    rows = []
    for name in names:
        phases = [d["phases"][name] for d in timing if name in d.get("phases", {})]
        # A phase timed as one span (open, fsync, close, tar extract, syncfs) has
        # one sample per trial: publish its duration only, not a fake ops/s rate.
        whole = all(p["ops"] <= 1 for p in phases)
        rates = [] if whole else [p["ops_per_s"] for p in phases if p["ops_per_s"] is not None]
        row = {column: None for column in CSV_COLUMNS}
        row.update({
            "arm": arm_name, "cell": "%s/%s" % (cell_name, name), "unit": "span" if whole else "ops/s",
            "n": len(phases), "rate_median": _median(rates),
            "rate_min": min(rates) if rates else None, "rate_max": max(rates) if rates else None,
            "latency_source": "whole phase (wall_s only)" if whole else "per-op phase",
            "wall_s": _scale(_median([p["elapsed_ns"] for p in phases]), 1e-9),
            "ops": _median([p["ops"] for p in phases]),
        })
        if not whole:
            row.update({
                "p50_us": _scale(_median([p["p50_ns"] for p in phases]), 1e-3),
                "p95_us": _scale(_median([p["p95_ns"] for p in phases]), 1e-3),
                "p99_us": _scale(_median([p["p99_ns"] for p in phases]), 1e-3),
            })
        row.update({"rpc_instrumented_n": 0, "errors": 0})
        rows.append(row)
    return rows


def _scale(value, factor):
    return None if value is None else value * factor


def _rpc_detail(diag):
    """Per-op request counts of the busiest opcodes (median over instrumented trials)."""
    if not diag:
        return None
    names = set()
    for row in diag:
        names.update(row.get("rpc_counts", {}))
    per_op = {}
    for name in names:
        values = [row["rpc_counts"].get(name, 0) / row["ops"] for row in diag if row["ops"]]
        if values:
            per_op[name] = statistics.median(values)
    top = sorted(per_op.items(), key=lambda item: (-item[1], item[0]))[:5]
    return ";".join("%s=%s" % (name, fmt(value)) for name, value in top if value > 0) or None


def render_csv(rows):
    lines = [",".join(CSV_COLUMNS)]
    for row in rows:
        lines.append(",".join(fmt(row[column]) for column in CSV_COLUMNS))
    return "\n".join(lines) + "\n"


def _table(header, body):
    lines = ["| " + " | ".join(header) + " |",
             "|" + "|".join("---" for unused in header) + "|"]
    for row in body:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def render_md(results, rows):
    config = results["config"]
    env = results["environment"]
    out = ["# vbaurfs scorecard", ""]
    out.append("- mode: %s; profile: %s; measured rounds: %s; warmup rounds: %s; diagnostic: %s" %
               (config["mode"], config["profile"], config["rounds"], config["warmup"],
                "yes" if config["diagnostic"] else "no"))
    out.append("- started: %s; finished: %s" % (results.get("started_utc"), results.get("finished_utc")))
    out.append("- client host: %s (kernel %s); server host: %s (kernel %s)" %
               (env["client"]["hostname"], env["client"]["kernel"],
                env["server"]["hostname"], env["server"]["kernel"]))
    out.append("- export: %s (fs %s); local arm dir fs: %s" %
               (config["export_root"], env["server"].get("export_fs"), env["client"].get("local_fs")))
    out.append("- cold server cache: %s; added RTT arms (ms): %s" %
               ("on" if config["cold_server_cache"] else "off",
                ",".join(fmt(value) for value in config["added_rtt_ms"]) or "none"))
    out.append("- binaries: client %s, server %s" %
               (results["binaries"].get("client", "")[:16], results["binaries"].get("server", "")[:16]))
    for skipped in results.get("skipped_arms", []):
        out.append("- skipped arm %s: %s" % (skipped["arm"], skipped["reason"]))
    out.append("")
    calib = results.get("relay_calibration") or []
    if calib:
        out.append("## Relay calibration")
        out.append("")
        body = []
        for row in calib:
            body.append([fmt(row["configured_rtt_ms"]), fmt(row["direct_rtt_us_median"]),
                         fmt(row["relay_rtt_us_median"]), fmt(row["added_rtt_us_median"]),
                         fmt(row.get("direct_mib_per_s")), fmt(row.get("relay_mib_per_s"))])
        out += _table(["configured RTT ms", "direct RTT us", "via relay RTT us", "added us",
                       "direct sink MiB/s", "via relay sink MiB/s"], body)
        out.append("")
    arms = [arm["name"] for arm in results["arms"]]
    by_key = {(row["arm"], row["cell"]): row for row in rows}
    out.append("## Rate matrix (median of measured rounds; ratio is vs %s)" % (arms[0] if arms else "-"))
    out.append("")
    header = ["cell", "unit"]
    for arm in arms:
        header.append(arm)
        if arm != arms[0]:
            header.append("x " + arms[0])
    body = []
    for cell in results["cell_order"]:
        first = by_key.get((arms[0], cell)) if arms else None
        unit = next((by_key[(arm, cell)]["unit"] for arm in arms if (arm, cell) in by_key), "")
        line = [cell, unit]
        for arm in arms:
            row = by_key.get((arm, cell))
            line.append(fmt(row["rate_median"]) if row else "")
            if arm != arms[0]:
                if row and first and row["rate_median"] and first["rate_median"]:
                    line.append("%.2f" % (row["rate_median"] / first["rate_median"]))
                else:
                    line.append("")
        body.append(line)
    out += _table(header, body)
    out.append("")
    out.append("## Detail")
    out.append("")
    body = []
    for row in rows:
        body.append([row["cell"], row["arm"], fmt(row["n"]), fmt(row["rate_median"]),
                     "%s-%s" % (fmt(row["rate_min"]), fmt(row["rate_max"])),
                     fmt(row["p50_us"]), fmt(row["p95_us"]), fmt(row["p99_us"]), fmt(row["wall_s"]),
                     fmt(row["cpu_client_per_unit"]), fmt(row["cpu_server_per_unit"]),
                     fmt(row["cpu_unit"]), fmt(row["peak_rss_client_mib"]), fmt(row["peak_rss_server_mib"]),
                     fmt(row["rpc_per_op"]), fmt(row["errors"])])
    out += _table(["cell", "arm", "n", "rate", "min-max", "p50 us", "p95 us", "p99 us", "wall s",
                   "cpu cli/unit", "cpu srv/unit", "cpu unit", "rss cli MiB", "rss srv MiB",
                   "rpc/op*", "err"], body)
    out.append("")
    out.append("`*` rpc/op comes only from the instrumented --diagnostic round "
               "(VBAURFS_METRICS=1, one fresh mount per cell, net of a mount+unmount-only baseline); "
               "timing rounds run uninstrumented. Column meanings: tools/scorecard.md.")
    detail_rows = [row for row in rows if row["rpc_detail"]]
    if detail_rows:
        out.append("")
        out.append("## RPCs per op by opcode (instrumented round)")
        out.append("")
        out += _table(["cell", "arm", "rpc/op", "top opcodes per op"],
                      [[row["cell"], row["arm"], fmt(row["rpc_per_op"]), row["rpc_detail"]]
                       for row in detail_rows])
    evictions = [t for t in results["trials"] if t.get("eviction")]
    if evictions:
        resident = sum(t["eviction"]["resident_after"] for t in evictions)
        pages = sum(t["eviction"]["pages"] for t in evictions)
        kinds = sorted({str(t["eviction"].get("fs")) for t in evictions})
        out.append("")
        out.append("Cold-cache eviction: %d trials on %s; resident pages after POSIX_FADV_DONTNEED: %d of %d%s" %
                   (len(evictions), ",".join(kinds), resident, pages,
                    " (tmpfs cannot drop pages; use a disk export for a real cold arm)."
                    if resident or "tmpfs" in kinds else "."))
    errors = [t for t in results["trials"] if t["status"] != "ok"]
    if errors:
        out.append("")
        out.append("## Errors")
        out.append("")
        for trial in errors:
            out.append("- %s: %s" % (trial["id"], trial.get("error", "")[:300]))
    out.append("")
    text = "\n".join(out)
    return text.encode("ascii", "replace").decode("ascii")


def load(run_dir):
    with open(pathlib.Path(run_dir) / "results.json", "r", encoding="ascii") as stream:
        results = json.load(stream)
    if results.get("schema") != SCHEMA:
        raise ValueError("unexpected schema %r" % results.get("schema"))
    return results


def render(results):
    rows = build_cells(results)
    return render_csv(rows), render_md(results, rows)


def _same(left, right):
    if isinstance(left, float) or isinstance(right, float):
        if left is None or right is None:
            return left is right
        return left == right or abs(left - right) <= 1e-12 * max(abs(left), abs(right))
    return left == right


def verify(run_dir):
    run_dir = pathlib.Path(run_dir)
    results = load(run_dir)
    problems = []
    checked = 0
    for trial in results["trials"]:
        if trial["status"] != "ok":
            continue
        derived = derive_trial(trial, run_dir)
        stored = trial["derived"]
        for key in sorted(set(derived) | set(stored)):
            if not _same(derived.get(key), stored.get(key)):
                problems.append("%s: %s stored=%r derived=%r" %
                                (trial["id"], key, stored.get(key), derived.get(key)))
        checked += 1
    csv_text, md_text = render(results)
    for name, text in (("cells.csv", csv_text), ("scorecard.md", md_text)):
        path = run_dir / name
        if not path.exists():
            problems.append("%s missing" % name)
        elif path.read_text(encoding="ascii") != text:
            problems.append("%s differs from re-render of results.json" % name)
    for path in (run_dir / "results.json", run_dir / "cells.csv", run_dir / "scorecard.md"):
        if path.exists():
            try:
                path.read_bytes().decode("ascii")
            except UnicodeDecodeError:
                problems.append("%s is not ASCII" % path.name)
    return checked, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--verify", action="store_true")
    group.add_argument("--render", action="store_true")
    parser.add_argument("run_dir")
    args = parser.parse_args(argv)
    if args.verify:
        checked, problems = verify(args.run_dir)
        for problem in problems:
            print("MISMATCH " + problem)
        if problems:
            print("VERIFY_FAIL trials=%d problems=%d" % (checked, len(problems)))
            return 1
        print("VERIFY_OK trials=%d cells.csv and scorecard.md re-derived identically" % checked)
        return 0
    results = load(args.run_dir)
    csv_text, md_text = render(results)
    if args.render:
        run_dir = pathlib.Path(args.run_dir)
        (run_dir / "cells.csv").write_text(csv_text, encoding="ascii")
        (run_dir / "scorecard.md").write_text(md_text, encoding="ascii")
    sys.stdout.write(md_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
