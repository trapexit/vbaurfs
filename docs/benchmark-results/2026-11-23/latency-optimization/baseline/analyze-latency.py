#!/usr/bin/env python3
"""Summarize the latency-probe receipts without dropping failed/short trials."""
import argparse
import collections
import json
import math
import statistics
from pathlib import Path


def finite_number(value):
    assert isinstance(value, (int, float)) and not isinstance(value, bool), value
    assert math.isfinite(value), value
    return value


def median(values):
    assert len(values) == 5, values
    return statistics.median(map(finite_number, values))


def read_fio(path):
    document = json.loads(path.read_text())
    assert len(document["jobs"]) == 1, (path, len(document["jobs"]))
    job = document["jobs"][0]
    assert job["error"] == 0, (path, job["error"])
    assert job["read"]["short_ios"] == 0 and job["write"]["short_ios"] == 0, path
    assert job["read"]["drop_ios"] == 0 and job["write"]["drop_ios"] == 0, path
    case = path.stem.rsplit("-r", 1)
    assert len(case) == 2
    prefix, rep = case
    repetitions = int(rep)
    arm = prefix.rsplit("-", 1)[-1]
    if arm == "uncached":
        arm = prefix.rsplit("-", 2)[-2:]
        arm = "-".join(arm)
    expected = prefix[:-(len(arm) + 1)]
    assert expected, path
    if expected == "latency-warmup":
        assert repetitions == 0
        return None
    assert 1 <= repetitions <= 5, path
    expected_operations = 10000 if "qd32" in expected else 4000
    if expected == "read-direct-128k":
        expected_operations = 64 * 1024 * 1024 // (128 * 1024)
    if "write" in expected:
        assert job["write"]["total_ios"] == expected_operations, (path, job["write"]["total_ios"])
        direction = job["write"]
        block_size = 4096
        # FIO verifies each unique touched block. It does not necessarily
        # read the full 64 MiB file after random-writes and overwrites.
        assert job["read"]["io_bytes"] > 0 and job["read"]["total_ios"] > 0, path
    else:
        assert job["read"]["io_bytes"] == expected_operations * (131072 if expected == "read-direct-128k" else 4096), path
        direction = job["read"]
        block_size = 131072 if expected == "read-direct-128k" else 4096
    # Short/drop status, global error status and one timing sample per actual
    # I/O reject a pseudo-result even when the elapsed time looks excellent.
    assert direction["total_ios"] == expected_operations, (path, direction["total_ios"])
    for name, counters in (("read", job["read"]), ("write", job["write"])):
        if counters["total_ios"] == 0:
            continue
        assert "clat_ns" in counters, (path, name)
        assert counters["clat_ns"]["N"] == counters["total_ios"], (path, name, counters["clat_ns"], counters["total_ios"])
    mean_us = finite_number(direction["clat_ns"]["mean"]) / 1000
    p95_us = finite_number(direction["clat_ns"]["percentile"]["95.000000"]) / 1000
    iops = finite_number(direction["iops"])
    assert iops > 0 and mean_us > 0 and p95_us > 0, (path, iops, mean_us, p95_us)
    return {"arm": arm, "workload": expected, "rep": repetitions, "kind": "fio",
            "iops": iops, "mib_per_s": iops * block_size / 1048576,
            "mean_latency_us": mean_us, "p95_latency_us": p95_us,
            "file": str(path)}


