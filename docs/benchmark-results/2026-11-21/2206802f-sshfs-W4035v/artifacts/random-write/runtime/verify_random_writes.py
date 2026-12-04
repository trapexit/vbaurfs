#!/usr/bin/env python3
"""Validate five repetitions of both random-write QD1 and QD32 workloads."""
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

WORKLOADS = ("randwrite-4k-qd1", "randwrite-4k-qd32")
EXCLUDED = ("append", "append-reopen", "mmap-read", "sync-write",
            "warm-reread", "warm-reread-prewarm")
REPETITIONS = 5


def records(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def main():
    if sys.argv[2:] not in ([], ["--include-uncached"]):
        raise SystemExit("usage: verify_random_writes.py ARTIFACT_ROOT [--include-uncached]")
    arms = ("vb", "ssh377", "ssh377-uncached") if sys.argv[2:] else ("vb", "ssh377")
    root = Path(sys.argv[1]).resolve()
    receipts = root / "receipts"
    trials = records(receipts / "trial-order.jsonl")
    skips = records(receipts / "discovery-skips.jsonl")
    failures = records(receipts / "failures.jsonl") + records(receipts / "discovery-failures.jsonl")
    assert not failures, "trial failures are present"
    expected_order = []
    for rep in range(1, REPETITIONS + 1):
        order = arms if rep % 2 else tuple(reversed(arms))
        for arm in order:
            expected_order.extend((arm, workload, rep) for workload in WORKLOADS)
    actual_order = [(t["arm"], t["workload"], t["rep"]) for t in trials]
    assert actual_order == expected_order, "wrong trial count, workload coverage, or arm order"
    expected_skips = {name: REPETITIONS * len(arms) for name in EXCLUDED}
    assert Counter(row["workload"] for row in skips) == expected_skips, "wrong exclusion coverage"
    assert all(row["status"] == "skipped" and row["reason"] == "workload_not_selected" for row in skips)
    summary = json.loads((receipts / "discovery-summary.json").read_text())
    assert summary["status"] == "all_commands_succeeded"
    assert summary["requested_reps"] == REPETITIONS
    assert summary["completed_trials"] == len(expected_order)
    assert summary["failed_trials"] == 0
    assert summary["skipped_trials"] == len(skips)
    expected_files = {f"{workload}-{arm}-r{rep}.json"
                      for arm in arms for workload in WORKLOADS
                      for rep in range(1, REPETITIONS + 1)}
    assert {p.name for p in (receipts / "fio").glob("*.json")} == expected_files
    engine_record = (receipts / "qd32-engine.txt").read_text().splitlines()
    assert len(engine_record) == 1 and engine_record[0].startswith("qd32_engine=")
    engine = engine_record[0].split("=", 1)[1]
    assert engine and all(c.isascii() and (c.isalnum() or c in "_.-") for c in engine)
    config = dict(line.split("=", 1) for line in
                  (root / "runtime" / "discovery-config.txt").read_text().splitlines()
                  if "=" in line)
    assert config["discovery_reps"] == "5"
    assert config["discovery_runtime_seconds"] == "5"

    raw = {}
    for arm, workload, rep in actual_order:
        depth = 1 if workload.endswith("qd1") else 32
        path = receipts / "fio" / f"{workload}-{arm}-r{rep}.json"
        payload = json.loads(path.read_text())
        assert len(payload["jobs"]) == 1
        job = payload["jobs"][0]
        assert job["error"] == 0, (arm, workload, rep, job["error"])
        options = dict(payload.get("global options", {}))
        options.update(job.get("job options", {}))
        expected = {
            "rw": "randwrite", "bs": "4k", "size": "1g", "direct": "1",
            "ioengine": "sync" if depth == 1 else engine,
            "iodepth": str(depth), "norandommap": "1",
            "end_fsync": "0", "fsync_on_close": "0", "do_verify": "0",
        }
        if depth == 1:
            expected.update(randrepeat="1", buffer_pattern="0x5a")
        else:
            expected.update(randrepeat="0")
        for name, value in expected.items():
            assert options.get(name) == value, (path, name, options.get(name), value)
        assert int(options["randseed"]) == 73000 + rep
        write = job["write"]
        assert int(write["total_ios"]) > 0
        assert write["io_bytes"] == write["total_ios"] * 4096
        assert write["io_kbytes"] == write["total_ios"] * 4
        assert write["short_ios"] == 0 and write["drop_ios"] == 0
        assert float(write["runtime"]) > 0
        if depth == 1:
            assert options.get("number_ios") == "10000"
            assert write["total_ios"] == 10000
        else:
            assert job["job_runtime"] >= 4900, "time-based QD32 job finished early"
        assert job["read"]["total_ios"] == 0 and job["trim"]["total_ios"] == 0
        raw[f"{workload}-{arm}-r{rep}"] = write["io_bytes"] * 1000.0 / write["runtime"] / 1048576.0

    result = {
        "schema": 1, "status": "complete", "workloads": list(WORKLOADS),
        "repetitions_per_arm": REPETITIONS, "measured_trials": len(trials),
        "excluded_phase_records": len(skips), "arms": list(arms),
        "raw_mib_per_s": raw, "summaries": {}, "comparisons": {},
    }
    for workload in WORKLOADS:
        result["summaries"][workload] = {}
        for arm in arms:
            samples = [raw[f"{workload}-{arm}-r{rep}"] for rep in range(1, REPETITIONS + 1)]
            result["summaries"][workload][arm] = {
                "n_samples": len(samples), "median_mib_per_s": statistics.median(samples),
                "min_mib_per_s": min(samples), "max_mib_per_s": max(samples),
            }
        result["comparisons"][workload] = {}
        for reference in arms[1:]:
            ratios = [raw[f"{workload}-vb-r{rep}"] / raw[f"{workload}-{reference}-r{rep}"]
                      for rep in range(1, REPETITIONS + 1)]
            result["comparisons"][workload][reference] = {
                "n_pairs": len(ratios), "median_ratio": statistics.median(ratios),
                "min_ratio": min(ratios), "max_ratio": max(ratios),
                "higher_median_pairs": sum(value > 1 for value in ratios),
                "lower_median_pairs": sum(value < 1 for value in ratios),
                "equal_pairs": sum(value == 1 for value in ratios),
                "raw_ratios": {f"r{rep}": ratios[rep - 1] for rep in range(1, REPETITIONS + 1)},
            }
    text = json.dumps(result, sort_keys=True, indent=2) + "\n"
    (root / "summary.json").write_text(text)
    (receipts / "verification-random-write.json").write_text(text)
    print(json.dumps({"status": "complete", "validated_trials": len(trials),
                      "workloads": list(WORKLOADS), "repetitions_per_arm": REPETITIONS},
                     sort_keys=True))


if __name__ == "__main__":
    main()
