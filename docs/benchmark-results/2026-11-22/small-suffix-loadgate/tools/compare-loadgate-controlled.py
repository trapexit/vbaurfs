#!/usr/bin/env python3
"""Strictly validate and compare two complete offline vbaurfs full-matrix legs."""

import argparse
import csv
import hashlib
import json
import math
import statistics
import sys
from pathlib import Path

FIO = (
    "write-buffered-1m", "read-buffered-1m", "read-direct-1m",
    "write-fsync-1m", "randread-4k-qd1", "randread-4k-qd32",
    "multi-read-1m-x4", "multi-write-1m-x4",
)
METADATA = (
    "mkdir", "create_write_close", "stat", "open_read_close", "chmod",
    "rename", "readdir", "unlink", "rmdir",
)
FIO_ARMS = ("vb", "ssh373", "ssh377", "ssh377x4", "local")
OTHER_ARMS = ("vb-uncached", "ssh377-uncached")
ALL_ARMS = FIO_ARMS + OTHER_ARMS
SSH_CACHE = ("ssh373", "ssh377", "ssh377x4")
BASE_CLIENT = "6ae3b817a772550970778b1e1840365e35ad3fedb8849182cfd68753f3585f2d"
CANDIDATE_CLIENT = "d08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a"
SERVER = "a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0"
CLIENT_SOURCE = "f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999"
BASE_TRANSPORT_SOURCE = "f5ccb4c51bbc7dfe01b3b3dae195dfdcfa98fc67407768a4ce031e96e5a84a9c"
CANDIDATE_TRANSPORT_SOURCE = "7e573ec0c21198970870548c3a946beaa72275173d9cdbb0985b630c286e7754"
GIB = 1024 ** 3
MIB = 1024 ** 2

