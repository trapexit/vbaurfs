#!/usr/bin/env python3
"""Benchmark network-filesystem metadata operations without per-file subprocesses.

Run against an existing directory on any mounted filesystem. The script creates a
private tree, performs the same deterministic operation sequence on every target,
verifies every file payload, emits one JSON object, and removes the tree.
"""

import argparse
import json
import os
import platform
import shutil
import sys
import time

PAYLOAD = bytes(range(32))


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def percentile(sorted_values, fraction):
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = int((len(sorted_values) - 1) * fraction + 0.5)
    return sorted_values[position]


def measure(name, operations, function, byte_count=0):
    latencies_ns = []
    results = []
    total_start_ns = time.perf_counter_ns()
    for index in range(operations):
        start_ns = time.perf_counter_ns()
        results.append(function(index))
        latencies_ns.append(time.perf_counter_ns() - start_ns)
    total_end_ns = time.perf_counter_ns()
    elapsed_seconds = (total_end_ns - total_start_ns) / 1_000_000_000
    ordered = sorted(latencies_ns)
    return ({
        "workload": name,
        "operations": operations,
        "bytes": byte_count,
        "seconds": elapsed_seconds,
        "operations_per_second": operations / elapsed_seconds,
        "mib_per_second": byte_count / 1048576 / elapsed_seconds if byte_count else 0,
        "mean_latency_us": (sum(latencies_ns) / operations) / 1000,
        "median_latency_us": percentile(ordered, 0.50) / 1000,
        "p95_latency_us": percentile(ordered, 0.95) / 1000,
        "max_latency_us": ordered[-1] / 1000,
    }, results)


def create_file(path):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o640)
    try:
        view = memoryview(PAYLOAD)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
    finally:
        os.close(descriptor)


def read_file(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        payload = os.pread(descriptor, len(PAYLOAD), 0)
    finally:
        os.close(descriptor)
    if payload != PAYLOAD:
        raise OSError(f"payload mismatch for {path}")


def scan_directory(path):
    with os.scandir(path) as entries:
        return sum(1 for _ in entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="existing directory on the target filesystem")
    parser.add_argument("--label", required=True, help="label included in the JSON result")
    parser.add_argument("--files", type=positive_int, default=2000)
    parser.add_argument("--directories", type=positive_int, default=40)
    args = parser.parse_args()
    if args.directories > args.files:
        parser.error("--directories cannot exceed --files")

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        parser.error(f"not a directory: {root}")

    work = os.path.join(root, f"networkfs-metadata-{os.getpid()}")
    os.mkdir(work)
    directories = [os.path.join(work, f"d{index:04d}") for index in range(args.directories)]
    files = [
        os.path.join(directories[index % args.directories], f"f{index:06d}.dat")
        for index in range(args.files)
    ]
    renamed = [path[:-4] + ".renamed" for path in files]

    try:
        records = []

        record, _ = measure("mkdir", len(directories), lambda index: os.mkdir(directories[index]))
        records.append(record)

        record, _ = measure(
            "create_write_close", len(files), lambda index: create_file(files[index]),
            len(files) * len(PAYLOAD),
        )
        records.append(record)

        record, _ = measure("stat", len(files), lambda index: os.stat(files[index]))
        records.append(record)

        record, _ = measure(
            "open_read_close", len(files), lambda index: read_file(files[index]),
            len(files) * len(PAYLOAD),
        )
        records.append(record)

        record, _ = measure(
            "chmod", len(files),
            lambda index: os.chmod(files[index], 0o600 if index & 1 else 0o640),
        )
        records.append(record)

        record, _ = measure("rename", len(files), lambda index: os.rename(files[index], renamed[index]))
        records.append(record)

        scan_paths = [work] + directories
        record, scan_counts = measure("readdir", len(scan_paths), lambda index: scan_directory(scan_paths[index]))
        expected_entries = len(directories) + len(files)
        if sum(scan_counts) != expected_entries:
            raise OSError(f"directory scan returned {sum(scan_counts)} entries, expected {expected_entries}")
        record["entries_verified"] = expected_entries
        records.append(record)

        record, _ = measure("unlink", len(renamed), lambda index: os.unlink(renamed[index]))
        records.append(record)

        record, _ = measure("rmdir", len(directories), lambda index: os.rmdir(directories[index]))
        records.append(record)

        os.rmdir(work)
        result = {
            "schema": 1,
            "status": "ok",
            "label": args.label,
            "root": root,
            "files": args.files,
            "directories": args.directories,
            "payload_bytes_per_file": len(PAYLOAD),
            "payloads_verified": len(files),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "workloads": records,
        }
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
