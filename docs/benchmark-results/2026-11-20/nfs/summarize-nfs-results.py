#!/usr/bin/env python3
"""Validate and summarize deployment-observation NFS benchmark receipts."""

import argparse
import csv
import json
import os
import statistics
from collections import defaultdict

MIB = 1024 ** 2
SEQUENTIAL_BYTES = 512 * MIB
FSYNC_BYTES = 256 * MIB
RANDOM_BYTES = 2000 * 4096
WORKLOADS = [
    "write-buffered-1m", "read-buffered-1m", "read-direct-1m", "write-fsync-1m",
    "randread-4k-qd1", "randread-4k-qd32", "multi-read-1m-x4", "multi-write-1m-x4",
]
METADATA_WORKLOADS = [
    "mkdir", "create_write_close", "stat", "open_read_close", "chmod",
    "rename", "readdir", "unlink", "rmdir",
]


def expected_bytes(workload):
    if workload.startswith("randread-"):
        return RANDOM_BYTES
    if workload == "write-fsync-1m":
        return FSYNC_BYTES
    return SEQUENTIAL_BYTES


def direction_for(workload):
    return "write" if workload.startswith(("write-", "multi-write-")) else "read"


def summarize(rows, metric):
    rates = [float(row[metric]) for row in rows]
    return {
        "trials": len(rows),
        "rate": statistics.median(rates),
        "rate_min": min(rates),
        "rate_max": max(rates),
        "wall_seconds": statistics.median(row["wall_seconds"] for row in rows),
        "wall_seconds_min": min(row["wall_seconds"] for row in rows),
        "wall_seconds_max": max(row["wall_seconds"] for row in rows),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("receipts")
    parser.add_argument("output")
    args = parser.parse_args()
    os.makedirs(args.output, exist_ok=True)
    with open(os.path.join(args.receipts, "nfs-trial-order.jsonl"), encoding="utf-8") as handle:
        order = [json.loads(line) for line in handle if line.strip()]

    rows = []
    seen = set()
    for trial in order:
        if trial["rep"] == 0:
            continue
        assert trial["output"] not in seen, trial
        seen.add(trial["output"])
        marker = "/receipts/"
        assert marker in trial["output"]
        relative = trial["output"].split(marker, 1)[1]
        local_path = os.path.join(args.receipts, relative)
        assert os.path.isfile(local_path), local_path
        with open(local_path, encoding="utf-8") as handle:
            document = json.load(handle)
        base = {"arm": trial["arm"], "rep": trial["rep"], "receipt": relative}
        if "/nfs-fio/" in trial["output"]:
            workload = trial["workload"]
            assert workload in WORKLOADS, workload
            expect_jobs = 4 if workload.startswith("multi-") else 1
            jobs = document["jobs"]
            assert len(jobs) == expect_jobs, (workload, len(jobs))
            assert all(job["error"] == 0 for job in jobs), workload
            direction = direction_for(workload)
            byte_count = sum(int(job[direction]["io_bytes"]) for job in jobs)
            io_count = sum(int(job[direction]["total_ios"]) for job in jobs)
            assert byte_count == expected_bytes(workload), (workload, byte_count)
            wall_seconds = (int(trial["end_epoch_ns"]) - int(trial["start_epoch_ns"])) / 1e9
            assert wall_seconds > 0
            rows.append({
                **base, "workload": workload, "wall_seconds": wall_seconds,
                "bytes": byte_count, "operations": io_count,
                "mib_per_second": byte_count / MIB / wall_seconds,
                "operations_per_second": io_count / wall_seconds,
            })
        elif "/nfs-metadata/" in trial["output"]:
            assert trial["workload"] == "metadata"
            assert document["status"] == "ok"
            assert document["files"] == 500 and document["directories"] == 20
            assert document["payloads_verified"] == 500
            for workload in document["workloads"]:
                assert workload["workload"] in METADATA_WORKLOADS
                rows.append({
                    **base, "workload": workload["workload"],
                    "wall_seconds": workload["seconds"], "bytes": workload["bytes"],
                    "operations": workload["operations"],
                    "mib_per_second": workload["mib_per_second"],
                    "operations_per_second": workload["operations_per_second"],
                    "mean_latency_us": workload["mean_latency_us"],
                    "median_latency_us": workload["median_latency_us"],
                    "p95_latency_us": workload["p95_latency_us"],
                })
        else:
            raise AssertionError(trial)

    counts = defaultdict(int)
    for row in rows:
        counts[(row["arm"], row["rep"] if row["workload"] not in METADATA_WORKLOADS else row["workload"])] += 1
    for arm in ("nfs3", "nfs4"):
        for rep in range(1, 4):
            assert sum(1 for row in rows if row["arm"] == arm and row["rep"] == rep) == 17, (arm, rep)
        assert sum(1 for row in rows if row["arm"] == arm and row["workload"] in WORKLOADS) == 24
        for workload in WORKLOADS + METADATA_WORKLOADS:
            assert sum(1 for row in rows if row["arm"] == arm and row["workload"] == workload) == 3, (arm, workload)
    assert len(rows) == 2 * 3 * (len(WORKLOADS) + len(METADATA_WORKLOADS)), len(rows)

    fieldnames = [
        "arm", "workload", "rep", "wall_seconds", "bytes", "operations",
        "mib_per_second", "operations_per_second", "mean_latency_us",
        "median_latency_us", "p95_latency_us", "receipt",
    ]
    with open(os.path.join(args.output, "nfs-trial-results.csv"), "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    summaries = {}
    for arm in ("nfs3", "nfs4"):
        for workload in WORKLOADS + METADATA_WORKLOADS:
            subset = [row for row in rows if row["arm"] == arm and row["workload"] == workload]
            metric = "operations_per_second" if workload in METADATA_WORKLOADS or workload.startswith("randread-") else "mib_per_second"
            summaries[(arm, workload)] = summarize(subset, metric)
    with open(os.path.join(args.output, "nfs-summary.json"), "w", encoding="utf-8") as handle:
        json.dump({f"{arm}/{workload}": values for (arm, workload), values in summaries.items()}, handle, indent=2, sort_keys=True)
        handle.write("\n")

    def md_table(workloads, unit):
        lines = ["| Workload | NFSv3 | NFSv4.1 |", "|---|---:|---:|"]
        for workload in workloads:
            cells = []
            for arm in ("nfs3", "nfs4"):
                value = summaries[(arm, workload)]
                cells.append(f"{value['rate']:.1f} ({value['rate_min']:.1f}-{value['rate_max']:.1f})")
            lines.append(f"| `{workload}` | " + " | ".join(cells) + " |")
        return "\n".join(lines) + f"\n\nMedian {unit}; parentheses contain minimum-maximum over three trials.\n"

    with open(os.path.join(args.output, "nfs-tables.md"), "w", encoding="utf-8") as handle:
        for title, workloads, unit in [
            ("Throughput (MiB/s)", ["write-buffered-1m", "read-buffered-1m", "read-direct-1m", "write-fsync-1m", "multi-read-1m-x4", "multi-write-1m-x4"], "MiB/s"),
            ("Random reads (IOPS)", ["randread-4k-qd1", "randread-4k-qd32"], "reads/s"),
            ("Metadata (operations/s)", METADATA_WORKLOADS, "operations/s"),
        ]:
            handle.write(f"### {title}\n\n{md_table(workloads, unit)}\n")

    print(f"validated {len(rows)} NFS observation rows")
    print(f"wrote {args.output}/nfs-trial-results.csv, nfs-summary.json, nfs-tables.md")


if __name__ == "__main__":
    main()
