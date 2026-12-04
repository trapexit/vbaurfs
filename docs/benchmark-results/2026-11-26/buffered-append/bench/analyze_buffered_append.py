#!/usr/bin/env python3
"""Analyze one completed buffered-append run without discarding invalid trials."""
import argparse
import collections
import json
import math
import pathlib
import statistics

MIB = 1024 * 1024


def med(values):
    values = list(values)
    return statistics.median(values) if values else None


def ms(value):
    return None if value is None else value / 1e6


def rate(value):
    return None if value is None else value


def trial_view(row):
    latency = row.get("latency") or {}
    backend = row.get("backend_verification") or {}
    return {
        "rep": row["rep"], "order_position": row["order_position"],
        "open_to_close_ns": row["open_to_close_ns"],
        "write_fsync_close_ns": row["write_fsync_close_ns"],
        "write_ns": row["write_ns"], "fsync_ns": row["fsync_ns"],
        "close_ns": row["close_ns"], "open_ns": row["open_ns"],
        "open_to_close_mib_per_s": row["open_to_close_mib_per_s"],
        "write_fsync_close_mib_per_s": row["write_fsync_close_mib_per_s"],
        "data_mib_per_s": row["data_mib_per_s"],
        "write_p50_ns": latency.get("p50_ns"),
        "write_p95_ns": latency.get("p95_ns"),
        "write_p99_ns": latency.get("p99_ns"),
        "backend_sha256": backend.get("sha256"),
        "backend_order_ok": backend.get("per_writer_order_ok"),
        "integrity_ok": row["integrity_ok"],
        "latency_artifact": row["latency_artifact"],
    }


