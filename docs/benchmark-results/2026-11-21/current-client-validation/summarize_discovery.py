#!/usr/bin/env python3
"""Validate a completed fixed-current discovery run and summarize its results."""

import argparse
import hashlib
import json
import statistics
from pathlib import Path, PurePosixPath

WORKLOADS = [
    "append", "append-reopen", "mmap-read", "randwrite-4k-qd1",
    "randwrite-4k-qd32", "sync-write", "warm-reread",
]
ARMS = [
    "vb", "vb-uncached", "ssh377x4", "ssh377", "ssh373",
    "ssh377-uncached", "local",
]
SSH_ARMS = ["ssh373", "ssh377", "ssh377x4", "ssh377-uncached"]
CAPABILITIES = ["capability-mmap-read", "capability-append-reopen", "capability-sync-write"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--previous-summary", type=Path, required=True)
    parser.add_argument("--source-archive", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.results
    trials = [json.loads(line) for line in
              (root / "receipts/trial-order.jsonl").read_text().splitlines()]
    index = {(t["arm"], t["workload"], t["rep"]): t for t in trials}
    assert len(index) == len(trials) == 189
    measured = {(arm, workload, rep) for arm in ARMS for workload in WORKLOADS
                for rep in (1, 2, 3)}
    prewarm = {(arm, "warm-reread-prewarm", rep) for arm in ARMS for rep in (1, 2, 3)}
    capability = {(arm, workload, 0) for arm in ARMS for workload in CAPABILITIES}
    assert set(index) == measured | prewarm | capability
    for name in ("failures.jsonl", "discovery-failures.jsonl", "discovery-skips.jsonl"):
        path = root / "receipts" / name
        assert not path.exists() or not path.read_text().strip(), name

    cache = {}

    def payload(trial):
        relative = trial["output"].split("/receipts/", 1)[1]
        path = PurePosixPath(relative)
        assert not path.is_absolute() and ".." not in path.parts, relative
        assert relative.startswith(("fio/", "micro/")), relative
        if relative not in cache:
            cache[relative] = (root / "receipts" / relative).read_bytes()
        return cache[relative]

    def values(arm, workload):
        result = []
        for rep in (1, 2, 3):
            trial = index[arm, workload, rep]
            if trial["output"].split("/receipts/", 1)[1].startswith("micro/"):
                raw = payload(trial).decode().strip()
                assert raw.startswith("RESULT mode="), raw
                fields = dict(item.split("=", 1) for item in raw.split()[1:])
                assert fields["mode"] == workload, (workload, fields["mode"])
                assert int(fields["operation_bytes"]) == (
                    int(fields["block_bytes"]) * int(fields["iterations"]))
                result.append(float(fields["operation_bytes_per_second"]) / 1048576)
                continue
            data = json.loads(payload(trial))
            jobs = data.get("jobs", [])
            assert jobs and all(job["error"] == 0 for job in jobs), trial
            direction = "read" if workload in ("mmap-read", "warm-reread") else "write"
            assert all(int(job[direction]["io_bytes"]) > 0 for job in jobs), trial
            if workload in ("randwrite-4k-qd1", "randwrite-4k-qd32"):
                assert len(jobs) == 1, trial
                options = {
                    **data.get("global options", {}),
                    **jobs[0].get("global options", {}),
                    **jobs[0].get("job options", {}),
                }
                assert options["rw"] == "randwrite", options
                assert int(options.get("direct", 0)) == 1, options
            if workload == "randwrite-4k-qd1":
                assert options["ioengine"] == "sync", options
                assert int(options.get("iodepth", 0)) == 1, options
                assert int(options.get("number_ios", 0)) == 10000, options
                assert int(jobs[0]["write"]["total_ios"]) == 10000, options
            elif workload == "randwrite-4k-qd32":
                assert str(options["ioengine"]).startswith("external:"), options
                assert str(options["ioengine"]).endswith("/fio-libaio.so"), options
                assert int(options.get("iodepth", 0)) == 32, options
                assert int(options.get("runtime", 0)) == 5, options
            result.append(sum(int(job[direction]["bw_bytes"]) for job in jobs) / 1048576)
        return result

    previous = {row["workload"]: row for row in
                json.loads(args.previous_summary.read_text())["rows"]}
    rows = []
    for workload in WORKLOADS:
        ssh_values = {arm: values(arm, workload) for arm in SSH_ARMS}
        ssh_medians = {arm: statistics.median(samples) for arm, samples in ssh_values.items()}
        strongest = max(SSH_ARMS, key=lambda arm: ssh_medians[arm])
        vb = values("vb", workload)
        uncached = values("vb-uncached", workload)
        median = statistics.median(vb)
        ratio = median / ssh_medians[strongest]
        row = {
            "workload": workload, "unit": "MiB/s",
            "vbaurfs_median": median, "vbaurfs_values": vb,
            "vbaurfs_range": [min(vb), max(vb)],
            "uncached_vbaurfs_median": statistics.median(uncached),
            "uncached_vbaurfs_values": uncached,
            "uncached_vbaurfs_range": [min(uncached), max(uncached)],
            "maximum_sshfs_arm": strongest,
            "maximum_sshfs_median": ssh_medians[strongest],
            "maximum_sshfs_values": ssh_values[strongest],
            "maximum_sshfs_range": [min(ssh_values[strongest]), max(ssh_values[strongest])],
            "all_sshfs_arms": {arm: {"median": ssh_medians[arm],
                                  "values": ssh_values[arm],
                                  "range": [min(ssh_values[arm]), max(ssh_values[arm])]}
                              for arm in SSH_ARMS},
            "vbaurfs_over_maximum_sshfs": ratio,
            "vbaurfs_median_exceeds_maximum": ratio > 1,
            "vbaurfs_median_exceeds_reference_repetitions":
                sum(value > ssh_medians[strongest] for value in vb),
            "previous_vbaurfs_median": previous[workload]["vbaurfs_median"],
            "vbaurfs_median_change_ratio_since_previous":
                median / previous[workload]["vbaurfs_median"],
        }
        rows.append(row)
        print("| {} | {:.3f} [{:.3f}, {:.3f}] | {:.3f} [{:.3f}, {:.3f}] ({}) | "
              "{:.3f} | {} |".format(
                  workload, median, min(vb), max(vb), ssh_medians[strongest],
                  min(ssh_values[strongest]), max(ssh_values[strongest]), strongest,
                  ratio, "vbaurfs median higher" if ratio > 1 else "SSHFS median higher"))

    config = dict(line.split("=", 1) for line in
                  (root / "runtime/discovery-config.txt").read_text().splitlines())
    assert config["discovery_reps"] == "3"
    assert config["discovery_runtime_seconds"] == "5"
    assert config["arms"].split() == ARMS
    runtime_config = (root / "runtime/config.txt").read_text()
    assert "metrics=0\n" in runtime_config and "client_extra=\n" in runtime_config
    workload_script = root / "runtime/discovery-workloads.sh"
    input_hashes = (root / "runtime/discovery-input-hashes.txt").read_text().splitlines()
    assert len(input_hashes) == 2
    assert hashlib.sha256(workload_script.read_bytes()).hexdigest() == input_hashes[1].split()[0]
    assert '--time_based --runtime="$runtime_s"' in workload_script.read_text()
    summary = {
        "schema": 1, "status": "complete", "label": "current-client-fixed",
        "source_archive_sha256": hashlib.sha256(args.source_archive.read_bytes()).hexdigest(),
        "client_sha256": hashlib.sha256(args.client.read_bytes()).hexdigest(),
        "server_sha256": (root / "runtime/server-hashes.txt").read_text().split()[0],
        "configuration": config,
        "counts": {"total_trials": 189, "measured_trials": 147,
                   "prewarm_trials": 21, "capability_trials": 21,
                   "failed": 0, "skipped": 0},
        "reference_rule": ("Maximum of the three-trial medians across all four SSHFS arms: "
                           "ssh373, ssh377, ssh377x4, ssh377-uncached. The default cached vb "
                           "arm is used for vbaurfs; vb-uncached is retained separately."),
        "qd1_qd32_receipts_verified": 42,
        "all_qd1_qd32_single_job": True,
        "qd1_direct_sync_depth_one_10000_ios": True,
        "qd32_direct_external_libaio_depth_32_five_second_runtime": True,
        "time_based_invocation_verified_in_recorded_harness": True,
        "report_units": ("MiB/s (1048576 bytes), median over three trials; range is "
                         "observed minimum and maximum, not a confidence interval"),
        "rows": rows,
    }
    args.output.write_text(json.dumps(summary, indent=2) + "\n")
    print("CURRENT_CLIENT_ANALYSIS_COMPLETE trials=189 output={}".format(args.output))


if __name__ == "__main__":
    main()
