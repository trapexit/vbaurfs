#!/usr/bin/env python3
"""Validate completed concurrent append trials and derive rates from wall_ns."""
import csv
import json
import statistics
import sys
from pathlib import Path

RECORD_SIZE = 16 * 1024
EXPECTED_REPETITIONS = 4


def retry_count(path):
    total = 0
    with path.open(newline="") as stream:
        for row in csv.reader(stream):
            if row and row[0] == "counter" and row[1] == "client.append.retry_before_write":
                total += int(row[3])
    return total


def load_trials(root, phase):
    path = root / (phase + ".results.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if len(rows) != EXPECTED_REPETITIONS:
        raise ValueError(f"{path}: expected four timed rows, got {len(rows)}")
    if sorted(row["rep"] for row in rows) != list(range(EXPECTED_REPETITIONS)):
        raise ValueError(f"{path}: incomplete or duplicate repetition identifiers")
    result = []
    for row in rows:
        if row["phase"] != phase:
            raise ValueError(f"{path}: phase identity mismatch")
        trial = row["trial"]
        if trial["mode"] != phase:
            raise ValueError(f"{path}: trial mode mismatch")
        expected_writers = 2 if phase != "single" else 1
        if trial["writers"] != expected_writers:
            raise ValueError(f"{path}: writer count mismatch")
        if trial["records_per_writer"] != 1024 or not isinstance(trial["wall_ns"], int) or trial["wall_ns"] <= 0:
            raise ValueError(f"{path}: invalid record count or timing")
        result.append({
            "bytes": expected_writers * trial["records_per_writer"] * RECORD_SIZE,
            "wall_ns": trial["wall_ns"],
        })
    return result


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("results"))
    modes = ("single", "shared", "separate")
    trials = {mode: load_trials(root, mode) for mode in modes}
    retry = {}
    for mode in modes:
        retry[mode] = retry_count(root / (mode + "-client-a.log")) + retry_count(root / (mode + "-client-b.log"))
    operations = {
        "single": 5 * 1024,
        "shared": 2 * 5 * 1024,
        "separate": 2 * 5 * 1024,
    }
    if retry["shared"] <= 0:
        raise ValueError("same-file arm did not exercise append contention")
    for mode in modes:
        for suffix in ("warm", "0", "1", "2", "3"):
            name = f"vbaurfs-probe-{mode}-{suffix}"
            export = (root / "server-export.path").read_text().strip()
            result = (root / (name + ".backend-verify.txt")).read_text().strip()
            if result != f"VERIFY_OK {export}/{name}":
                raise ValueError(f"{name}: backend verification missing or noncanonical: {result}")
            if mode == "separate":
                result = (root / (name + ".other.backend-verify.txt")).read_text().strip()
                if result != f"VERIFY_OK {export}/{name}.other":
                    raise ValueError(f"{name}: second writer verification missing or noncanonical: {result}")
    report = root / "negative-control.log"
    if "NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch" not in report.read_text():
        raise ValueError("corruption control was not proved to reject")
    rows = {}
    for mode, samples in trials.items():
        rates = [(sample["bytes"] / (1024 * 1024)) * (1_000_000_000 / sample["wall_ns"]) for sample in samples]
        rows[mode] = {
            "samples": samples,
            "rates_mib_s": rates,
            "median_wall_ns": statistics.median(sample["wall_ns"] for sample in samples),
            "median_mib_s": statistics.median(rates),
            "minimum_mib_s": min(rates),
            "maximum_mib_s": max(rates),
            "retry_before_write": retry[mode],
            "retries_per_1000_calls_including_warmup": retry[mode] * 1000 / operations[mode],
        }
    output = {
        "scope": "Frozen two-mount 16 KiB O_APPEND consumers; timing excludes file creation and verification, includes write/close/join.",
        "measured_repetitions_per_phase": EXPECTED_REPETITIONS,
        "warmups": "One untimed warmup per mount phase; retries include warmup and measured operations.",
        "throughput_derivation": "(verified bytes / 1048576) * 1000000000 / raw_wall_ns; the auxiliary probe-displayed rate field is not used.",
        "rows": rows,
    }
    destination = root / "analysis.json"
    destination.write_text(json.dumps(output, indent=2, sort_keys=True) + "\n")
    print("| Case | Median MiB/s | Range MiB/s | Retry calls | Retries/1000 calls (including warmup) |")
    print("|---|---:|---:|---:|---:|")
    for mode in modes:
        row = rows[mode]
        print(f"| {mode} | {row['median_mib_s']:.3f} | {row['minimum_mib_s']:.3f}–{row['maximum_mib_s']:.3f} | {row['retry_before_write']} | {row['retries_per_1000_calls_including_warmup']:.1f} |")
    print(f"ANALYSIS_WRITTEN {destination}")


if __name__ == "__main__":
    main()