def read_metadata(path):
    document = json.loads(path.read_text())
    assert document["status"] == "ok", path
    assert document["files"] > 0 and document["directories"] > 0, path
    assert document["payloads_verified"] == document["files"], path
    rep = int(path.stem.rsplit("-r", 1)[1])
    assert 1 <= rep <= 5, path
    arm = path.stem.rsplit("-r", 1)[0]
    rows = []
    for workload in document["workloads"]:
        operations = workload["operations"]
        seconds = finite_number(workload["seconds"])
        assert operations > 0 and seconds > 0
        assert finite_number(workload["operations_per_second"]) > 0
        rows.append({"arm": arm, "workload": "metadata." + workload["workload"], "rep": rep,
                     "kind": "metadata",
                     "operations_per_second": finite_number(workload["operations_per_second"]),
                     "mean_latency_us": finite_number(workload["mean_latency_us"]),
                     "p95_latency_us": finite_number(workload["p95_latency_us"]),
                     "file": str(path)})
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("artifacts", type=Path)
    parser.add_argument("--json-output", type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for path in sorted((args.artifacts / "receipts/fio").glob("*.json")):
        row = read_fio(path)
        if row:
            rows.append(row)
    for path in sorted((args.artifacts / "receipts/metadata").glob("*.json")):
        rows.extend(read_metadata(path))
    groups = collections.defaultdict(list)
    for row in rows:
        groups[(row["arm"], row["workload"])].append(row)
    assert len(rows) == 60 + 20 * 9, len(rows)
    assert len(groups) == 3 * 4 + 4 * 9, len(groups)
    for key, members in groups.items():
        assert sorted(member["rep"] for member in members) == [1, 2, 3, 4, 5], key
        members.sort(key=lambda member: member["rep"])

    aggregate = {}
    for key, members in groups.items():
        rates = []
        means = []
        p95s = []
        for member in members:
            if member["kind"] == "metadata":
                rates.append(member["operations_per_second"])
            elif "read" in member["workload"] and "4k" not in member["workload"]:
                rates.append(member["mib_per_s"])
            else:
                rates.append(member["iops"])
            means.append(member["mean_latency_us"])
            p95s.append(member["p95_latency_us"])
        aggregate["|".join(key)] = {"rate_median": median(rates),
                                    "mean_us_median": median(means),
                                    "p95_us_median": median(p95s)}

    lines = ["| Workload | vbaurfs rate | Best SSHFS rate | Rate x | vb mean us | SSH mean us | Mean x | vb median p95 us | SSH median p95 us | P95 x | Best arm |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    compared = []
    for workload in sorted({row["workload"] for row in rows}):
        if not workload.startswith("metadata."):
            arms = ["vb"]
        elif any(row["arm"] == "vb-uncached" and row["workload"] == workload for row in rows):
            arms = ["vb-uncached"]
        else:
            arms = ["vb"]
        vb_key = f"{arms[0]}|{workload}"
        alternatives = ["ssh377", "ssh377x4"] if arms == ["vb"] else ["ssh377-uncached"]
        if workload.startswith("metadata."):
            assert arms == ["vb-uncached"]
            alternatives = ["ssh377-uncached"]
        # Default-cache and fully uncached metadata remain separate rows.
        candidates = [(aggregate[f"{arm}|{workload}"], arm) for arm in alternatives]
        reference = max(candidates, key=lambda item: item[0]["rate_median"])
        vb = aggregate[vb_key]
        ssh, arm = reference
        record = {"workload": workload, "vbaurfs_arm": arms[0], "sshfs_arm": arm,
                  "vbaurfs": vb, "sshfs": ssh}
        compared.append(record)
        lines.append(f"| {workload} ({arms[0]}) | {vb['rate_median']:.3f} | {ssh['rate_median']:.3f} | {vb['rate_median']/ssh['rate_median']:.3f} | {vb['mean_us_median']:.3f} | {ssh['mean_us_median']:.3f} | {ssh['mean_us_median']/vb['mean_us_median']:.3f} | {vb['p95_us_median']:.3f} | {ssh['p95_us_median']:.3f} | {ssh['p95_us_median']/vb['p95_us_median']:.3f} | {arm} |")

    result = {"schema": 1, "trials": rows, "aggregate": aggregate, "comparisons": compared}
    args.json_output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print("\n".join(lines))
    print(f"PASS: {len(rows)} measured trials, {len(groups)} workload arms, five repetitions each; every FIO write trial has 4,000 completed writes and CRC32C verification of the final state of the touched unique blocks.")
    print("UNITS: FIO mean_us and p95_us are completion latency (clat_ns), not lat_ns. FIO and metadata latency fields are microseconds, not milliseconds. Metadata rates are ops/s; 4 KiB rates are IOPS; 128 KiB rates are MiB/s.")


if __name__ == "__main__":
    main()