def pair_analysis(rows, left, right, size, rounds):
    by_key = {(row["arm"], row["rep"]): row for row in rows
              if row["size_mib"] == size and row["measured"]}
    pairs = []
    for rep in range(rounds):
        a = by_key.get((left, rep))
        b = by_key.get((right, rep))
        if a is None or b is None:
            continue
        pairs.append({
            "rep": rep,
            "left": left, "right": right,
            "left_open_to_close_ns": a["open_to_close_ns"],
            "right_open_to_close_ns": b["open_to_close_ns"],
            "right_over_left_open_to_close_rate": (
                b["open_to_close_mib_per_s"] / a["open_to_close_mib_per_s"]),
            "right_over_left_write_rate": b["data_mib_per_s"] / a["data_mib_per_s"],
            "open_to_close_delta_ns": b["open_to_close_ns"] - a["open_to_close_ns"],
            "write_fsync_close_delta_ns": (
                b["write_fsync_close_ns"] - a["write_fsync_close_ns"]),
            "write_p50_delta_ns": b["latency"]["p50_ns"] - a["latency"]["p50_ns"],
            "write_p95_delta_ns": b["latency"]["p95_ns"] - a["latency"]["p95_ns"],
            "write_p99_delta_ns": b["latency"]["p99_ns"] - a["latency"]["p99_ns"],
            "left_order_position": a["order_position"],
            "right_order_position": b["order_position"],
        })
    ratios = [pair["right_over_left_open_to_close_rate"] for pair in pairs]
    gains = [value - 1.0 for value in ratios]
    return {
        "left": left, "right": right, "size_mib": size, "pairs": pairs,
        "pair_count": len(pairs),
        "median_right_over_left_open_to_close_rate": med(ratios),
        "median_paired_open_to_close_gain_fraction": med(gains),
        "pairs_right_faster": sum(value > 1.0 for value in ratios),
        "pairs_gain_at_least_20_percent": sum(value >= 1.20 for value in ratios),
        "median_open_to_close_delta_ns": med(
            pair["open_to_close_delta_ns"] for pair in pairs),
        "median_write_fsync_close_delta_ns": med(
            pair["write_fsync_close_delta_ns"] for pair in pairs),
        "median_write_p50_delta_ns": med(pair["write_p50_delta_ns"] for pair in pairs),
        "median_write_p95_delta_ns": med(pair["write_p95_delta_ns"] for pair in pairs),
        "median_write_p99_delta_ns": med(pair["write_p99_delta_ns"] for pair in pairs),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=pathlib.Path)
    args = parser.parse_args()
    data = json.loads((args.result / "results.json").read_text(encoding="ascii"))
    measured = [row for row in data.get("append_trials", []) if row.get("measured")]
    warmups = [row for row in data.get("append_trials", []) if not row.get("measured")]
    workload = data["append_workload"]
    rounds = workload["rounds"]
    sizes = workload["size_mibs"]
    arms = [row["name"] for row in data["arms"]]
    expected_trials = rounds * len(sizes) * len(arms)
    cell_errors = []
    for size in sizes:
        for arm in arms:
            found = sorted(row["rep"] for row in measured
                           if row["size_mib"] == size and row["arm"] == arm)
            if found != list(range(rounds)):
                cell_errors.append({"size_mib": size, "arm": arm, "reps": found})
    integrity_errors = []
    for row in measured:
        reasons = []
        if not row.get("integrity_ok"):
            reasons.append("integrity_ok=false")
        if row.get("application_errors"):
            reasons.append("application error")
        if not row.get("backend_ok_immediately_after_close"):
            reasons.append("backend hash/order/size failure after one immediate verification")
        if row.get("backend_verification", {}).get("sha256") != row.get("expected_sha256"):
            reasons.append("backend SHA-256 differs from expected")
        if not row.get("backend_verification", {}).get("per_writer_order_ok"):
            reasons.append("backend record order mismatch")
        if reasons:
            integrity_errors.append({"label": row["label"], "reasons": reasons})
    groups = collections.defaultdict(list)
    for row in measured:
        groups[(row["size_mib"], row["arm"])].append(row)
    summaries = []
    lines = ["mode=%s rounds=%d status=%s" % (workload["mode"], rounds, data.get("status")),
             "candidate_client=%s" % data.get("binary_sha256", {}).get("client"),
             "v16_client=%s v16_server=%s" % (data.get("binary_sha256", {}).get("baseline_client"),
                                               data.get("binary_sha256", {}).get("server"))]
    for size in sizes:
        for arm in arms:
            rows = groups.get((size, arm), [])
            if not rows:
                continue
            item = {
                "size_mib": size, "arm": arm, "trials": len(rows),
                "median_open_to_close_mib_per_s": med(
                    row["open_to_close_mib_per_s"] for row in rows),
                "median_write_loop_mib_per_s": med(row["data_mib_per_s"] for row in rows),
                "median_open_to_close_ns": med(row["open_to_close_ns"] for row in rows),
                "median_write_fsync_close_ns": med(row["write_fsync_close_ns"] for row in rows),
                "median_write_ns": med(row["write_ns"] for row in rows),
                "median_fsync_ns": med(row["fsync_ns"] for row in rows if row["fsync_ns"] is not None),
                "median_close_ns": med(row["close_ns"] for row in rows),
                "median_write_p50_ns": med(row["latency"]["p50_ns"] for row in rows),
                "median_write_p95_ns": med(row["latency"]["p95_ns"] for row in rows),
                "median_write_p99_ns": med(row["latency"]["p99_ns"] for row in rows),
                "valid_trials": sum(bool(row["integrity_ok"]) for row in rows),
                "per_trial": [trial_view(row) for row in sorted(rows, key=lambda row: row["rep"])],
            }
            summaries.append(item)
            lines.append(
                "%dMiB %-19s n=%d full=%9.3f MiB/s loop=%9.3f MiB/s "
                "p50=%8.3fms p95=%8.3fms p99=%8.3fms fsync=%s close=%8.3fms valid=%d/%d" % (
                    size, arm, len(rows), item["median_open_to_close_mib_per_s"],
                    item["median_write_loop_mib_per_s"], ms(item["median_write_p50_ns"]),
                    ms(item["median_write_p95_ns"]), ms(item["median_write_p99_ns"]),
                    ("n/a" if item["median_fsync_ns"] is None else "%.3fms" % ms(item["median_fsync_ns"])),
                    ms(item["median_close_ns"]), item["valid_trials"], len(rows)))
    comparisons = []
    pair_specs = [
        ("candidate-off", "candidate-buffered", "primary_same_binary_buffered_over_off"),
        ("v16-strict", "candidate-buffered", "buffered_over_frozen_v16"),
        ("ssh-cached", "candidate-buffered", "buffered_over_default_cached_sshfs"),
        ("ssh-strict", "candidate-buffered", "buffered_over_synchronous_sshfs"),
        ("v16-strict", "ssh-strict", "synchronous_peer_observation"),
    ]
    for size in sizes:
        for left, right, label in pair_specs:
            if left not in arms or right not in arms:
                continue
            item = pair_analysis(measured, left, right, size, rounds)
            item["label"] = label
            if label == "primary_same_binary_buffered_over_off" and workload["mode"] == "fsync-close":
                required = rounds if rounds <= 5 else int(math.ceil(6.0 * rounds / 7.0))
                item["acceptance"] = {
                    "median_paired_full_rate_gain_minimum_fraction": 0.20,
                    "required_pairs_with_at_least_20_percent_gain": required,
                    "median_gain_at_least_20_percent": (
                        item["median_paired_open_to_close_gain_fraction"] is not None and
                        item["median_paired_open_to_close_gain_fraction"] >= 0.20),
                    "pair_count_at_least_20_percent_pass": (
                        item["pairs_gain_at_least_20_percent"] >= required),
                }
                item["acceptance"]["pass"] = (
                    item["pair_count"] == rounds and
                    item["acceptance"]["median_gain_at_least_20_percent"] and
                    item["acceptance"]["pair_count_at_least_20_percent_pass"])
            comparisons.append(item)
            lines.append(
                "paired %dMiB %-43s n=%d median_rate_ratio=%s pairs>1=%d/%d pairs>=1.20=%d/%d" % (
                    size, label, item["pair_count"],
                    ("n/a" if item["median_right_over_left_open_to_close_rate"] is None else
                     "%.6f" % item["median_right_over_left_open_to_close_rate"]),
                    item["pairs_right_faster"], item["pair_count"],
                    item["pairs_gain_at_least_20_percent"], item["pair_count"]))
    primary = [row for row in comparisons
               if row["label"] == "primary_same_binary_buffered_over_off"]
    cleanup_errors = list(data.get("cleanup_errors", []))
    mount_cleanup_errors = []
    for name, row in data.get("mount_cleanup", {}).items():
        if row.get("mountpoint_after") or row.get("unmount_errors"):
            mount_cleanup_errors.append({"mount": name, "receipt": row})
    integrity_pass = (len(measured) == expected_trials and not cell_errors and not integrity_errors)
    cleanup_pass = not cleanup_errors and not mount_cleanup_errors
    performance_pass = None
    if workload["mode"] == "fsync-close":
        performance_pass = bool(primary) and len(primary) == len(sizes) and all(
            row.get("acceptance", {}).get("pass", False) for row in primary)
    option_engagement = data.get("candidate_option_engagement", {}).get("ok", False)
    metrics_off = data.get("metrics_environment", {}).get("metrics_enabled") is False
    complete = (data.get("status") == "COMPLETE" and integrity_pass and cleanup_pass and
                option_engagement and metrics_off)
    summary = {
        "schema_version": 1, "label": data.get("label"),
        "mode": workload["mode"], "rounds": rounds,
        "binary_sha256": data.get("binary_sha256"),
        "binary_roles": data.get("binary_roles"),
        "write_return_contracts": data.get("write_return_contracts"),
        "contract_scope": data.get("contract_scope"),
        "metrics_environment": data.get("metrics_environment"),
        "candidate_option_engagement": data.get("candidate_option_engagement"),
        "expected_measured_trials": expected_trials, "observed_measured_trials": len(measured),
        "warmup_trials_excluded": len(warmups),
        "cell_errors": cell_errors, "integrity_errors": integrity_errors,
        "integrity_pass": integrity_pass,
        "cleanup_errors": cleanup_errors, "mount_cleanup_errors": mount_cleanup_errors,
        "cleanup_pass": cleanup_pass, "option_engagement_pass": option_engagement,
        "metrics_off": metrics_off, "complete_valid_run": complete,
        "performance_pass": performance_pass,
        "performance_rule": (
            "For every size, candidate-buffered/candidate-off median paired open-to-close "
            "rate ratio >=1.20 and at least 6 of 7 pairs (all 5 if only five) individually >=1.20"),
        "peer_comparison_scope": (
            "SSHFS rows are observed endpoint comparisons from this run, not significance tests, "
            "cache-equivalence claims, universal equivalence, or durability claims"),
        "fsync_scope": "fsync is the requested final synchronization boundary, not proof of physical media persistence",
        "summaries": summaries, "comparisons": comparisons,
    }
    lines.append("integrity_pass=%s cleanup_pass=%s options_engaged=%s metrics_off=%s complete_valid_run=%s" %
                 (integrity_pass, cleanup_pass, option_engagement, metrics_off, complete))
    lines.append("performance_pass=%s" % performance_pass)
    (args.result / "analysis.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="ascii")
    (args.result / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="ascii")
    print("\n".join(lines))
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
