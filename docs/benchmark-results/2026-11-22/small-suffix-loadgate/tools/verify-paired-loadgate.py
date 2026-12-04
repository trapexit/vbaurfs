#!/usr/bin/env python3
"""Offline verifier for the current three-workload paired transport receipts."""

import argparse
import csv
import hashlib
import json
import math
import runpy
import shlex
import statistics
import sys
from collections import defaultdict
from pathlib import Path

QD1 = "randwrite-4k-qd1"
QD32 = "randwrite-4k-qd32"
APPEND = "append-microprobe"
WORKLOADS = (QD1, APPEND, QD32)
ROLES = ("baseline", "candidate", "placebo")
BASE_CLIENT = "6ae3b817a772550970778b1e1840365e35ad3fedb8849182cfd68753f3585f2d"
CANDIDATE_CLIENT = "d08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a"
SERVER = "a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0"
CLIENT_SOURCE = "f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999"
BASE_TRANSPORT_SOURCE = "f5ccb4c51bbc7dfe01b3b3dae195dfdcfa98fc67407768a4ce031e96e5a84a9c"
CANDIDATE_TRANSPORT_SOURCE = "7e573ec0c21198970870548c3a946beaa72275173d9cdbb0985b630c286e7754"
SOURCE_ARCHIVE = "072e5b70c558392b3b49cd109b20cecd8fe5d95a533be4bf2928b03d8cdfc486"
DRIVER = "405dd4db962cefdc0ec657b358c2609a69a8def36d824a95f21eb04ea60e8a7a"
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
GIB = 1024 ** 3
APPEND_BYTES = 16384 * 4096
SELECTED_METRICS = (
    "client.write.async_flushes", "client.write.sync_flushes",
    "client.write.inflight_depth", "client.write.async_bytes",
    "client.write.buffered_bytes", "client.write.buffered_chunks",
    "client.write.coalesced_bytes", "client.write.coalesced_chunks",
    "client.write.deferred_settles", "client.write.retry_before_write",
    "client.append.retry_before_write",
    "client.write.fh.accepted_bytes", "client.write.fh.requested_bytes",
    "client.write.fh.latency_ns", "client.write.fh.lock_wait_ns",
    "transport.send.direct", "transport.send.direct_deferred",
)


