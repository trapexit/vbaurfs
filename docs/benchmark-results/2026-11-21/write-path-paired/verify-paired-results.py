#!/usr/bin/env python3
"""Validate raw paired-run receipts without re-running the benchmark."""
import csv
import hashlib
import json
import runpy
import shlex
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def load_json(path):
    return json.loads(path.read_text())


def main(root):
    root = Path(root).resolve()
    trials_dir = root / "receipts/trials"
    driver = runpy.run_path(str(root / "provenance/driver.py"))
    hashes = load_json(root / "provenance/sha256.json")
    require(hashlib.sha256((root / "provenance/driver.py").read_bytes()).hexdigest()
            == hashes["driver.py"], "driver copy does not match its recorded hash")
    cleanup = load_json(root / "cleanup.json")
    require(cleanup["complete"] is True and not cleanup["errors"], "incomplete cleanup")
    require(not cleanup["remaining_client_pids"], "remaining clients")
    require(not cleanup["remaining_mounts"], "remaining mounts")
    require(cleanup["remaining_owned_server"] is False, "remaining owned server")
    require(hashes["baseline"] == hashes["placebo"], "placebo is not baseline binary")
    require(hashes["candidate"] != hashes["baseline"], "candidate is baseline binary")
    require(hashes["baseline-source:src/metrics.cpp"] ==
            hashes["candidate-source:src/metrics.cpp"], "metrics source differs")
    require(hashes["candidate-source:src/client.cpp"] !=
            hashes["baseline-source:src/client.cpp"], "candidate source is unchanged")
    for role in ("baseline", "candidate"):
        binary = root / "provenance/binaries" / (role + "-client")
        require(hashlib.sha256(binary.read_bytes()).hexdigest() == hashes[role],
                "preserved binary copy differs from measurement: " + role)

    excluded = (".fio.json", ".pre-metrics.json", ".post-metrics.json", ".metrics.json")
    paths = [p for p in trials_dir.glob("t*.json") if not p.name.endswith(excluded)]
    records = [load_json(path) for path in sorted(paths)]
    require(len(records) == 78, "expected 78 executions, got %d" % len(records))
    by_execution = {r["execution_id"]: r for r in records}
    require(len(by_execution) == len(records), "duplicate execution id")
    counts = Counter((r["workload"], r["role"]) for r in records if not r["warmup"])
    for workload in ("randwrite-4k-qd1", "append-microprobe"):
        require(counts[workload, "baseline"] == 18, "missing baseline executions")
        require(counts[workload, "candidate"] == 9, "missing candidate executions")
        require(counts[workload, "placebo"] == 9, "missing placebo executions")
        require(sum(r["workload"] == workload and r["warmup"] for r in records) == 3,
                "wrong warmup count")

    mechanism = defaultdict(list)
    qd1_verified = 0
    append_verified = 0
    for r in records:
        eid = r["execution_id"]
        base = trials_dir / eid
        require(r["binary_sha256"] == hashes[r["role"]], "wrong binary identity: " + eid)
        if r["workload"] == "randwrite-4k-qd1":
            require(r["final_size"] == 1073741824, "wrong file size: " + eid)
        pre = load_json(Path(str(base) + ".pre-metrics.json"))
        post = load_json(Path(str(base) + ".post-metrics.json"))
        parsed = driver["parse_metrics"](Path(str(base) + ".metrics.csv"))["snapshots"]
        require(pre["boundary"] ==
                "first_complete_periodic_snapshot_after_fresh_mount_before_workload", "bad pre boundary")
        require(len(pre["snapshots"]) == 1 and len(post["snapshots"]) >= 1,
                "missing selected complete pre-workload snapshot: " + eid)
        require(len(parsed) == len(post["snapshots"]), "CSV/JSON snapshot disagreement")
        first = pre["snapshots"][0]
        last = parsed[-1]
        require(first["unix_ns"] == r["pre_snapshot_unix_ns"], "wrong pre timestamp")
        require(last["unix_ns"] == r["post_snapshot_unix_ns"], "wrong post timestamp")
        require(first["unix_ns"] <= r["start_epoch_ns"] <= r["end_epoch_ns"] <= last["unix_ns"],
                "workload outside measured process window: " + eid)
        require(driver["monotonic_metric_deltas"](first, last) == r["metric_deltas"],
                "metric deltas not re-derivable: " + eid)
        require(driver["selected_metrics"](last) == r["selected_metrics"],
                "selected metric schema not re-derivable: " + eid)
        for delta in r["metric_deltas"].values():
            if delta["type"] is None:
                require(not delta["before_present"] and not delta["after_present"],
                        "absent metric claims presence")
                require(delta["count_delta"] is None and delta["total_delta"] is None,
                        "absent metric has an invented delta")
            else:
                require(delta["after_present"], "observed metric missing after workload")
                require(delta["count_delta"] >= 0 and delta["total_delta"] >= 0,
                        "decreasing cumulative metric")

        if r["workload"] == "randwrite-4k-qd1":
            raw = load_json(Path(str(base) + ".fio.json"))
            require(len(raw["jobs"]) == 1, "wrong FIO job count")
            job = raw["jobs"][0]
            write = job["write"]
            require(job["error"] == 0, "FIO error: " + eid)
            require(write["total_ios"] == 10000, "wrong issued write count")
            require(write["io_kbytes"] == 40000 and write["io_bytes"] == 40960000,
                    "wrong issued write bytes")
            require(write["short_ios"] == 0 and write["drop_ios"] == 0, "lost I/O")
            require(write["runtime"] > 0, "non-positive FIO runtime")
            require(job["read"]["total_ios"] == job["trim"]["total_ios"] == 0,
                    "unexpected read or trim")
            require(r["fio_write"] == write, "receipt does not match raw FIO JSON")
            opts = job["job options"]
            require((opts["direct"], opts["iodepth"], opts["number_ios"]) ==
                    ("1", "1", "10000"), "wrong QD1 workload parameters")
            depth = last["summaries"].get("client.write.inflight_depth")
            require(depth is not None and depth["max"] >= 1,
                    "missing actual in-flight depth: " + eid)
            if not r["warmup"]:
                mechanism[r["role"]].append({
                    "mib_per_s": write["io_bytes"] * 1000.0 / write["runtime"] / 1048576.0,
                    "max_inflight": depth["max"],
                    "sync_flushes": r["metric_deltas"]["client.write.sync_flushes:counter"]["total_delta"],
                    "deferred_settles": r["metric_deltas"]["client.write.deferred_settles:counter"]["total_delta"],
                    "write_fh_total_delta": r["metric_deltas"]["client.write.fh.requested_bytes:summary"]["total_delta"],
                    "write_fh_call_delta": r["metric_deltas"]["client.write.fh.requested_bytes:summary"]["count_delta"],
                    "fh_rpc_mean_us": (lambda delta:
                        delta["total_delta"] / delta["count_delta"] / 1000.0
                        if delta["total_delta"] is not None and delta["count_delta"] else None)(
                            r["metric_deltas"]["client.write.fh.latency_ns:summary"]),
                })
            qd1_verified += 1
        else:
            require(r["workload"] == "append-microprobe", "unexpected workload")
            lines = Path(str(base) + ".workload.log").read_text().splitlines()
            require(len(lines) == 1 and lines[0].startswith("RESULT "), "bad append RESULT")
            fields = dict(token.split("=", 1) for token in shlex.split(lines[0])[1:])
            require(fields["mode"] == "append", "wrong append mode")
            for key in ("initial_bytes", "final_bytes", "operation_bytes", "write_calls", "iterations",
                        "operation_ns", "total_ns", "rusage_user_ns", "rusage_system_ns"):
                fields[key] = int(fields[key])
            require(fields["initial_bytes"] == 0 and fields["final_bytes"] == 67108864,
                    "wrong append final size")
            require(fields["write_calls"] == fields["iterations"] == 4096,
                    "wrong append operation count")
            require(fields["operation_bytes"] == 16384 * 4096, "wrong append payload")
            require(fields["total_ns"] == r["elapsed_ns"], "append receipt does not match raw RESULT")
            require(fields["operation_ns"] > 0 and fields["operation_ns"] <= fields["total_ns"],
                    "invalid append durations")
            require(abs(fields["operation_ns"] / fields["iterations"] -
                        float(fields["operation_ns_per_iteration"])) <= 0.001,
                    "inconsistent append per-iteration value")
            if not r["warmup"]:
                mechanism[r["role"]].append({
                    "us_per_append": fields["operation_ns"] / fields["iterations"] / 1000.0,
                    "cpu_us_per_append": (fields["rusage_user_ns"] + fields["rusage_system_ns"]) /
                                         fields["iterations"] / 1000.0,
                })
            append_verified += 1
    require(qd1_verified == append_verified == 39, "wrong raw workload receipt count")

    comparisons = [json.loads(line) for line in
                   (root / "receipts/content-comparisons.jsonl").read_text().splitlines()]
    require(len(comparisons) == 38, "wrong paired-content row count")
    checked_pairs = 0
    pair_keys = set()
    for row in comparisons:
        require(row["initial_sha256_equal"] is True and row["final_sha256_equal"] is True,
                "paired hashes differ")
        if row["pair_kind"] == "all":
            continue
        assert row["baseline_execution"] in by_execution and row["other_execution"] in by_execution
        first = by_execution[row["baseline_execution"]]
        other = by_execution[row["other_execution"]]
        require((first["workload"], first["pair_id"]) ==
                (other["workload"], other["pair_id"]), "wrong pair composition")
        expected_order = ([row["other_role"], "baseline"] if row["repetition"] % 2 == 0
                          else ["baseline", row["other_role"]])
        require(row["order"] == expected_order,
                "wrong alternating pair order: {} {} r{} {} != {}".format(
                    row["workload"], row["pair_kind"], row["repetition"],
                    row["order"], expected_order))
        pair_keys.add((row["workload"], row["pair_kind"], row["repetition"]))
        checked_pairs += 1
    require(pair_keys == {(workload, kind, rep)
                          for workload in ("randwrite-4k-qd1", "append-microprobe")
                          for kind in ("candidate", "placebo") for rep in range(1, 10)},
            "pair coverage is not two families by nine repetitions per workload")
    with (root / "receipts/trials.csv").open() as stream:
        trial_rows = list(csv.DictReader(stream))
    require(len(trial_rows) == 78 and all(row["status"] == "completed" for row in trial_rows),
            "incomplete trial ledger")

    summary = load_json(root / "summary.json")
    require(summary["status"] == "complete", "summary not complete")
    print("PAIRED_RAW_RECEIPTS_VALIDATED executions=78 qd1_raw=39 append_raw=39 measured_pairs=%d" %
          checked_pairs)
    print("METRICS rederived=78 pre_boundary=complete snapshots have count/total/min/max, never percentiles")
    print("CLEANUP complete=true errors=0 clients=0 mounts=0 owned_server=false")
    for workload in ("randwrite-4k-qd1", "append-microprobe"):
        print("COMPARISON", workload)
        for comparison, stats in summary["workloads"][workload].items():
            if comparison.startswith(("candidate_", "placebo_")):
                print("  %s median=%.6fx range=%.6f..%.6f faster=%d slower=%d outside_placebo=%s" %
                      (comparison, stats["median_speedup"], stats["min_speedup"], stats["max_speedup"],
                       stats["faster_pairs"],
                       stats["slower_pairs"],
                       summary["workloads"][workload]["noise_analysis"]
                       ["candidate_median_outside_placebo_range"]))
    def optional_median(entries, key):
        present = [entry[key] for entry in entries if entry[key] is not None]
        if not present:
            return "absent"
        return "{} (observed={}/{})".format(statistics.median(present), len(present), len(entries))

    for role in ("baseline", "candidate", "placebo"):
        q = [x for x in mechanism[role] if "mib_per_s" in x]
        print("MECHANISM randwrite-4k-qd1 role=%s MiB/s=%.3f max_inflight=%d sync_flushes=%s deferred_settles=%s write_fh_payload=%s write_fh_calls=%s fh_rpc_mean_us=%s" %
              (role, statistics.median(x["mib_per_s"] for x in q),
               max(x["max_inflight"] for x in q),
               optional_median(q, "sync_flushes"),
               optional_median(q, "deferred_settles"),
               optional_median(q, "write_fh_total_delta"),
               optional_median(q, "write_fh_call_delta"),
               optional_median(q, "fh_rpc_mean_us")))
    for role in ("baseline", "candidate", "placebo"):
        a = [x for x in mechanism[role] if "us_per_append" in x]
        print("MECHANISM append role=%s us/op=%.3f process_cpu_us/op=%.3f" %
              (role, statistics.median(x["us_per_append"] for x in a),
               statistics.median(x["cpu_us_per_append"] for x in a)))


if __name__ == "__main__":
    main(sys.argv[1])