# Expected values are per FIO job. The multi-* jobs have four jobs; all others one.
FIO_SHAPES = {
    "write-buffered-1m": {"jobs": 1, "direction": "write", "bytes": 2 * GIB, "ios": 2048,
                          "options": {"rw": "write", "bs": "1m", "size": "2g", "ioengine": "sync", "direct": "0", "end_fsync": "0", "unlink": "1"}},
    "read-buffered-1m": {"jobs": 1, "direction": "read", "bytes": 2 * GIB, "ios": 2048,
                         "options": {"rw": "read", "bs": "1m", "size": "2g", "ioengine": "sync", "direct": "0", "invalidate": "1"}},
    "read-direct-1m": {"jobs": 1, "direction": "read", "bytes": 2 * GIB, "ios": 2048,
                       "options": {"rw": "read", "bs": "1m", "size": "2g", "ioengine": "sync", "direct": "1", "invalidate": "1"}},
    "write-fsync-1m": {"jobs": 1, "direction": "write", "bytes": GIB, "ios": 1024,
                       "options": {"rw": "write", "bs": "1m", "size": "1g", "ioengine": "sync", "direct": "0", "end_fsync": "1", "unlink": "1"}},
    "randread-4k-qd1": {"jobs": 1, "direction": "read", "bytes": 40960000, "ios": 10000,
                        "options": {"rw": "randread", "bs": "4k", "size": "2g", "ioengine": "sync", "direct": "1", "number_ios": "10000", "randseed": "12345", "randrepeat": "1", "norandommap": "1"}},
    "randread-4k-qd32": {"jobs": 1, "direction": "read", "bytes": 40960000, "ios": 10000,
                         "options": {"rw": "randread", "bs": "4k", "size": "2g", "direct": "1", "iodepth": "32", "number_ios": "10000", "randseed": "12345", "randrepeat": "1", "norandommap": "1"}},
    "multi-read-1m-x4": {"jobs": 4, "direction": "read", "bytes": 512 * MIB, "ios": 512,
                         "options": {"rw": "read", "bs": "1m", "size": "512m", "ioengine": "sync", "direct": "1", "numjobs": "4", "offset_increment": "512m", "invalidate": "1"}},
    "multi-write-1m-x4": {"jobs": 4, "direction": "write", "bytes": 512 * MIB, "ios": 512,
                          "options": {"rw": "write", "bs": "1m", "size": "512m", "ioengine": "sync", "direct": "0", "numjobs": "4", "end_fsync": "0", "unlink": "1"}},
}
WARMUP_SHAPE = {"jobs": 4, "direction": "write", "bytes": 32 * MIB, "ios": 32,
                "options": {"rw": "write", "bs": "1m", "size": "32m", "ioengine": "sync", "direct": "0", "numjobs": "4", "unlink": "1"}}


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
        for chunk in iter(lambda: stream.read(MIB), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha_manifest(path):
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if len(line) < 66 or not all(character in "0123456789abcdef" for character in line[:64]):
            continue
        expected, name = line[:64], line[66:]
        require(name not in rows, "duplicate manifest path in %s: %s" % (path, name))
        rows[name] = expected
    require(rows, "empty or invalid SHA256 manifest: %s" % path)
    return rows


def unique_manifest_hash(manifest, suffix, description):
    matches = [value for name, value in manifest.items()
               if name == suffix.lstrip("/") or name.endswith(suffix)]
    require(len(matches) == 1 and len(set(matches)) == 1,
            "expected one unique %s hash" % description)
    return matches[0]


def key_values(path):
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        require(separator and key not in result, "bad key/value receipt: %s" % path)
        result[key] = value
    return result


def leg_directory(root, label):
    runtime = root / "artifacts/run" / label
    native = root / "artifacts/artifacts" / label
    legacy = root / "artifacts" / label
    if native.exists():
        require(native.is_dir() and runtime.is_dir() and not legacy.exists(),
                "ambiguous or incomplete captured-native leg %s below %s" % (label, root))
        return native, runtime, "captured-native"
    require(runtime.exists() != legacy.exists(),
            "cannot uniquely locate leg %s below %s" % (label, root))
    if runtime.exists():
        require(runtime.is_dir(), "runtime is not a directory: %s" % runtime)
        return runtime, runtime, "current"
    require(legacy.is_dir(), "legacy leg is not a directory: %s" % legacy)
    return legacy, legacy / "runtime", "legacy"


def validate_identity_and_cleanup(root, label, raw_dir, runtime, layout,
                                  expected_client, expected_transport):
    config = key_values(runtime / "config.txt")
    require(config.get("label") == label and config.get("mode") == "full" and
            config.get("metrics") == "0", "runtime config mismatch: " + label)
    client = unique_manifest_hash(sha_manifest(runtime / "client-hashes.txt"),
                                  "/base/build/vbaurfs-client", "runtime client")
    server = unique_manifest_hash(sha_manifest(runtime / "server-hashes.txt"),
                                  "/vbaurfs-server", "runtime server")
    provenance = {"runtime_client_sha256": client, "runtime_server_sha256": server,
                  "layout": layout}
    if layout == "captured-native":
        inner = raw_dir / "runtime"
        require(inner.is_dir(), "missing harness-copied inner runtime: " + label)
        for name in ("config.txt", "client-hashes.txt", "server-hashes.txt"):
            require((inner / name).read_bytes() == (runtime / name).read_bytes(),
                    "inner/outer runtime receipt differs: %s %s" % (label, name))
        outer_status = (root / "exit-status.txt").read_text().strip()
        initial = root / "provenance/initial-adapter-exit-status.txt"
        recovery_path = root / "provenance/capture-recovery.txt"
        require(outer_status in ("0", "1"),
                "captured-native outer status is neither normal 0 nor recovery 1: " + label)
        require((root / "harness-logs" / (label + ".exit-status.txt")).read_text().strip() == "0",
                "original harness status is not zero: " + label)
        if outer_status == "1":
            require(initial.is_file() and initial.read_text().strip() == "1",
                    "captured-native initial adapter failure was not preserved: " + label)
            recovery = key_values(recovery_path)
            require(recovery == {
                "initial_adapter_exit_status": "1", "original_harness_exit_status": "0",
                "workloads_rerun": "0", "receipt_capture_repaired": "yes",
                "raw_fio_receipts": "205", "raw_metadata_receipts": "40",
                "fio_job_errors": "0", "capture_layout": "artifacts/" + label + "/receipts",
                "cleanup_complete": label,
            }, "capture recovery attestation mismatch: " + label)
            all_green = False
        else:
            require(not initial.exists() and not recovery_path.exists(),
                    "normal native capture has a spurious adapter-recovery record: " + label)
            all_green = True
        require((runtime / "cleanup.txt").read_text().strip() ==
                "cleanup_complete label=" + label, "cleanup incomplete: " + label)
        provenance.update({"initial_adapter_exit_status": int(outer_status),
                           "original_harness_exit_status": 0, "workloads_rerun": 0,
                           "original_adapter_all_green": all_green})
    elif layout == "current":
        require((root / "exit-status.txt").read_text().strip() == "0" and
                (root / "harness-logs" / (label + ".exit-status.txt")).read_text().strip() == "0",
                "nonzero or missing full-run status: " + label)
        require((runtime / "cleanup.txt").read_text().strip() ==
                "cleanup_complete label=" + label, "cleanup incomplete: " + label)
    if layout in ("current", "captured-native"):
        source = sha_manifest(root / "provenance/current-client-source-and-binaries.sha256")
        source_client = unique_manifest_hash(source, "/src/client.cpp", "client.cpp source")
        metrics = unique_manifest_hash(source, "/src/metrics.cpp", "metrics.cpp source")
        transport = unique_manifest_hash(source, "/src/connection_pool.cpp", "connection_pool.cpp source")
        staged_client = unique_manifest_hash(source, "/build/vbaurfs-client", "selected client")
        staged_server_rows = sha_manifest(root / "provenance/server-binary.sha256")
        staged_server = unique_manifest_hash(staged_server_rows, "/base/vbaurfs-server", "selected server")
        tool_manifest = sha_manifest(root / "provenance/client-tool-and-binary-hashes.sha256")
        require(unique_manifest_hash(tool_manifest, "/base/build/vbaurfs-client", "runtime client copy") == client,
                "client provenance disagrees with staging: " + label)
        require(client == staged_client == expected_client, "incompatible client identity: " + label)
        require(server == staged_server == SERVER, "incompatible server identity: " + label)
        require(source_client == CLIENT_SOURCE and transport == expected_transport,
                "incompatible source identity: " + label)
        archive_rows = sha_manifest(root / "provenance/current-source.tar.sha256")
        archive_hash = next(iter(archive_rows.values()))
        require(sha256(root / "provenance/current-source.tar") == archive_hash,
                "current source archive differs from manifest: " + label)
        provenance.update({
            "client_source_sha256": source_client, "metrics_source_sha256": metrics,
            "connection_pool_source_sha256": transport, "source_archive_sha256": archive_hash,
        })
    else:
        require((root / "run" / label / "cleanup.txt").read_text().strip() ==
                "cleanup_complete label=" + label, "legacy cleanup incomplete: " + label)
    return provenance


def fio_rate(path, workload, warmup=False, job_rows=None):
    payload = load_json(path)
    jobs = payload.get("jobs")
    shape = WARMUP_SHAPE if warmup else FIO_SHAPES[workload]
    require(isinstance(jobs, list) and len(jobs) == shape["jobs"],
            "FIO job count mismatch: %s" % path)
    if job_rows is not None:
        job_rows.append(len(jobs))
    total = 0
    for job in jobs:
        require(job.get("error") == 0, "FIO job error: %s" % path)
        options = job.get("job options", {})
        expected_options = dict(shape["options"])
        if not warmup and workload == "randread-4k-qd32":
            require(options.get("ioengine", "").startswith("external:") and
                    options.get("ioengine", "").endswith("fio-libaio.so"),
                    "wrong QD32 ioengine: %s" % path)
        require(options.get("name") == ("warmup" if warmup else workload),
                "FIO effective job name mismatch: %s" % path)
        for key, value in expected_options.items():
            require(options.get(key) == value,
                    "FIO option %s mismatch in %s: %r != %r" % (key, path, options.get(key), value))
        direction = shape["direction"]
        for name in ("read", "write", "trim"):
            sample = job.get(name, {})
            require(sample.get("short_ios") == 0 and sample.get("drop_ios") == 0,
                    "short/dropped %s I/O: %s" % (name, path))
            if name != direction:
                require(sample.get("io_bytes") == 0 and sample.get("total_ios") == 0,
                        "unexpected %s I/O: %s" % (name, path))
        sample = job[direction]
        require(sample.get("io_bytes") == shape["bytes"] and
                sample.get("io_kbytes") == shape["bytes"] // 1024 and
                sample.get("total_ios") == shape["ios"] and sample.get("runtime", 0) > 0,
                "incomplete FIO I/O or timing: %s" % path)
        if "bw_bytes" in sample:
            rate = int(sample["bw_bytes"])
        else:
            rate = int(sample["bw"] * 1024)
        require(rate > 0, "nonpositive FIO rate: %s" % path)
        total += rate
    require(total > 0, "nonpositive aggregate FIO rate: %s" % path)
    return total / MIB


def metadata_values(path, label, files, directories):
    payload = load_json(path)
    require(payload.get("schema") == 1 and payload.get("status") == "ok" and
            payload.get("label") == label and payload.get("files") == files and
            payload.get("directories") == directories and
            payload.get("payloads_verified") == files and
            payload.get("payload_bytes_per_file") == 32,
            "metadata header/coverage mismatch: %s" % path)
    rows = payload.get("workloads")
    require(isinstance(rows, list) and len(rows) == len(METADATA) and
            [row.get("workload") for row in rows] == list(METADATA),
            "metadata workload set/order mismatch: %s" % path)
    expected_operations = {name: files for name in METADATA}
    expected_operations.update(mkdir=directories, rmdir=directories, readdir=directories + 1)
    result = {}
    for row in rows:
        name = row["workload"]
        expected_bytes = files * 32 if name in ("create_write_close", "open_read_close") else 0
        require(row.get("operations") == expected_operations[name] and
                row.get("bytes") == expected_bytes and row.get("seconds", 0) > 0,
                "metadata operation/byte count mismatch: %s %s" % (path, name))
        seconds = float(row["seconds"])
        rate = float(row["operations_per_second"])
        require(math.isfinite(rate) and rate > 0 and rate == row["operations"] / seconds,
                "metadata rate is not operations/seconds: %s %s" % (path, name))
        require(float(row.get("mib_per_second", -1)) == expected_bytes / MIB / seconds,
                "metadata byte-rate mismatch: %s %s" % (path, name))
        if name == "readdir":
            require(row.get("entries_verified") == files + directories,
                    "metadata directory entries not verified: %s" % path)
        else:
            require("entries_verified" not in row, "unexpected entries_verified: %s %s" % (path, name))
        result[name] = rate
    return result


def expected_trial_order():
    expected = [(arm, "warmup", 0, "warmup-%s-r0.json" % arm) for arm in FIO_ARMS]
    for repetition in range(1, 6):
        order = FIO_ARMS if repetition % 2 else tuple(reversed(FIO_ARMS))
        for arm in order:
            for workload in FIO:
                expected.append((arm, workload, repetition,
                                 "%s-%s-r%d.json" % (workload, arm, repetition)))
            expected.append((arm, "metadata", repetition, "%s-r%d.json" % (arm, repetition)))
        uncached = OTHER_ARMS if repetition % 2 else tuple(reversed(OTHER_ARMS))
        for arm in uncached:
            expected.append((arm, "metadata", repetition, "%s-r%d.json" % (arm, repetition)))
    assert len(expected) == 240
    return expected


def collect_receipts(leg_dir, label):
    root = leg_dir / "receipts"
    expected_fio = {"warmup-%s-r0.json" % arm for arm in FIO_ARMS}
    expected_fio.update("%s-%s-r%d.json" % (workload, arm, repetition)
                        for arm in FIO_ARMS for workload in FIO for repetition in range(1, 6))
    actual_fio = {path.name for path in (root / "fio").glob("*.json")}
    require(actual_fio == expected_fio,
            "FIO receipt set mismatch (expected 205 including warmups): %s" % label)
    expected_metadata = {"%s-warmup.json" % arm for arm in FIO_ARMS}
    expected_metadata.update("%s-r%d.json" % (arm, repetition)
                             for arm in ALL_ARMS for repetition in range(1, 6))
    actual_metadata = {path.name for path in (root / "metadata").glob("*.json")}
    require(actual_metadata == expected_metadata,
            "metadata receipt set mismatch (expected 40 including warmups): %s" % label)
    values = {}
    job_rows = []
    for arm in FIO_ARMS:
        fio_rate(root / "fio" / ("warmup-%s-r0.json" % arm), "warmup",
                 warmup=True, job_rows=job_rows)
        metadata_values(root / "metadata" / ("%s-warmup.json" % arm),
                        arm + "-warmup", files=100, directories=4)
        for workload in FIO:
            values[(arm, workload)] = [
                fio_rate(root / "fio" / ("%s-%s-r%d.json" % (workload, arm, repetition)),
                         workload, job_rows=job_rows)
                for repetition in range(1, 6)]
    for arm in ALL_ARMS:
        for repetition in range(1, 6):
            rates = metadata_values(root / "metadata" / ("%s-r%d.json" % (arm, repetition)),
                                    arm, files=2000, directories=40)
            for workload, rate in rates.items():
                values.setdefault((arm, "metadata." + workload), []).append(rate)
    require(len(values) == 103 and all(len(row) == 5 for row in values.values()),
            "expected 103 workload-arm metrics with five values each: " + label)
    trials = load_jsonl(root / "trial-order.jsonl")
    actual_order = [(row.get("arm"), row.get("workload"), row.get("rep"),
                     Path(row.get("output", "")).name) for row in trials]
    require(actual_order == expected_trial_order(),
            "trial order, warmup, or selected-repetition coverage mismatch: " + label)
    for row in trials:
        require(row.get("start_epoch_ns", 0) <= row.get("end_epoch_ns", -1),
                "reversed trial timestamps: " + label)
    require(len(job_rows) == 205 and sum(job_rows) == 370,
            "expected 370 validated FIO job rows: " + label)
    return values, sum(job_rows)


def collect_leg(root, label, role):
    root = root.resolve()
    raw_dir, runtime, layout = leg_directory(root, label)
    expected_client = BASE_CLIENT if role == "baseline" else CANDIDATE_CLIENT
    expected_transport = BASE_TRANSPORT_SOURCE if role == "baseline" else CANDIDATE_TRANSPORT_SOURCE
    provenance = validate_identity_and_cleanup(
        root, label, raw_dir, runtime, layout, expected_client, expected_transport)
    values, fio_job_rows = collect_receipts(raw_dir, label)
    return {"label": label, "root": str(root), "path": str(raw_dir),
            "runtime_path": str(runtime), "layout": layout,
            "provenance": provenance, "values": values,
            "receipt_counts": {"fio": 205, "fio_job_rows": fio_job_rows,
                               "metadata": 40, "trial_order_rows": 240,
                               "selected_fio": 200, "selected_metadata": 35,
                               "warmup_fio": 5, "warmup_metadata": 5}}


def stats(values):
    return {"median": statistics.median(values), "min": min(values), "max": max(values),
            "values": list(values)}


def build_report(baseline, candidate):
    bv, cv = baseline["values"], candidate["values"]
    bm = {key: statistics.median(row) for key, row in bv.items()}
    cm = {key: statistics.median(row) for key, row in cv.items()}
    table = []
    for workload in FIO + tuple("metadata." + name for name in METADATA):
        best_arm = max(SSH_CACHE, key=lambda arm: bm[(arm, workload)])
        both = [(label, arm, medians[(arm, workload)])
                for label, medians in ((baseline["label"], bm), (candidate["label"], cm))
                for arm in SSH_CACHE]
        best_label, best_any_arm, best_any = max(both, key=lambda row: row[2])
        table.append({
            "workload": workload,
            "unit": "MiB/s aggregate" if workload in FIO else "operations/s",
            "baseline_vb": stats(bv[("vb", workload)]),
            "candidate_vb": stats(cv[("vb", workload)]),
            "strongest_cached_sshfs_arm_baseline_leg": best_arm,
            "strongest_cached_sshfs_baseline_leg": bm[(best_arm, workload)],
            "strongest_cached_sshfs_any_leg": {
                "label": best_label, "arm": best_any_arm, "median": best_any},
            "candidate_over_baseline": cm[("vb", workload)] / bm[("vb", workload)],
            "candidate_over_baseline_leg_sshfs": cm[("vb", workload)] / bm[(best_arm, workload)],
            "baseline_over_baseline_leg_sshfs": bm[("vb", workload)] / bm[(best_arm, workload)],
            "candidate_over_any_leg_sshfs": cm[("vb", workload)] / best_any,
            "cached_sshfs_and_local": {
                arm: {"baseline": stats(bv[(arm, workload)]),
                      "candidate": stats(cv[(arm, workload)])}
                for arm in FIO_ARMS if arm != "vb"},
        })
    uncached = []
    for workload in METADATA:
        name = "metadata." + workload
        best_uncached = max(bm[("ssh377-uncached", name)], cm[("ssh377-uncached", name)])
        uncached.append({
            "workload": workload,
            "baseline_vb_uncached": stats(bv[("vb-uncached", name)]),
            "candidate_vb_uncached": stats(cv[("vb-uncached", name)]),
            "baseline_ssh377_uncached": stats(bv[("ssh377-uncached", name)]),
            "candidate_ssh377_uncached": stats(cv[("ssh377-uncached", name)]),
            "candidate_vb_over_baseline_ssh377":
                cm[("vb-uncached", name)] / bm[("ssh377-uncached", name)],
            "candidate_vb_over_strongest_either_leg_ssh377":
                cm[("vb-uncached", name)] / best_uncached,
        })
    report = {
        "schema": 1, "status": "valid_comparison", "repetitions": 5,
        "primary_metric_count": 17, "uncached_metric_count": 9,
        "units": {"fio": "MiB/s aggregate (sum of per-job bw_bytes; fallback bw*1024)",
                  "metadata": "operations/s"},
        "legs": [{key: leg[key] for key in ("label", "root", "path", "runtime_path",
                                            "layout", "provenance", "receipt_counts")}
                 for leg in (baseline, candidate)],
        "totals": {
            "fio_receipts_including_warmups": 410, "fio_job_rows": 740,
            "metadata_receipts_including_warmups": 80,
            "selected_fio_receipts": 400, "selected_metadata_receipts": 70,
            "warmup_fio_receipts": 10, "warmup_metadata_receipts": 10,
            "metric_values_per_leg": 515,
        },
        "descriptive_counts": {
            "candidate_above_baseline_leg_sshfs": sum(
                row["candidate_over_baseline_leg_sshfs"] > 1 for row in table),
            "baseline_above_baseline_leg_sshfs": sum(
                row["baseline_over_baseline_leg_sshfs"] > 1 for row in table),
            "candidate_above_any_leg_sshfs": sum(row["candidate_over_any_leg_sshfs"] > 1 for row in table),
            "candidate_above_baseline": sum(row["candidate_over_baseline"] > 1 for row in table),
            "uncached_candidate_above_baseline_ssh377": sum(
                row["candidate_vb_over_baseline_ssh377"] > 1 for row in uncached),
        },
        "primary": table, "uncached_metadata": uncached,
        "limits": "Five-repetition descriptive observations from chronological full legs. No significance test, universal ranking, whole-host isolation, or source/binary byte-identity conclusion is inferred. Runtime and source identifiers are preserved separately.",
    }
    return report


def render_markdown(report):
    lines = [
        "# Offline full-matrix comparison",
        "",
        "All rows below were accepted only after exact receipt coverage, FIO I/O counts/errors, metadata counts/payload verification, and trial-order validation. Medians, minima, and maxima are descriptive observations, not significance bounds.",
        "",
        "The primary cached-SSHFS reference is selected per workload in the baseline leg. The JSON also retains the stronger selection across both legs. Ratios do not affect validator success.",
        "",
        "FIO `MiB/s aggregate` is the per-trial sum of FIO-internal per-job bandwidth, converted from KiB/s. It is not the complete FIO process's aggregate `io_bytes` divided by wrapper wall time. Metadata uses operations/s. These conventions are separate from the Class A external wall-time results; a complete-trial derivation must not be silently substituted for or mixed with either original metric.",
        "",
        "| Workload | Unit | Baseline vb median [min..max] | Candidate vb median [min..max] | Baseline-leg best SSHFS | Best median | Candidate / best | Candidate / baseline |",
        "|---|---|---:|---:|---|---:|---:|---:|",
    ]
    for row in report["primary"]:
        b, c = row["baseline_vb"], row["candidate_vb"]
        lines.append("| `%s` | %s | %.6f [%.6f..%.6f] | %.6f [%.6f..%.6f] | %s | %.6f | %.6f | %.6f |" % (
            row["workload"], row["unit"], b["median"], b["min"], b["max"],
            c["median"], c["min"], c["max"], row["strongest_cached_sshfs_arm_baseline_leg"],
            row["strongest_cached_sshfs_baseline_leg"], row["candidate_over_baseline_leg_sshfs"],
            row["candidate_over_baseline"]))
    lines.extend([
        "", "## Every cached-SSHFS and local median", "",
        "These controls remain visible rather than being hidden by the per-workload reference selection.", "",
        "| Workload | Leg | ssh373 | ssh377 | ssh377x4 | local |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for row in report["primary"]:
        for leg in ("baseline", "candidate"):
            arms = row["cached_sshfs_and_local"]
            lines.append("| `%s` | %s | %.6f | %.6f | %.6f | %.6f |" % (
                row["workload"], leg, arms["ssh373"][leg]["median"],
                arms["ssh377"][leg]["median"], arms["ssh377x4"][leg]["median"],
                arms["local"][leg]["median"]))
    lines.extend([
        "", "## Separate uncached metadata control", "",
        "| Phase | Baseline vb-uncached | Candidate vb-uncached | Baseline ssh377-uncached | Candidate ssh377-uncached | Candidate vb / baseline ssh377 |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for row in report["uncached_metadata"]:
        lines.append("| `%s` | %.6f | %.6f | %.6f | %.6f | %.6f |" % (
            row["workload"], row["baseline_vb_uncached"]["median"],
            row["candidate_vb_uncached"]["median"], row["baseline_ssh377_uncached"]["median"],
            row["candidate_ssh377_uncached"]["median"], row["candidate_vb_over_baseline_ssh377"]))
    lines.extend(["", report["limits"], ""])
    return "\n".join(lines)


def write_outputs(output, report):
    require(not output.exists(), "output already exists; refusing stale success artifacts: %s" % output)
    output.mkdir(parents=True)
    temporary_json = output / "comparison.json.tmp"
    temporary_md = output / "comparison.md.tmp"
    temporary_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    temporary_md.write_text(render_markdown(report))
    temporary_json.replace(output / "comparison.json")
    temporary_md.replace(output / "comparison.md")


def write_validation(output, leg):
    require(not output.exists(), "output already exists; refusing stale success artifacts: %s" % output)
    report = {
        "schema": 1, "status": "valid_offline_structure_only",
        "performance_study": False,
        "scope": "offline-structure-only; this is a receipt/parser/identity calibration, not a performance study",
        "leg": {key: leg[key] for key in ("label", "root", "path", "runtime_path",
                                          "layout", "provenance", "receipt_counts")},
    }
    output.mkdir(parents=True)
    temporary = output / "validation.json.tmp"
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    temporary.replace(output / "validation.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", required=True, type=Path)
    parser.add_argument("--candidate-root", type=Path)
    parser.add_argument("--baseline-label", default="baseline-full")
    parser.add_argument("--candidate-label", default="candidate-final-full")
    parser.add_argument("--validate-baseline-only", action="store_true",
                        help="validate one baseline without producing comparison files")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        require(not args.output.exists(),
                "output already exists; refusing stale success artifacts: %s" % args.output)
        baseline = collect_leg(args.baseline_root, args.baseline_label, "baseline")
        if args.validate_baseline_only:
            require(args.candidate_root is None,
                    "--validate-baseline-only cannot accept a candidate root")
            write_validation(args.output, baseline)
            print("OFFLINE_STRUCTURE_ONLY baseline_receipts_validated=true fio=205 fio_job_rows=370 metadata=40 metrics=103 repetitions=5")
            if baseline["layout"] == "captured-native":
                print("ORIGINAL_ADAPTER_ALL_GREEN false_initial_status_preserved=true harness_status=0 workloads_rerun=0")
            print("OUTPUT " + str(args.output / "validation.json"))
            return 0
        require(args.candidate_root is not None,
                "--candidate-root is required unless --validate-baseline-only is used")
        candidate = collect_leg(args.candidate_root, args.candidate_label, "candidate")
        controller_layouts = ("current", "captured-native")
        if baseline["layout"] in controller_layouts and candidate["layout"] in controller_layouts:
            bp = baseline["provenance"]
            cp = candidate["provenance"]
            require(bp["client_source_sha256"] == cp["client_source_sha256"] and
                    bp["metrics_source_sha256"] == cp["metrics_source_sha256"],
                    "full-matrix client/metrics sources differ")
            require(bp["runtime_server_sha256"] == cp["runtime_server_sha256"],
                    "full-matrix servers differ")
        report = build_report(baseline, candidate)
        write_outputs(args.output, report)
        print("FULL_MATRIX_RECEIPTS_VALIDATED per_leg_fio=205 per_leg_fio_job_rows=370 per_leg_metadata=40 per_leg_metrics=103 repetitions=5")
        print("COMPARISON_RECOMPUTED primary=17 uncached_metadata=9 success_is_independent_of_relative_speed")
        print("OUTPUT " + str(args.output / "comparison.json"))
        print("OUTPUT " + str(args.output / "comparison.md"))
        return 0
    except (VerificationError, AssertionError, KeyError, TypeError, ValueError, OSError, csv.Error, json.JSONDecodeError) as error:
        print("FULL_MATRIX_VERIFY_FAILED: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
