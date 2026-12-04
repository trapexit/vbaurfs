#!/usr/bin/env python3
"""Validate the 2-arm or 3-arm, 9-repetition QD1 selective experiment."""
import json
import statistics
import sys
from collections import Counter
from pathlib import Path


def rows(receipts, name):
    path = receipts / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def main():
    if sys.argv[2:] not in ([], ["--include-uncached"],
                            ["--include-uncached", "--verify-only"]):
        raise SystemExit("usage: verify_only_qd1.py ARTIFACT_ROOT "
                         "[--include-uncached [--verify-only]]")
    include_uncached = "--include-uncached" in sys.argv[2:]
    verify_only = "--verify-only" in sys.argv[2:]
    expected_arms = (("vb", "ssh377", "ssh377-uncached") if include_uncached
                     else ("vb", "ssh377"))
    trial_count = 9 * len(expected_arms)
    exclusion_count = 7 * trial_count
    root = Path(sys.argv[1]).resolve()
    receipts = root / "receipts"
    summary = json.loads((receipts / "discovery-summary.json").read_text())
    trials = rows(receipts, "trial-order.jsonl")
    skips = rows(receipts, "discovery-skips.jsonl")
    failures = rows(receipts, "failures.jsonl") + rows(receipts, "discovery-failures.jsonl")
    assert len(trials) == trial_count, ("wrong measured trial count", len(trials))
    assert len(skips) == exclusion_count, ("wrong excluded-phase count", len(skips))
    assert all(row["status"] == "skipped" and row["reason"] == "workload_not_selected"
               for row in skips), "a skipped phase was mislabeled"
    assert not failures, "trial failures are present"
    assert summary["status"] == "all_commands_succeeded"
    assert summary["completed_trials"] == trial_count and summary["failed_trials"] == 0
    assert summary["skipped_trials"] == exclusion_count

    expected_order = []
    for rep in range(1, 10):
        order = expected_arms if rep % 2 else tuple(reversed(expected_arms))
        for arm in order:
            expected_order.append((arm, "randwrite-4k-qd1", rep))
    actual_order = [(row["arm"], row["workload"], row["rep"]) for row in trials]
    assert actual_order == expected_order, "arm order or repetition coverage differs"
    counts = Counter((row["arm"], row["workload"]) for row in trials)
    assert counts == {(arm, "randwrite-4k-qd1"): 9 for arm in expected_arms}

    values = {arm: [] for arm in expected_arms}
    raw_mib_per_s = {}
    for trial in trials:
        arm, workload, rep = trial["arm"], trial["workload"], trial["rep"]
        output = Path(trial["output"])
        assert output.suffix == ".json"
        expected_name = f"{workload}-{arm}-r{rep}.json"
        assert output.name == expected_name
        path = receipts / "fio" / expected_name
        payload = json.loads(path.read_text())
        jobs = payload["jobs"]
        assert len(jobs) == 1
        job = jobs[0]
        assert job["error"] == 0, (arm, rep, job["error"])
        options = dict(payload.get("global options", {}))
        options.update(job.get("job options", {}))
        assert options["rw"] == "randwrite"
        assert options["bs"] == "4k"
        assert options["size"] == "1g"
        assert options["ioengine"] == "sync"
        assert options["direct"] == "1"
        assert options["iodepth"] == "1"
        assert options["number_ios"] == "10000"
        assert options["randrepeat"] == "1"
        assert options["norandommap"] == "1"
        assert options["buffer_pattern"] == "0x5a"
        assert options["end_fsync"] == "0"
        assert int(options["randseed"]) == 73000 + rep
        write = job["write"]
        assert write["total_ios"] == 10000
        assert write["io_bytes"] == 40960000 and write["io_kbytes"] == 40000
        assert write["short_ios"] == 0 and write["drop_ios"] == 0
        assert write["runtime"] > 0
        assert job["read"]["total_ios"] == 0 and job["trim"]["total_ios"] == 0
        mib_per_s = write["io_bytes"] * 1000.0 / write["runtime"] / 1048576.0
        values[arm].append(mib_per_s)
        raw_mib_per_s[f"{arm}-r{rep}"] = mib_per_s
        assert int(trial["end_epoch_ns"]) >= int(trial["start_epoch_ns"])

    result = {"status": "complete", "workload": "randwrite-4k-qd1",
              "repetitions_per_arm": 9, "measured_trials": len(trials),
              "excluded_phase_records": len(skips), "raw_mib_per_s": raw_mib_per_s,
              "arms": {arm: {"median_mib_per_s": statistics.median(samples),
                             "min_mib_per_s": min(samples),
                             "max_mib_per_s": max(samples)}
                       for arm, samples in values.items()}}
    ratio = result["arms"]["vb"]["median_mib_per_s"] / result["arms"]["ssh377"]["median_mib_per_s"]
    result["median_vb_over_ssh377"] = ratio
    result["reference_arms"] = list(expected_arms[1:])
    result["comparisons"] = {}
    for reference in expected_arms[1:]:
        paired = [raw_mib_per_s[f"vb-r{rep}"] / raw_mib_per_s[f"{reference}-r{rep}"]
                  for rep in range(1, 10)]
        comparison = {
            "n_pairs": len(paired), "median_ratio": statistics.median(paired),
            "min_ratio": min(paired), "max_ratio": max(paired),
            "faster_pairs": sum(value > 1 for value in paired),
            "slower_pairs": sum(value < 1 for value in paired),
            "equal_pairs": sum(value == 1 for value in paired),
            "raw_ratios": {f"r{rep}": paired[rep - 1] for rep in range(1, 10)},
            "ratio_of_arm_medians": result["arms"]["vb"]["median_mib_per_s"]
                                   / result["arms"][reference]["median_mib_per_s"],
        }
        result["comparisons"][reference] = comparison
        if reference == "ssh377":
            result["paired_vb_over_ssh377"] = comparison
    text = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if verify_only:
        assert (root / "summary.json").read_text() == text, "stale summary.json"
        assert (receipts / "verification.json").read_text() == text, "stale verification.json"
    else:
        (root / "summary.json").write_text(text)
        (receipts / "verification.json").write_text(text)
    print(json.dumps({"status": "complete", "validated_trials": len(trials),
                      "median_vb_over_ssh377": ratio}, sort_keys=True))


if __name__ == "__main__":
    main()
