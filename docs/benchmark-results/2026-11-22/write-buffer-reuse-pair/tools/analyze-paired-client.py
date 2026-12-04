#!/usr/bin/env python3
"""Validate retained paired-client FIO receipts and compute paired changes."""
import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path

REPETITIONS = 9
KINDS = ("single", "multi")
JOBS = {"single": 1, "multi": 4}
FILE_BYTES = {"single": 2 * 1024**3, "multi": 512 * 1024**2}
TOTAL_BYTES = 2 * 1024**3
BLOCK_BYTES = 1024**2
PATTERN = 0x5A
FIO_WARNING = "fio: multiple writers may overwrite blocks that belong to other jobs. This can cause verification failures."


def load_fio(path):
    text = path.read_text(encoding="ascii")
    if text.startswith("{"):
        return json.loads(text), []
    prefix, separator, body = text.partition("\n")
    if not separator or prefix != FIO_WARNING:
        raise ValueError(f"unsupported diagnostic prefix in {path.name}: {prefix!r}")
    return json.loads(body), [(path.name, prefix)]


def expected_order():
    result = []
    for study in ("actual", "placebo"):
        counterpart = "candidate" if study == "actual" else "placebo"
        for rep in range(1, REPETITIONS + 1):
            arms = ("control", counterpart) if rep % 2 else (counterpart, "control")
            for kind in KINDS:
                result.extend((study, kind, arm, rep) for arm in arms)
    return result