class VerificationError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def load_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def load_jsonl(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_executions():
    expected = []
    counter = 0
    for workload in WORKLOADS:
        for role in ROLES:
            counter += 1
            eid = "t%04d-%s-%s-r0-warmup" % (counter, workload, role)
            expected.append({
                "execution_id": eid, "workload": workload, "repetition": 0,
                "role": role, "pair_kind": "candidate",
                "pair_id": "warmup-" + workload, "warmup": True,
            })
        limit = 5 if workload == QD32 else 9
        for repetition in range(1, limit + 1):
            for kind in ("candidate", "placebo"):
                order = ["baseline", kind] if repetition % 2 else [kind, "baseline"]
                pair_id = "%s-%s-r%d-measured" % (workload, kind, repetition)
                for role in order:
                    counter += 1
                    eid = "t%04d-%s-%s-r%d-%s" % (
                        counter, workload, role, repetition, kind)
                    expected.append({
                        "execution_id": eid, "workload": workload,
                        "repetition": repetition, "role": role,
                        "pair_kind": kind, "pair_id": pair_id, "warmup": False,
                    })
    assert counter == 101
    return expected


def validate_coverage(root, invocation):
    require(invocation.get("workloads") == list(WORKLOADS),
            "current study requires QD1, append, and the new QD32 workload")
    require(invocation.get("repetitions") == 9 and
            invocation.get("qd32_repetitions") == 5,
            "expected nine short-workload and five QD32 repetitions")
    definition = invocation.get("qd32_definition")
    require(definition == {
        "number_ios": 50000, "block_bytes": 4096, "file_bytes": GIB,
        "randrepeat": 1, "norandommap": 0, "time_based": 0,
        "buffer_pattern": "0x5a", "iodepth": 32,
        "deviation": "This private variant replaces the preserved time_based, randrepeat=0, norandommap=1 definition to obtain deterministic unique offsets and byte-comparable files. Do not compare these QD32 rates with that older protocol.",
    }, "missing or incompatible deterministic QD32 definition")
    require(not (root / "failure.jsonl").exists(), "failure.jsonl is present")
    require(not list((root / "receipts/trials").glob("*.failed.json")),
            "failed execution receipts are present")
    expected = expected_executions()
    trials_dir = root / "receipts/trials"
    excluded = (".fio.json", ".pre-metrics.json", ".post-metrics.json", ".metrics.json")
    paths = sorted(path for path in trials_dir.glob("t*.json")
                   if not path.name.endswith(excluded))
    require(len(paths) == 101,
            "expected 101 executions across all three workloads, got %d" % len(paths))
    records = [load_json(path) for path in paths]
    require(len({record.get("execution_id") for record in records}) == 101,
            "duplicate execution id")
    records.sort(key=lambda record: int(record["execution_id"][1:5]))
    for index, (record, shape) in enumerate(zip(records, expected), 1):
        for key, value in shape.items():
            require(record.get(key) == value,
                    "execution shape mismatch at %s: %s" % (shape["execution_id"], key))
        require(record["execution_id"] == shape["execution_id"] and
                record["execution_id"].startswith("t%04d-" % index),
                "missing, stale, or reordered execution: %s" % shape["execution_id"])
        require(record.get("status") == "completed", "incomplete execution: " + shape["execution_id"])
        require(paths[index - 1].name == shape["execution_id"] + ".json",
                "execution filename/id mismatch: " + shape["execution_id"])
    return records


def validate_identity(root, hashes, driver_sha):
    expected = {
        "baseline": BASE_CLIENT, "candidate": CANDIDATE_CLIENT,
        "placebo": BASE_CLIENT, "server": SERVER,
        "source-archive": SOURCE_ARCHIVE, "driver.py": DRIVER,
        "baseline-source:src/client.cpp": CLIENT_SOURCE,
        "candidate-source:src/client.cpp": CLIENT_SOURCE,
        "baseline-source:src/connection_pool.cpp": BASE_TRANSPORT_SOURCE,
        "candidate-source:src/connection_pool.cpp": CANDIDATE_TRANSPORT_SOURCE,
    }
    for key, value in expected.items():
        require(hashes.get(key) == value, "incompatible identity: " + key)
    require(hashes.get("baseline-source:src/metrics.cpp") ==
            hashes.get("candidate-source:src/metrics.cpp"),
            "client metrics source differs between arms")
    require(sha256(root / "provenance/driver.py") == driver_sha == hashes["driver.py"],
            "preserved driver bytes do not match this study")
    return runpy.run_path(str(root / "provenance/driver.py"),
                          run_name="vbaurfs_offline_paired_driver")


def validate_configs(root, driver):
    configs = {}
    for role in ROLES:
        config = driver["parse_ini"]((root / "configs" / (role + ".ini")).read_text())
        driver["assert_client_config"](config)
        require(load_json(root / "configs" / (role + "-effective.json")) == config,
                "effective config and INI differ: " + role)
        configs[role] = config
    require(configs["baseline"] == configs["candidate"] == configs["placebo"],
            "effective client configurations differ")
    server = load_json(root / "configs/server-effective.json")
    require(server.get("workers") == "16", "unexpected server worker count")


def check_fio(record, base):
    raw = load_json(Path(str(base) + ".fio.json"))
    jobs = raw.get("jobs")
    require(isinstance(jobs, list) and len(jobs) == 1, "wrong FIO job count: " + record["execution_id"])
    job = jobs[0]
    require(job.get("error") == 0, "FIO error: " + record["execution_id"])
    options = job.get("job options", {})
    workload = record["workload"]
    write = job["write"]
    require(write["short_ios"] == 0 and write["drop_ios"] == 0,
            "short or dropped FIO write: " + record["execution_id"])
    require(job["read"]["total_ios"] == 0 and job["trim"]["total_ios"] == 0,
            "unexpected read or trim I/O: " + record["execution_id"])
    require(options.get("rw") == "randwrite" and options.get("bs") == "4k" and
            options.get("size") == "1g" and options.get("direct") == "1" and
            options.get("randrepeat") == "1" and
            options.get("randseed") == str(73000 + record["repetition"]) and
            options.get("buffer_pattern") == "0x5a",
            "effective random-write options differ: " + record["execution_id"])
    if workload == QD1:
        require((options.get("number_ios"), options.get("ioengine"),
                 options.get("iodepth"), options.get("norandommap"),
                 options.get("end_fsync")) == ("10000", "sync", "1", "1", "0"),
                "wrong QD1 workload parameters: " + record["execution_id"])
        require(write["total_ios"] == 10000 and write["io_kbytes"] == 40000 and
                write["io_bytes"] == 40960000 and write["runtime"] > 0,
                "incomplete QD1 I/O: " + record["execution_id"])
        require(record["performance_value"] == write["runtime"] * 1000000 and
                record["metric_name"] == "fio_write_runtime_ns" and
                record["higher_is_better"] is False,
                "QD1 performance value is not raw runtime: " + record["execution_id"])
    else:
        require(workload == QD32, "unexpected FIO workload: " + workload)
        require(options.get("number_ios") == "50000" and
                options.get("iodepth") == "32" and
                options.get("ioengine", "").startswith("external:") and
                options.get("ioengine", "").endswith("fio-libaio.so") and
                options.get("norandommap", "0") == "0" and
                options.get("time_based", "0") == "0",
                "wrong deterministic QD32 parameters: " + record["execution_id"])
        require("--norandommap=1" not in record["argv"] and
                "--time_based" not in record["argv"] and
                not any(arg.startswith("--runtime=") for arg in record["argv"]),
                "old time-based QD32 arguments found: " + record["execution_id"])
        require(write["total_ios"] == 50000 and write["io_kbytes"] == 200000 and
                write["io_bytes"] == 204800000 and write["bw_bytes"] > 0,
                "incomplete QD32 I/O: " + record["execution_id"])
        require(record["performance_value"] == write["bw_bytes"] and
                record["metric_name"] == "fio_write_bw_bytes_per_second" and
                record["higher_is_better"] is True,
                "QD32 performance value is not raw bandwidth: " + record["execution_id"])
    require(record["fio_write"] == write and record["rate_bytes_per_second"] == write["bw_bytes"],
            "FIO receipt does not match raw JSON: " + record["execution_id"])


def check_append(record, base):
    text = Path(str(base) + ".workload.log").read_text()
    require(text.count("RESULT mode=") == 1, "missing or duplicate append RESULT: " + record["execution_id"])
    result_line = next(line for line in text.splitlines() if line.startswith("RESULT "))
    fields = dict(token.split("=", 1) for token in shlex.split(result_line)[1:])
    require(fields == record["result"], "append receipt differs from raw RESULT: " + record["execution_id"])
    integer_fields = ("initial_bytes", "final_bytes", "operation_bytes", "write_calls",
                      "iterations", "block_bytes", "open_ns", "close_ns", "terminal_fsync_ns",
                      "operation_ns", "total_ns", "rusage_user_ns", "rusage_system_ns")
    numeric = {key: int(fields[key]) for key in integer_fields}
    require(fields.get("mode") == "append" and numeric["initial_bytes"] == 0 and
            numeric["final_bytes"] == APPEND_BYTES and numeric["block_bytes"] == 16384 and
            numeric["write_calls"] == numeric["iterations"] == 4096 and
            numeric["operation_bytes"] == APPEND_BYTES,
            "append size or operation count mismatch: " + record["execution_id"])
    require(0 < numeric["operation_ns"] <= numeric["total_ns"] and
            record["elapsed_ns"] == record["performance_value"] == numeric["total_ns"] and
            record["metric_name"] == "append_total_ns_including_open_write_fsync_close" and
            record["higher_is_better"] is False,
            "append timing mismatch: " + record["execution_id"])
    per_iteration = float(fields["operation_ns_per_iteration"])
    require(abs(numeric["operation_ns"] / 4096 - per_iteration) <= 0.001,
            "append per-operation timing mismatch: " + record["execution_id"])
    require(record["rate_bytes_per_second"] == APPEND_BYTES * 1e9 / numeric["total_ns"],
            "append derived rate mismatch: " + record["execution_id"])


def validate_records(root, records, hashes, driver):
    templates = load_json(root / "receipts/source-templates.json")
    require(set(templates) == {"random", "append"} and templates["append"] == EMPTY_SHA256,
            "invalid source template hashes")
    selected_metric_keys = {name + ":" + suffix
                            for name in SELECTED_METRICS for suffix in ("counter", "summary")}
    for record in records:
        eid = record["execution_id"]
        base = root / "receipts/trials" / eid
        require(record["binary_sha256"] == hashes[record["role"]], "wrong binary identity: " + eid)
        expected_initial = templates["append"] if record["workload"] == APPEND else templates["random"]
        require(record["initial_sha256"] == expected_initial, "wrong initial source: " + eid)
        require(record["final_size"] == (APPEND_BYTES if record["workload"] == APPEND else GIB),
                "wrong final file size: " + eid)
        require(record["returncode"] == 0 and
                record["start_epoch_ns"] <= record["end_epoch_ns"], "workload status/timing: " + eid)
        pre = load_json(Path(str(base) + ".pre-metrics.json"))
        post = load_json(Path(str(base) + ".post-metrics.json"))
        parsed = driver["parse_metrics"](Path(str(base) + ".metrics.csv"))["snapshots"]
        require(pre.get("boundary") ==
                "first_complete_periodic_snapshot_after_fresh_mount_before_workload" and
                pre.get("snapshot_interval_seconds") == 1,
                "bad pre-workload metric boundary: " + eid)
        require(len(pre.get("snapshots", [])) == 1 and len(parsed) >= 2 and
                post.get("snapshots") == parsed and pre["snapshots"][0] == parsed[0],
                "CSV/JSON/pre snapshot disagreement: " + eid)
        first, last = parsed[0], parsed[-1]
        require(first["unix_ns"] == record["pre_snapshot_unix_ns"] and
                last["unix_ns"] == record["post_snapshot_unix_ns"],
                "wrong metric timestamps: " + eid)
        require(first["unix_ns"] <= record["start_epoch_ns"] <=
                record["end_epoch_ns"] <= last["unix_ns"],
                "workload outside metric process boundaries: " + eid)
        require(driver["monotonic_metric_deltas"](first, last) == record["metric_deltas"],
                "metric deltas not re-derivable: " + eid)
        require(driver["selected_metrics"](last) == record["selected_metrics"],
                "selected metrics not re-derivable: " + eid)
        require(set(record["metric_deltas"]) == selected_metric_keys,
                "selected metric set mismatch: " + eid)
        for delta in record["metric_deltas"].values():
            if delta["type"] is None:
                require(not delta["before_present"] and not delta["after_present"] and
                        delta["count_delta"] is None and delta["total_delta"] is None,
                        "absent metric has invented data: " + eid)
            else:
                require(delta["after_present"] and delta["count_delta"] >= 0 and
                        delta["total_delta"] >= 0, "decreasing cumulative metric: " + eid)
        if record["role"] == "candidate":
            direct = record["metric_deltas"]["transport.send.direct:counter"]
            require(direct["type"] == "counter" and direct["total_delta"] > 0,
                    "candidate direct send did not engage: " + eid)
        if record["workload"] == APPEND:
            check_append(record, base)
        else:
            check_fio(record, base)


def derive_comparisons(records):
    by_id = {record["execution_id"]: record for record in records}
    content = []
    measured = []
    for workload in WORKLOADS:
        warm = [record for record in records if record["workload"] == workload and record["warmup"]]
        require([record["role"] for record in warm] == list(ROLES), "warmup order mismatch: " + workload)
        content.append({
            "workload": workload, "repetition": 0, "pair_kind": "all", "warmup": True,
            "order": list(ROLES),
            "initial_sha256_equal": len({record["initial_sha256"] for record in warm}) == 1,
            "final_sha256_equal": len({record["final_sha256"] for record in warm}) == 1,
            "final_sha256": {record["role"]: record["final_sha256"] for record in warm},
        })
        limit = 5 if workload == QD32 else 9
        for repetition in range(1, limit + 1):
            for kind in ("candidate", "placebo"):
                pair_id = "%s-%s-r%d-measured" % (workload, kind, repetition)
                pair = [record for record in records if record["pair_id"] == pair_id]
                require(len(pair) == 2 and {record["role"] for record in pair} ==
                        {"baseline", kind}, "bad pair composition: " + pair_id)
                baseline = next(record for record in pair if record["role"] == "baseline")
                other = next(record for record in pair if record["role"] == kind)
                require(baseline["workload"] == other["workload"] == workload and
                        baseline["repetition"] == other["repetition"] == repetition,
                        "pair workload mismatch: " + pair_id)
                first, second = pair
                expected_order = ["baseline", kind] if repetition % 2 else [kind, "baseline"]
                require([first["role"], second["role"]] == expected_order,
                        "pair does not alternate order: " + pair_id)
                equal = baseline["final_sha256"] == other["final_sha256"]
                require(equal, "final payload differs: " + pair_id)
                row = {
                    "workload": workload, "repetition": repetition, "pair_kind": kind,
                    "warmup": False, "baseline_execution": baseline["execution_id"],
                    "other_execution": other["execution_id"], "other_role": kind,
                    "order": expected_order, "initial_sha256_equal":
                        baseline["initial_sha256"] == other["initial_sha256"],
                    "final_sha256_equal": equal,
                    "baseline_final_sha256": baseline["final_sha256"],
                    "other_final_sha256": other["final_sha256"],
                }
                require(row["initial_sha256_equal"], "initial payload differs: " + pair_id)
                if other["higher_is_better"]:
                    speedup = other["performance_value"] / baseline["performance_value"]
                else:
                    speedup = baseline["performance_value"] / other["performance_value"]
                require(math.isfinite(speedup) and speedup > 0, "invalid pair speedup: " + pair_id)
                row["speedup_other_over_baseline"] = speedup
                row["log_speedup"] = math.log(speedup)
                # The content ledger records ordering and payload equality only.
                # Derived speed measurements belong in paired-comparisons.json;
                # the driver deliberately omits them from this JSONL ledger.
                content.append({key: value for key, value in row.items()
                                if key not in {"speedup_other_over_baseline", "log_speedup"}})
                measured.append(row)
    assert len(content) == 49 and len(measured) == 46
    return content, measured, by_id


def validate_ledgers(root, records, expected_content, expected_measured):
    actual_content = load_jsonl(root / "receipts/content-comparisons.jsonl")
    require(actual_content == expected_content,
            "content-comparisons.jsonl differs from raw records (expected 49 rows: 46 measured + 3 warmup)")
    require(load_json(root / "receipts/paired-comparisons.json") == expected_measured,
            "paired-comparisons.json differs from raw records")
    trial_fields = ("execution_id", "workload", "repetition", "role", "pair_kind", "pair_id",
                    "warmup", "start_epoch_ns", "end_epoch_ns", "start_utc",
                    "performance_value", "metric_name", "initial_sha256", "final_sha256", "status")
    expected_trials = [{key: record[key] for key in trial_fields} for record in records]
    require(load_jsonl(root / "receipts/trial-order.jsonl") == expected_trials,
            "trial-order.jsonl differs from execution records")
    with (root / "receipts/trials.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == 101, "trials.csv execution count")
    csv_fields = [field for field in trial_fields if field != "pair_id"]
    for row, record in zip(rows, records):
        require(list(row) == csv_fields, "trials.csv columns")
        for field in csv_fields:
            require(row[field] == str(record[field]), "trials.csv mismatch: " + record["execution_id"])


def derive_summary(measured):
    summary = {
        "schema": 1, "status": "complete", "higher_speedup_means": "other arm faster",
        "note": "Noise bands are descriptive placebo ranges, not significance tests. Metrics are fresh-process cumulative count/total/min/max, never percentiles.",
        "workloads": {},
    }
    for workload in WORKLOADS:
        result = {}
        for kind in ("candidate", "placebo"):
            rows = [row for row in measured if row["workload"] == workload and row["pair_kind"] == kind]
            speedups = [row["speedup_other_over_baseline"] for row in rows]
            logs = [row["log_speedup"] for row in rows]
            result[kind + "_vs_baseline"] = {
                "n_pairs": len(rows), "median_speedup": statistics.median(speedups),
                "min_speedup": min(speedups), "max_speedup": max(speedups),
                "faster_pairs": sum(value > 1.0 for value in speedups),
                "slower_pairs": sum(value < 1.0 for value in speedups),
                "equal_pairs": sum(value == 1.0 for value in speedups),
                "median_time_or_rate_by_repetition": {
                    str(row["repetition"]): row["speedup_other_over_baseline"] for row in rows},
                "max_absolute_placebo_log_speedup": max(abs(value) for value in logs),
            }
        candidate = result["candidate_vs_baseline"]
        placebo = result["placebo_vs_baseline"]
        result["noise_analysis"] = {
            "candidate_median_outside_placebo_range": not (
                placebo["min_speedup"] <= candidate["median_speedup"] <= placebo["max_speedup"]),
            "candidate_pairs_exceeding_placebo_max_absolute_log": sum(
                abs(row["log_speedup"]) > placebo["max_absolute_placebo_log_speedup"]
                for row in measured if row["workload"] == workload and row["pair_kind"] == "candidate"),
            "placebo_descriptive_log_noise_band": [
                -placebo["max_absolute_placebo_log_speedup"],
                placebo["max_absolute_placebo_log_speedup"]],
        }
        summary["workloads"][workload] = result
    return summary


SUMMARY_CSV_FIELDS = ("workload", "comparison", "n_pairs", "median_speedup",
                      "min_speedup", "max_speedup", "faster_pairs", "slower_pairs",
                      "equal_pairs")


def summary_csv_rows(summary, workload_order=WORKLOADS):
    rows = []
    for workload in workload_order:
        result = summary["workloads"][workload]
        for comparison in ("candidate_vs_baseline", "placebo_vs_baseline"):
            statistics_row = result[comparison]
            rows.append({
                "workload": workload, "comparison": comparison,
                **{field: str(statistics_row[field]) for field in SUMMARY_CSV_FIELDS[2:]},
            })
    return rows


def validate_summary_csv(root, summary, workload_order=WORKLOADS):
    # The current driver writes this file at the output root, not below receipts/.
    with (root / "summary.csv").open(newline="") as stream:
        reader = csv.DictReader(stream)
        require(reader.fieldnames == list(SUMMARY_CSV_FIELDS), "summary.csv columns")
        actual = list(reader)
    require(actual == summary_csv_rows(summary, workload_order),
            "summary.csv differs from independent raw-record derivation")


def validate_cleanup(root, records):
    cleanup = load_json(root / "cleanup.json")
    require(cleanup.get("complete") is True and cleanup.get("errors") == [] and
            cleanup.get("remaining_client_pids") == [] and
            cleanup.get("remaining_mounts") == [] and
            cleanup.get("remaining_owned_server") is False,
            "cleanup is incomplete")
    by_execution = defaultdict(list)
    for event in cleanup.get("cleanup_events", []):
        if "execution_id" in event:
            by_execution[event["execution_id"]].append(event)
    for record in records:
        events = by_execution[record["execution_id"]]
        require(events, "missing execution cleanup: " + record["execution_id"])
        actions = [action for event in events for action in event.get("actions", [])]
        require(any(action.get("action") == "wait" and action.get("exit_status") == 0
                    for action in actions), "client did not exit cleanly: " + record["execution_id"])
        require(all(action.get("action") != "lazy_unmount_last_resort" for action in actions),
                "lazy unmount was required: " + record["execution_id"])
    require(any(event.get("server_stop_rc") == 0 for event in cleanup["cleanup_events"]),
            "server stop was not clean")


def metric_report(records):
    rows = []
    for workload in WORKLOADS:
        for role in ROLES:
            selected = [record for record in records
                        if record["workload"] == workload and record["role"] == role]
            row = {"workload": workload, "role": role, "records_including_warmup": len(selected)}
            for metric in ("transport.send.direct", "transport.send.direct_deferred"):
                deltas = [record["metric_deltas"][metric + ":counter"] for record in selected]
                present = [delta for delta in deltas if delta["type"] is not None]
                values = {"n_present": len(present), "n_absent": len(deltas) - len(present)}
                for field in ("count_delta", "total_delta"):
                    numbers = [delta[field] for delta in present]
                    values[field] = None if not numbers else {
                        "values_in_record_order": numbers, "min": min(numbers),
                        "median": statistics.median(numbers), "max": max(numbers),
                    }
                row[metric] = values
            rows.append(row)
    return rows


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--report", type=Path, help="optional success-only JSON report")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        invocation = load_json(root / "invocation.json")
        records = validate_coverage(root, invocation)
        hashes = load_json(root / "provenance/sha256.json")
        driver = validate_identity(root, hashes, DRIVER)
        validate_configs(root, driver)
        validate_records(root, records, hashes, driver)
        expected_content, measured, _ = derive_comparisons(records)
        validate_ledgers(root, records, expected_content, measured)
        summary = derive_summary(measured)
        require(load_json(root / "summary.json") == summary,
                "summary.json differs from independent raw-record derivation")
        validate_summary_csv(root, summary)
        validate_cleanup(root, records)
        counts = {workload: sum(record["workload"] == workload for record in records)
                  for workload in WORKLOADS}
        report = {
            "schema": 1, "status": "valid", "executions": 101,
            "executions_by_workload": counts, "measured_pairs": 46,
            "content_comparison_rows": 49,
            "content_row_note": "The preserved driver writes one three-arm warmup row per workload, not separate warmup pair rows.",
            "identity": {key: hashes[key] for key in (
                "baseline", "candidate", "placebo", "server",
                "baseline-source:src/client.cpp", "candidate-source:src/client.cpp",
                "baseline-source:src/metrics.cpp", "candidate-source:src/metrics.cpp",
                "baseline-source:src/connection_pool.cpp",
                "candidate-source:src/connection_pool.cpp")},
            "recomputed_summary": summary,
            "transport_metrics": metric_report(records),
            "metric_units_note": "Deltas are cumulative counts/totals. These are not latency distributions or percentiles; absent observations are explicit.",
            "cleanup": {"complete": True, "remaining_clients": 0,
                        "remaining_mounts": 0, "remaining_owned_server": False},
        }
        if args.report:
            write_report(args.report, report)
        print("PAIRED_RAW_RECEIPTS_VALIDATED executions=101 qd1=39 append=39 qd32=23 measured_pairs=46 content_rows=49")
        print("METRICS rederived=101 candidate_direct_positive=26; direct_deferred_absence_is_explicit")
        print("CLEANUP complete=true errors=0 clients=0 mounts=0 owned_server=false")
        if args.report:
            print("REPORT " + str(args.report))
        return 0
    except (VerificationError, AssertionError, KeyError, TypeError, ValueError, OSError, csv.Error, json.JSONDecodeError) as error:
        print("PAIRED_VERIFY_FAILED: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
