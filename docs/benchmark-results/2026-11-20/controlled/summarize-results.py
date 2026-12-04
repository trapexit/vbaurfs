#!/usr/bin/env python3
"""Validate and summarize the controlled network-filesystem benchmark receipts."""

import argparse
import csv
import json
import os
import statistics
from collections import defaultdict

GIB = 1024 ** 3
EXPECTED_JOBS = {"multi-read-1m-x4": 4, "multi-write-1m-x4": 4}


def direction_for(workload):
    if workload.startswith(("write-", "multi-write-")):
        return "write"
    return "read"


def expected_bytes(workload):
    if workload.startswith("randread-"):
        return 10000 * 4096
    if workload == "write-fsync-1m":
        return GIB
    return 2 * GIB


def median(values):
    return statistics.median(values)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("receipts", help="remote receipts directory copied locally")
    parser.add_argument("output", help="output directory for validated CSV and tables")
    args = parser.parse_args()
    os.makedirs(args.output, exist_ok=True)

    trials = []
    metadata_trials = []
    with open(os.path.join(args.receipts, "trial-order.jsonl"), encoding="utf-8") as handle:
        order = [json.loads(line) for line in handle if line.strip()]

    seen_outputs = set()
    for trial in order:
        assert 0 <= int(trial["rep"]) <= 5, trial
        if trial["rep"] == 0:
            continue
        assert trial["output"] not in seen_outputs, trial["output"]
        seen_outputs.add(trial["output"])
        marker = "/receipts/"
        assert marker in trial["output"], trial["output"]
        relative = trial["output"].split(marker, 1)[1]
        local_path = os.path.join(args.receipts, relative)
        assert os.path.isfile(local_path), local_path
        wall_seconds = (int(trial["end_epoch_ns"]) - int(trial["start_epoch_ns"])) / 1e9
        assert wall_seconds > 0, trial
        row_base = {
            "arm": trial["arm"], "workload": trial["workload"], "rep": trial["rep"],
            "wall_seconds": wall_seconds, "receipt": relative,
        }
        if "/fio/" in trial["output"]:
            with open(local_path, encoding="utf-8") as handle:
                document = json.load(handle)
            jobs = document["jobs"]
            expected_jobs = EXPECTED_JOBS.get(trial["workload"], 1)
            assert len(jobs) == expected_jobs, (trial, len(jobs), expected_jobs)
            assert all(job["error"] == 0 for job in jobs), trial
            direction = direction_for(trial["workload"])
            byte_count = sum(int(job[direction]["io_bytes"]) for job in jobs)
            io_count = sum(int(job[direction]["total_ios"]) for job in jobs)
            assert byte_count == expected_bytes(trial["workload"]), (trial, byte_count)
            trials.append({
                **row_base, "bytes": byte_count, "operations": io_count,
                "mib_per_second": byte_count / 1048576 / wall_seconds,
                "operations_per_second": io_count / wall_seconds,
                "client_user_cpu_percent": statistics.mean(float(job["usr_cpu"]) for job in jobs),
                "client_system_cpu_percent": statistics.mean(float(job["sys_cpu"]) for job in jobs),
            })
        elif "/metadata/" in trial["output"]:
            with open(local_path, encoding="utf-8") as handle:
                document = json.load(handle)
            assert document["status"] == "ok", trial
            assert document["files"] == 2000 and document["directories"] == 40, trial
            assert document["payloads_verified"] == document["files"], trial
            for workload in document["workloads"]:
                metadata_trials.append({
                    **row_base,
                    "workload": workload["workload"],
                    "wall_seconds": workload["seconds"],
                    "bytes": workload["bytes"],
                    "operations": workload["operations"],
                    "mib_per_second": workload["mib_per_second"],
                    "operations_per_second": workload["operations_per_second"],
                    "mean_latency_us": workload["mean_latency_us"],
                    "median_latency_us": workload["median_latency_us"],
                    "p95_latency_us": workload["p95_latency_us"],
                })
        else:
            raise AssertionError(trial)

    main_arms = {"vb", "ssh373", "ssh377", "ssh377x4", "local"}
    expected_keys = {(arm, rep) for arm in main_arms for rep in range(1, 6)}
    actual_keys = {(row["arm"], row["rep"]) for row in trials}
    assert actual_keys == expected_keys, (expected_keys - actual_keys, actual_keys - expected_keys)
    counts = defaultdict(int)
    for row in trials:
        counts[(row["arm"], row["workload"])] += 1
    assert len(counts) == 5 * 8 and set(counts.values()) == {5}, counts
    metadata_arms = main_arms | {"vb-uncached", "ssh377-uncached"}
    metadata_counts = defaultdict(int)
    for row in metadata_trials:
        metadata_counts[(row["arm"], row["workload"])] += 1
    assert len(metadata_counts) == 7 * 9 and set(metadata_counts.values()) == {5}, metadata_counts

    all_rows = trials + metadata_trials
    fieldnames = [
        "arm", "workload", "rep", "wall_seconds", "bytes", "operations",
        "mib_per_second", "operations_per_second", "mean_latency_us",
        "median_latency_us", "p95_latency_us", "client_user_cpu_percent",
        "client_system_cpu_percent", "receipt",
    ]
    with open(os.path.join(args.output, "trial-results.csv"), "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_rows)

    grouped = defaultdict(list)
    for row in all_rows:
        grouped[(row["arm"], row["workload"])].append(row)
    summaries = {}
    for key, rows in grouped.items():
        rate_key = "operations_per_second" if key in metadata_counts or key[1].startswith("randread-") else "mib_per_second"
        rates = [row[rate_key] for row in rows]
        numeric_rates = [float(value) for value in rates]
        summaries[key] = {
            "trials": len(rows),
            "rate": median(numeric_rates),
            "rate_min": min(numeric_rates),
            "rate_max": max(numeric_rates),
            "wall_seconds": median(row["wall_seconds"] for row in rows),
            "wall_seconds_min": min(row["wall_seconds"] for row in rows),
            "wall_seconds_max": max(row["wall_seconds"] for row in rows),
        }
        if key[0] in main_arms and key[1] not in {w for a, w in metadata_counts}:
            summaries[key]["client_user_cpu_percent"] = median(row["client_user_cpu_percent"] for row in rows)
            summaries[key]["client_system_cpu_percent"] = median(row["client_system_cpu_percent"] for row in rows)

    arm_order = ["local", "vb", "ssh373", "ssh377", "ssh377x4", "vb-uncached", "ssh377-uncached"]
    throughput_workloads = [
        "write-buffered-1m", "read-buffered-1m", "read-direct-1m", "write-fsync-1m",
        "multi-read-1m-x4", "multi-write-1m-x4",
    ]
    metadata_workloads = [
        "mkdir", "create_write_close", "stat", "open_read_close", "chmod",
        "rename", "readdir", "unlink", "rmdir",
    ]

    def md_table(workloads, arms, unit):
        lines = [
            "| Workload | " + " | ".join(arms) + " |",
            "|---|" + "---:|" * len(arms),
        ]
        for workload in workloads:
            cells = []
            for arm in arms:
                summary = summaries[(arm, workload)]
                cells.append(f"{summary['rate']:.1f} ({summary['rate_min']:.1f}-{summary['rate_max']:.1f})")
            lines.append(f"| `{workload}` | " + " | ".join(cells) + " |")
        return "\n".join(lines) + f"\n\nValues are median {unit}; parentheses contain the minimum-maximum across five trials.\n"

    with open(os.path.join(args.output, "summary.json"), "w", encoding="utf-8") as handle:
        json.dump({f"{arm}/{workload}": value for (arm, workload), value in summaries.items()}, handle, indent=2, sort_keys=True)
        handle.write("\n")
    with open(os.path.join(args.output, "tables.md"), "w", encoding="utf-8") as handle:
        handle.write("## Throughput\n\n")
        handle.write(md_table(throughput_workloads, arm_order[:5], "MiB/s"))
        handle.write("\n## Random-read IOPS\n\n")
        handle.write(md_table(["randread-4k-qd1", "randread-4k-qd32"], arm_order[:5], "reads/s"))
        handle.write("\n## Metadata operations per second\n\n")
        handle.write(md_table(metadata_workloads, arm_order, "operations/s"))

    print(f"validated {len(trials)} FIO trials, {len(metadata_trials)} metadata phase trials")
    print(f"wrote {args.output}/trial-results.csv, summary.json, tables.md")


if __name__ == "__main__":
    main()