def expected_pattern_digest(size):
    digest = hashlib.sha256()
    block = bytes([PATTERN]) * BLOCK_BYTES
    for _ in range(size // BLOCK_BYTES):
        digest.update(block)
    assert size % BLOCK_BYTES == 0
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    fio_diagnostics = []
    with (args.receipts / "trial-order.jsonl").open(encoding="ascii") as stream:
        order = [json.loads(line) for line in stream if line.strip()]

    assert [(row["arm"], row["workload"], row["rep"]) for row in order[:3]] == [
        (arm, "warmup", 0) for arm in ("control", "candidate", "placebo")
    ], order[:3]
    for row, path in zip(order[:3], ("control", "candidate", "placebo")):
        assert row["output"].endswith(f"/fio/warmup-{path}-r0.json"), row
        fio, found_diagnostics = load_fio(args.receipts / "fio" / f"warmup-{path}-r0.json")
        fio_diagnostics.extend(found_diagnostics)
        assert len(fio["jobs"]) == 4, len(fio["jobs"])
        for job in fio["jobs"]:
            assert job["error"] == 0, job
            assert int(job["write"]["io_bytes"]) == 32 * 1024**2, job["write"]

    expected = expected_order()
    measured = order[3:]
    assert len(measured) == len(expected) == 72, (len(measured), len(expected))
    rows = []
    by_key = {}
    expected_backend_files = []
    for trial, key in zip(measured, expected):
        study, kind, arm, rep = key
        assert (trial["workload"], trial["arm"], int(trial["rep"])) == (
            f"{study}-{kind}", arm, rep), (trial, key)
        filename = f"{study}-{kind}-{arm}-r{rep}.json"
        assert trial["output"].endswith("/receipts/fio/" + filename), trial
        wall_ns = int(trial["end_epoch_ns"]) - int(trial["start_epoch_ns"])
        assert wall_ns > 0, trial
        loadavg = trial.get("loadavg", "")
        assert len(loadavg.split()) >= 3 and all(
            float(value) >= 0 for value in loadavg.split()[:3]), trial
        document, found_diagnostics = load_fio(args.receipts / "fio" / filename)
        fio_diagnostics.extend(found_diagnostics)
        jobs = document["jobs"]
        assert len(jobs) == JOBS[kind], (key, len(jobs))
        byte_count = 0
        io_count = 0
        user_cpu = []
        system_cpu = []
        for job in jobs:
            assert job["error"] == 0, (key, job)
            assert int(job["write"]["io_bytes"]) == FILE_BYTES[kind], (key, job["write"])
            assert float(job["write"]["bw_bytes"]) > 0, (key, job["write"])
            ios = int(job["write"]["total_ios"])
            assert ios == FILE_BYTES[kind] // BLOCK_BYTES, (key, job["write"])
            byte_count += int(job["write"]["io_bytes"])
            io_count += ios
            user_cpu.append(float(job["usr_cpu"]))
            system_cpu.append(float(job["sys_cpu"]))
        assert byte_count == TOTAL_BYTES and io_count == TOTAL_BYTES // BLOCK_BYTES, (key, byte_count, io_count)
        row = {
            "study": study, "kind": kind, "arm": arm, "rep": rep,
            "wall_ns": wall_ns, "bytes": byte_count,
            "mib_per_second": byte_count / 1024**2 / (wall_ns / 1e9),
            "io_per_second": io_count / (wall_ns / 1e9),
            "fio_job_user_cpu_percent": statistics.mean(user_cpu),
            "fio_job_system_cpu_percent": statistics.mean(system_cpu),
            "receipt": "fio/" + filename,
        }
        assert key not in by_key
        by_key[key] = row
        rows.append(row)
        for job_index in range(JOBS[kind]):
            name = f"{study}-{arm}-{kind}-r{rep}"
            expected_backend_files.append((key, f"{name}.{job_index}.bin", FILE_BYTES[kind]))

    with (args.receipts / "pattern-verify.jsonl").open(encoding="ascii") as stream:
        backend = [json.loads(line) for line in stream if line.strip()]
    assert len(backend) == len(expected_backend_files) == 180, (len(backend), len(expected_backend_files))
    expected_digests = {size: expected_pattern_digest(size) for size in FILE_BYTES.values()}
    for (_, filename, size), report in zip(expected_backend_files, backend):
        assert set(report) == {"path", "bytes", "expected_value", "sha256"}, report
        assert report["path"] == filename, (filename, report)
        assert report["bytes"] == size and report["expected_value"] == PATTERN, (filename, report)
        assert report["sha256"] == expected_digests[size], (filename, report)

    args.output.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0])
    with (args.output / "trial-results.csv").open("w", newline="", encoding="ascii") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    summary = {}
    for kind in KINDS:
        changes = []
        placebo_changes = []
        for rep in range(1, REPETITIONS + 1):
            control = by_key[("actual", kind, "control", rep)]
            candidate = by_key[("actual", kind, "candidate", rep)]
            placebo = by_key[("placebo", kind, "placebo", rep)]
            placebo_control = by_key[("placebo", kind, "control", rep)]
            changes.append(100 * (candidate["mib_per_second"] / control["mib_per_second"] - 1))
            placebo_changes.append(100 * (placebo["mib_per_second"] / placebo_control["mib_per_second"] - 1))
        median_change = statistics.median(changes)
        median_placebo_change = statistics.median(placebo_changes)
        noise_median = statistics.median(abs(value) for value in placebo_changes)
        noise_max = max(abs(value) for value in placebo_changes)
        wins = sum(value > 0 for value in changes)
        losses = sum(value < 0 for value in changes)
        if median_change > noise_max and wins >= 7:
            verdict = "DEMONSTRATED_GAIN"
        elif median_change < -noise_max and losses >= 7:
            verdict = "MEASURED_SLOWER"
        else:
            verdict = "NO_DEMONSTRATED_GAIN"
        summary[kind] = {
            "paired_repetitions": REPETITIONS,
            "change_percent_samples": changes,
            "median_paired_change_percent": median_change,
            "faster_pairs_of_nine": wins,
            "slower_pairs_of_nine": losses,
            "placebo_change_percent_samples": placebo_changes,
            "median_placebo_change_percent": median_placebo_change,
            "median_absolute_placebo_change_percent": noise_median,
            "maximum_absolute_placebo_change_percent": noise_max,
            "verdict": verdict,
            "decision_rule": "median gain exceeds maximum absolute placebo change and at least 7/9 pairs are faster",
        }
        summary[kind]["rates_mib_per_second"] = {
            arm: {
                "median": statistics.median(
                    by_key[(study, kind, arm, rep)]["mib_per_second"]
                    for study in ("actual", "placebo")
                    for rep in range(1, REPETITIONS + 1)
                    if (study, kind, arm, rep) in by_key
                ),
                "trials": sum((study, kind, arm, rep) in by_key
                              for study in ("actual", "placebo")
                              for rep in range(1, REPETITIONS + 1)),
            }
            for arm in ("control", "candidate", "placebo")
        }
    metadata = {
        "fio_trials": len(rows), "pattern_verified_backend_files": len(backend),
        "payload_bytes_per_trial": TOTAL_BYTES,
        "expected_byte_value": PATTERN,
        "independently_recomputed_pattern_sha256": expected_digests,
        "warmup_trials_checked": 3,
        "fio_diagnostic_prefixes": fio_diagnostics,
        "ordered_alternation_validated": True,
    }
    with (args.output / "summary.json").open("w", encoding="ascii") as stream:
        json.dump({"metadata": metadata, "workloads": summary, "trials": rows}, stream,
                  indent=2, sort_keys=True)
        stream.write("\n")
    with (args.output / "tables.md").open("w", encoding="ascii") as stream:
        stream.write("| Workload | Control MiB/s | Candidate MiB/s | Median paired change | Faster pairs | Placebo median | Placebo max | Verdict |\n")
        stream.write("|---|---:|---:|---:|---:|---:|---:|---|\n")
        for kind, result in summary.items():
            rates = result["rates_mib_per_second"]
            stream.write(
                f"| {kind} | {rates['control']['median']:.3f} ({rates['control']['trials']} trials) "
                f"| {rates['candidate']['median']:.3f} | {result['median_paired_change_percent']:+.3f}% "
                f"| {result['faster_pairs_of_nine']}/9 "
                f"| {result['median_absolute_placebo_change_percent']:.3f}% "
                f"| {result['maximum_absolute_placebo_change_percent']:.3f}% | {result['verdict']} |\n"
            )
    print(json.dumps({"metadata": metadata,
                      "workloads": {kind: {key: value for key, value in result.items()
                                            if not key.endswith("samples")}
                                    for kind, result in summary.items()}}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
