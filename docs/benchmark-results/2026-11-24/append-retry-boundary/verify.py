#!/usr/bin/env python3
"""Offline regeneration, schema validation, self-tests, and manifest closure."""
import argparse
import csv
import difflib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import statistics
import sys
import tarfile
import tempfile
from contextlib import nullcontext
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent


class VerifyError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise VerifyError(message)


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key: " + key)
        result[key] = value
    return result


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"),
                          object_pairs_hook=reject_duplicate_keys)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise VerifyError("cannot read JSON %s: %s" % (path, error)) from error


def read_text(path, encoding="utf-8"):
    try:
        return path.read_text(encoding=encoding)
    except (OSError, UnicodeError) as error:
        raise VerifyError("cannot read %s: %s" % (path, error)) from error


def sha256(path):
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as error:
        raise VerifyError("cannot hash %s: %s" % (path, error)) from error
    return digest.hexdigest()


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def json_text(value):
    return json.dumps(value, indent=2, sort_keys=True,
                      ensure_ascii=True, allow_nan=False) + "\n"


def write_text(path, text, encoding="ascii"):
    text.encode(encoding)
    with path.open("w", encoding=encoding, newline="\n") as stream:
        stream.write(text)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    require(spec is not None and spec.loader is not None, "cannot import " + str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ANALYZER = load_module("append_retry_paired_analysis",
                       ROOT / "harness/analyze-paired-results.py")
RENDERER = load_module("append_retry_readme", ROOT / "tools/render_readme.py")


def analysis_serialization(result):
    return json_text(result)


def verify_derived(root):
    result = ANALYZER.build_analysis(root / "paired")
    expected_json = root / "analysis/paired-analysis.json"
    expected_summary = root / "analysis/analysis-summary.txt"
    require(read_json(expected_json) == result, "paired-analysis.json is stale or mismatched")
    require(read_text(expected_json, "ascii") == analysis_serialization(result),
            "paired-analysis.json serialization is noncanonical")
    summary = ANALYZER.render_summary(result)
    require(read_text(expected_summary, "ascii") == summary,
            "analysis-summary.txt is stale or mismatched")
    hash_path = root / "analysis/paired-analysis.sha256"
    expected_hashes = "".join("%s  %s\n" % (sha256(root / "analysis" / name), name)
                              for name in ("paired-analysis.json", "analysis-summary.txt"))
    require(read_text(hash_path, "ascii") == expected_hashes,
            "paired-analysis.sha256 is stale")
    expected_report = RENDERER.render(root, result)
    require(read_text(root / "README.md", "ascii") == expected_report,
            "README.md is stale or mismatched")
    return result


def parse_hash_manifest(path):
    records = {}
    for line in read_text(path, "ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([^\n]+)", line)
        require(match is not None, "malformed hash manifest row: " + str(path))
        digest, name = match.groups()
        relative = Path(name)
        require(not relative.is_absolute() and ".." not in relative.parts and
                "\\" not in name and name not in ("", "."),
                "unsafe path in hash manifest: " + name)
        require(name not in records, "duplicate path in hash manifest: " + name)
        records[name] = digest
    return records


def verify_paired_receipts(root, result):
    complete = read_json(root / "paired/driver-complete.json")
    require(complete["complete"] is True and complete["arms_completed"] == 36,
            "paired completion count mismatch")
    arms = 0
    measured_trials = 0
    warmups = 0
    backend_receipts = 0
    negative_controls = 0
    ports = set()
    reference_probe_sha = sha256(root / "harness/append-probe.cpp")
    for series in ("candidate", "placebo"):
        for side in ("a", "b"):
            for arm in result["series"][series]["arms"][side]:
                stem = "series-%s/pair-%02d/%s-%s" % (
                    series, arm["pair"], side, arm["variant"])
                metadata_path = root / "paired" / (stem + ".execution.json")
                metadata = read_json(metadata_path)
                require(metadata["raw_dir"] == stem + ".raw" and
                        (root / "paired" / metadata["raw_dir"]).is_dir(),
                        "raw_dir is not relative to paired/: " + stem)
                raw_dir = root / "paired" / metadata["raw_dir"]
                runtime = metadata["runtime"]
                require(metadata["runner"]["environment"]["VBAURFS_BENCH_RUNTIME"] == runtime,
                        "runtime binding mismatch: " + stem)
                export = read_text(raw_dir / "server-export.path").strip()
                require(export == runtime + ".server/export",
                        "server export must use runtime plus .server/export: " + stem)
                require(runtime.startswith("/dev/shm/"), "export was not in private tmpfs runtime")
                require(sha256(raw_dir / "append-probe.cpp.reference") == reference_probe_sha,
                        "probe source reference mismatch: " + stem)
                ports.add(metadata["port"])
                arms += 1
                measured_trials += len(arm["samples"])
                warmups += 1
                for suffix in ("warm", "0", "1", "2", "3"):
                    name = "vbaurfs-probe-shared-" + suffix
                    expected = "VERIFY_OK %s/%s\n" % (export, name)
                    require(read_text(raw_dir / (name + ".backend-verify.txt")) == expected,
                            "noncanonical backend payload receipt: " + stem + "/" + name)
                    backend_receipts += 1
                negative = read_text(raw_dir / "negative-control.log")
                require("payload byte mismatch" in negative and
                        "NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch" in negative,
                        "corruption negative control missing: " + stem)
                negative_controls += 1
    require(arms == 36 and measured_trials == 144 and warmups == 36,
            "paired arm/trial/warmup counts differ")
    require(backend_receipts == 180 and negative_controls == 36,
            "paired receipt counts differ")
    require(len(ports) == 36, "final execution ports are not unique per arm")
    require(len(list((root / "paired").glob("series-*/pair-*/*.execution.json"))) == 36,
            "unexpected final execution-record count")
    require(len(list((root / "paired").glob("series-*/pair-*/*.raw/shared.results.jsonl"))) == 36,
            "unexpected final trial-file count")
    require(len(list((root / "paired").glob("series-*/pair-*/*.raw/shared-warmup.json"))) == 36,
            "unexpected final warmup-file count")
    facts = RENDERER.paired_facts(root, result)
    require(facts["operations_total"] == facts["operations_per_trial"] * measured_trials and
            facts["bytes_total"] == facts["bytes_per_trial"] * measured_trials,
            "derived write operation/byte totals overflow or mismatch")
    return {
        "completed_arms": arms,
        "measured_trial_records": measured_trials,
        "warmups": warmups,
        "backend_payload_receipts": backend_receipts,
        "corruption_negative_controls_rejected": negative_controls,
        "unique_execution_ports": len(ports),
        "writers_per_trial": facts["writers"],
        "records_per_writer": facts["records"],
        "record_bytes": facts["record_size"],
        "append_calls_per_trial": facts["operations_per_trial"],
        "bytes_per_trial": facts["bytes_per_trial"],
        "measured_append_calls": facts["operations_total"],
        "measured_append_bytes": facts["bytes_total"],
        "raw_dir_relative_to": "paired/",
        "server_export_runtime_suffix": ".server/export",
    }


def verify_source_and_binaries(root):
    identities_path = root / "source/identities.json"
    identities = read_json(identities_path)
    baseline_info = identities["baseline_source"]
    candidate_info = identities["candidate_source"]
    archive = root / baseline_info["archive"]
    require(sha256(archive) == baseline_info["archive_sha256"], "baseline archive hash mismatch")
    baseline_manifest_path = root / baseline_info["source_manifest"]
    candidate_manifest_path = root / candidate_info["source_manifest"]
    require(sha256(baseline_manifest_path) == baseline_info["source_manifest_sha256"],
            "baseline source manifest identity mismatch")
    require(sha256(candidate_manifest_path) == candidate_info["source_manifest_sha256"],
            "candidate source manifest identity mismatch")
    baseline_manifest = parse_hash_manifest(baseline_manifest_path)
    candidate_manifest = parse_hash_manifest(candidate_manifest_path)
    require(len(baseline_manifest) == baseline_info["source_file_count"] and
            len(candidate_manifest) == candidate_info["source_file_count"],
            "source file count mismatch")
    require(set(baseline_manifest) == set(candidate_manifest), "candidate path set differs")
    changed = sorted(name for name in baseline_manifest
                     if baseline_manifest[name] != candidate_manifest[name])
    require(changed == ["src/client.cpp"] == candidate_info["changed_paths_against_baseline"],
            "candidate is not a src/client.cpp-only change")
    baseline_bytes = {}
    with tarfile.open(str(archive), "r:") as stream:
        members = stream.getmembers()
        require(all(member.isfile() for member in members), "archive contains non-file members")
        require(len(members) == len(baseline_manifest), "archive source count mismatch")
        for member in members:
            relative = Path(member.name)
            require(not relative.is_absolute() and ".." not in relative.parts and
                    relative.parts[0] == "baseline-source" and len(relative.parts) > 1,
                    "unsafe archive path: " + member.name)
            name = relative.relative_to("baseline-source").as_posix()
            require(name not in baseline_bytes and name in baseline_manifest,
                    "unexpected archive member: " + name)
            require(not any(part in (".git", "build") for part in Path(name).parts),
                    "excluded VCS/build output entered source archive")
            extracted = stream.extractfile(member)
            require(extracted is not None, "cannot extract " + member.name)
            data = extracted.read()
            baseline_bytes[name] = data
            require(sha_bytes(data) == baseline_manifest[name],
                    "archived source hash mismatch: " + name)
    require(set(baseline_bytes) == set(baseline_manifest), "archive is missing source files")
    require(baseline_info["client_cpp_sha256"] == baseline_manifest["src/client.cpp"],
            "baseline client source identity mismatch")
    candidate_path = root / candidate_info["client_cpp"]
    require(sha256(candidate_path) == candidate_info["client_cpp_sha256"] ==
            candidate_manifest["src/client.cpp"], "candidate client source identity mismatch")
    expected_diff = "".join(difflib.unified_diff(
        baseline_bytes["src/client.cpp"].decode("utf-8").splitlines(keepends=True),
        candidate_path.read_text(encoding="utf-8").splitlines(keepends=True),
        fromfile="a/src/client.cpp", tofile="b/src/client.cpp", n=3))
    diff_path = root / candidate_info["normalized_diff"]
    diff = read_text(diff_path, "ascii")
    require(diff == expected_diff and sha256(diff_path) == candidate_info["normalized_diff_sha256"],
            "normalized source diff mismatch")
    require(len(re.findall(r"^@@ ", diff, re.MULTILINE)) == 1,
            "normalized source diff does not have exactly one hunk")
    require("-        std::this_thread::sleep_for(std::chrono::milliseconds(1));" in diff and
            "+        std::this_thread::sleep_for(std::chrono::microseconds(50));" in diff and
            'metric_count("client.append.retry_before_write",1);' in diff,
            "append pacing change is not the expected one line")
    candidate_text = candidate_path.read_text(encoding="utf-8")
    require(candidate_text.count("std::this_thread::sleep_for(std::chrono::microseconds(50));") == 1 ==
            candidate_info["append_retry_microseconds_50_line_count"],
            "unexpected 50 microsecond sleep count")
    require('metric_count("client.write.retry_before_write",1);\n'
            '                std::this_thread::sleep_for(std::chrono::milliseconds(1));'
            in candidate_text and candidate_info["ordinary_write_retry_milliseconds_1_preserved"] is True,
            "ordinary write retry was changed")
    binary_expected = {
        "vbaurfs-client-baseline": ANALYZER.BASELINE_CLIENT_SHA,
        "vbaurfs-client-candidate": ANALYZER.CANDIDATE_CLIENT_SHA,
        "vbaurfs-server-frozen": ANALYZER.SERVER_SHA,
    }
    for name, expected in binary_expected.items():
        record = identities["binaries"][name]
        path = root / record["path"]
        require(path.is_file() and not path.is_symlink(), "missing captured binary: " + name)
        require(sha256(path) == record["sha256"] == expected,
                "captured executable identity mismatch: " + name)
    server_identity = identities["input_server_byte_identity"]
    require(server_identity["baseline_and_control_cmp_identical"] is True and
            server_identity["baseline_server_sha256"] == server_identity["control_server_sha256"] ==
            ANALYZER.SERVER_SHA, "input server comparison receipt mismatch")
    for group in ("harness", "build_logs"):
        for unused_name, record in identities[group].items():
            require(sha256(root / record["path"]) == record["sha256"],
                    "identity mismatch for " + record["path"])
    recipe = read_json(root / "paired/recipe.json")
    require(sha256(root / "harness/run-baseline.sh") == recipe["runner_sha256"],
            "recipe runner_sha256 does not match copied runner")
    require((root / "harness/analyze-paired-results.py").read_bytes() ==
            (ROOT / "harness/analyze-paired-results.py").read_bytes(),
            "analyzer import is not the preserved analyzer")
    mount_text = read_text(root / "harness/run-mount-phase.sh", "ascii")
    for option in ("--min-connections 1", "--max-connections 1", "--direct-write",
                   "--readdir-cache false", "--attr-timeout 0", "--entry-timeout 0",
                   "--metadata-cache-timeout 0", "--idle-connection-timeout 0"):
        require(mount_text.count(option) == 2, "mount option is not identical on both mounts: " + option)
    runner_text = read_text(root / "harness/run-baseline.sh", "ascii")
    require('readlink "/proc/$pid/exe"' in runner_text and
            'ss -ltnp "sport = :$port" | grep -Fq "pid=$pid,"' in runner_text and
            "owned_listener=yes" in runner_text,
            "owned executable/listener readiness check is absent")
    require('kill -TERM "$pid"' in runner_text and 'OWNED_SERVER_STOPPED pid=$pid port=$port' in runner_text,
            "recorded-PID server stop checks are absent")
    control_log = read_text(root / "build-logs/control-client-build-lab.log", "ascii")
    candidate_log = read_text(root / "build-logs/candidate-build.log", "ascii")
    require("g++ (GCC) 11.5.0" in control_log and
            control_log.count(ANALYZER.BASELINE_CLIENT_SHA) == 2 and
            "CLIENT_CONTROL_BYTE_IDENTICAL=yes" in control_log,
            "unchanged control build receipt mismatch")
    require("-c src/client.cpp -o build/.objs/client.o" in candidate_log and
            "build/vbaurfs-client" in candidate_log and "VBAURFS_EARLY_PUBLISH" not in candidate_log,
            "candidate one-file build receipt mismatch")
    return {
        "baseline_source_files": len(baseline_manifest),
        "candidate_changed_paths": changed,
        "candidate_diff_hunks": 1,
        "source_archive_sha256": baseline_info["archive_sha256"],
        "baseline_client_sha256": ANALYZER.BASELINE_CLIENT_SHA,
        "candidate_client_sha256": ANALYZER.CANDIDATE_CLIENT_SHA,
        "frozen_server_sha256": ANALYZER.SERVER_SHA,
        "identities_sha256": sha256(identities_path),
        "recipe_runner_binding": True,
        "ordinary_write_retry_preserved": True,
    }


def exploratory_expected(path):
    modes = ("single", "shared", "separate")
    trials = {}
    retries = {}
    for mode in modes:
        lines = read_text(path / (mode + ".results.jsonl")).splitlines()
        require(len(lines) == 4, "exploratory phase does not have four records: " + mode)
        rows = []
        for expected_rep, line in enumerate(lines):
            record = json.loads(line, object_pairs_hook=reject_duplicate_keys)
            require(record["phase"] == mode and record["rep"] == expected_rep,
                    "exploratory phase/repetition mismatch")
            trial = record["trial"]
            writers = 1 if mode == "single" else 2
            require(trial["mode"] == mode and trial["writers"] == writers and
                    trial["records_per_writer"] == 1024 and type(trial["wall_ns"]) is int and
                    trial["wall_ns"] > 0, "invalid exploratory workload")
            rows.append({"bytes": writers * 1024 * 16384, "wall_ns": trial["wall_ns"]})
        trials[mode] = rows
        total = 0
        for client in ("a", "b"):
            with (path / ("%s-client-%s.log" % (mode, client))).open(newline="") as stream:
                for row in csv.reader(stream):
                    if row and row[0] == "counter" and row[1] == "client.append.retry_before_write":
                        total += int(row[3])
        retries[mode] = total
    require(retries["shared"] > 0, "exploratory shared mode has no append contention")
    export = read_text(path / "server-export.path").strip()
    receipts = 0
    for mode in modes:
        for suffix in ("warm", "0", "1", "2", "3"):
            name = "vbaurfs-probe-%s-%s" % (mode, suffix)
            require(read_text(path / (name + ".backend-verify.txt")).strip() ==
                    "VERIFY_OK %s/%s" % (export, name), "exploratory backend receipt mismatch")
            receipts += 1
            if mode == "separate":
                require(read_text(path / (name + ".other.backend-verify.txt")).strip() ==
                        "VERIFY_OK %s/%s.other" % (export, name),
                        "exploratory other-file backend receipt mismatch")
                receipts += 1
    require("NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch" in
            read_text(path / "negative-control.log"), "exploratory negative control did not reject")
    operations = {"single": 5 * 1024, "shared": 2 * 5 * 1024,
                  "separate": 2 * 5 * 1024}
    rows = {}
    for mode, samples in trials.items():
        rates = [(sample["bytes"] / 1048576) * (1e9 / sample["wall_ns"])
                 for sample in samples]
        rows[mode] = {
            "samples": samples,
            "rates_mib_s": rates,
            "median_wall_ns": statistics.median(sample["wall_ns"] for sample in samples),
            "median_mib_s": statistics.median(rates),
            "minimum_mib_s": min(rates),
            "maximum_mib_s": max(rates),
            "retry_before_write": retries[mode],
            "retries_per_1000_calls_including_warmup": retries[mode] * 1000 / operations[mode],
        }
    output = {
        "scope": "Frozen two-mount 16 KiB O_APPEND consumers; timing excludes file creation and verification, includes write/close/join.",
        "measured_repetitions_per_phase": 4,
        "warmups": "One untimed warmup per mount phase; retries include warmup and measured operations.",
        "throughput_derivation": "(verified bytes / 1048576) * 1000000000 / raw_wall_ns; the auxiliary probe-displayed rate field is not used.",
        "rows": rows,
    }
    return output, receipts


def verify_exploratory(root):
    measured = 0
    warmups = 0
    receipts = 0
    for name in ("baseline", "candidate"):
        path = root / "exploratory" / name
        expected, receipt_count = exploratory_expected(path)
        preserved = read_json(path / "analysis.json")
        require(preserved == expected, "exploratory analysis mismatch: " + name)
        require(read_text(path / "analysis.json") == json_text(expected),
                "exploratory analysis serialization differs: " + name)
        measured += 12
        warmups += len(list(path.glob("*-warmup.json")))
        receipts += receipt_count
    require(measured == 24 and warmups == 6 and receipts == 40,
            "exploratory evidence counts mismatch")
    candidate_client = root / "exploratory/candidate/client.cpp"
    require(candidate_client.read_bytes() == (root / "source/candidate-client.cpp").read_bytes(),
            "exploratory candidate source snapshot differs")
    raw_diff = read_text(root / "exploratory/candidate/candidate-source-change.diff", "ascii")
    require("-        std::this_thread::sleep_for(std::chrono::milliseconds(1));" in raw_diff and
            "+        std::this_thread::sleep_for(std::chrono::microseconds(50));" in raw_diff,
            "exploratory candidate source diff differs")
    return {
        "roots": ["baseline", "candidate"],
        "measured_trial_records_excluded_from_promotion": measured,
        "warmups_excluded_from_promotion": warmups,
        "backend_payload_receipts": receipts,
        "analysis_json_rederived": True,
    }


def verify_startup(root):
    path = root / "diagnostics/startup"
    require(not (path / "driver-complete.json").exists(),
            "failed startup must not have a fabricated completion record")
    executions = list(path.glob("series-*/pair-*/*.execution.json"))
    require(len(executions) == 1, "failed startup must preserve exactly one execution record")
    metadata = read_json(executions[0])
    require(metadata["runner"]["exit_code"] == 1 and metadata["runner"]["status"] == "failed",
            "failed startup execution is not marked failed")
    require(not list(path.glob("series-*/pair-*/*.raw/shared.results.jsonl")) and
            not list(path.glob("series-*/pair-*/*.raw/shared-warmup.json")),
            "failed startup must not contain measured timing records")
    failed_raw = path / metadata["raw_dir"]
    require("listen: Address already in use" in read_text(failed_raw / "failed-server.log"),
            "failed server listen error is absent")
    for client in ("a", "b"):
        require("authentication failed: server rejected the auth token" in
                read_text(failed_raw / ("failed-client-%s.log" % client)),
                "failed client authentication record is absent")
    attribution = read_text(path / "port-attribution.txt", "ascii")
    port_match = re.search(r"PORT_(\d+)_LISTENERS", attribution)
    listener_match = re.search(r'vbaurfs-server",pid=(\d+),fd=', attribution)
    recorded = re.findall(r"^RECORDED_PID (\d+)$", attribution, re.MULTILINE)
    require(port_match is not None and listener_match is not None and len(recorded) == 2,
            "startup port/listener attribution is incomplete")
    port = int(port_match.group(1))
    stale_pid = listener_match.group(1)
    require(recorded[0] == stale_pid and recorded[1] != stale_pid and "not_running" in attribution,
            "new/stale startup PID attribution mismatch")
    cmdline = re.search(r"^cmdline=([^\n]+)$", attribution, re.MULTILINE)
    require(cmdline is not None and stale_pid != "", "stale PID/cmdline is empty")
    executable = cmdline.group(1).split()[0]
    require("candidate50us1" in executable and attribution.count(executable) >= 2,
            "stale server argv0/runtime identity is absent")
    cleanup = read_text(path / "stale-server-cleanup.log", "ascii")
    terminate = 'OWNED_STALE_SERVER_TERMINATE pid=%s executable=%s' % (stale_pid, executable)
    stopped = "OWNED_STALE_SERVER_STOPPED pid=%s" % stale_pid
    require(terminate in cleanup and stopped in cleanup,
            "owned stale server verified-stop receipt mismatch")
    final_ports = set()
    for execution in (root / "paired").glob("series-*/pair-*/*.execution.json"):
        final_ports.add(read_json(execution)["port"])
    require(port not in final_ports, "failed startup port collides with final measured ports")
    return {
        "failed_execution_records": len(executions),
        "measured_trial_records": 0,
        "driver_complete_records": 0,
        "listen_port": port,
        "stale_listener_pid": int(stale_pid),
        "stale_executable_basename": Path(executable).name,
        "stale_executable_runtime_marker": "candidate50us1",
        "argv0_identity_checked_before_stop": True,
        "verified_stop_recorded": True,
        "failed_port_absent_from_final_ports": True,
    }


def verify_additional_verification(root):
    path = root / "diagnostics/additional-verification"
    identity = read_text(path / "deferred-candidate-local-identity.txt", "ascii")
    log = read_text(path / "deferred-candidate-local-test.log", "ascii")
    require("/control-client-build/build/vbaurfs-client" in identity and
            "/control-client-build/build/vbaurfs-server" in identity,
            "additional test did not use the isolated control-client-build binaries")
    require(re.search(r"^%s  .*/control-client-build/build/vbaurfs-client$" %
                      ANALYZER.CANDIDATE_CLIENT_SHA, identity, re.MULTILINE) is not None and
            re.search(r"^%s  .*/control-client-build/build/vbaurfs-server$" %
                      ANALYZER.SERVER_SHA, identity, re.MULTILINE) is not None,
            "additional test binary identities differ from the paired candidate")
    candidate_source_sha = sha256(root / "source/candidate-client.cpp")
    require(re.search(r"^%s  .*/control-client-build/src/client.cpp$" % candidate_source_sha,
                      identity, re.MULTILINE) is not None and
            "frozen-candidate-source-snapshot=byte-identical" in identity and
            "frozen-manifest-check" in identity and
            "explicit-test-environment" in identity and
            re.search(r"^test-root=/dev/shm/vbaurfs-deferred-candidate\.[^\s]+$",
                      identity, re.MULTILINE) is not None,
            "additional test source/environment identity is incomplete")
    lines = log.splitlines()
    pass_lines = [line for line in lines if line.startswith("PASS:")]
    expected_prefixes = (
        "PASS: reader on another fd sees every returned write",
        "PASS: close leg: async write failure reported at close",
        "PASS: later-write leg: async write failure reported at later write",
        "PASS: fsync leg: async write failure reported at fsync",
        "PASS: overlap: return-before-response=False",
        "PASS: overlap: fsync and readback preserved ordered bytes",
        "PASS: disjoint: return-before-response=True",
        "PASS: disjoint: fsync and readback preserved ordered bytes",
        "PASS: O_SYNC: write waited while the server could not respond",
        "PASS: O_SYNC: payload survived fsync and readback",
        "PASS: O_DSYNC: write waited while the server could not respond",
        "PASS: O_DSYNC: payload survived fsync and readback",
    )
    require(len(lines) == len(expected_prefixes) + 1 and len(pass_lines) == len(expected_prefixes),
            "additional functional test does not have the expected twelve PASS lines")
    for line, prefix in zip(pass_lines, expected_prefixes):
        require(line.startswith(prefix), "additional functional test case mismatch: " + line)
    teardown = "TEARDOWN: both clients and server reaped; no fixture mount remains"
    require(lines[-1] == teardown and not any(line.startswith("FAIL") for line in lines),
            "additional functional test teardown/failure state mismatch")
    return {
        "functional_pass_lines": len(pass_lines),
        "performance_trials": 0,
        "candidate_client_sha256": ANALYZER.CANDIDATE_CLIENT_SHA,
        "frozen_server_sha256": ANALYZER.SERVER_SHA,
        "candidate_source_sha256": candidate_source_sha,
        "teardown_receipt": teardown,
        "promotion_changed": False,
    }


def verify_cleanup(root):
    path = root / "diagnostics/cleanup"
    validation = read_json(path / "lab-cleanup-validation.json")
    client = read_json(path / "lab-cleanup-client.json")
    post = read_json(path / "lab-cleanup-client-post.json")
    server = read_json(path / "lab-cleanup-server.json")
    for record, kind in ((client, "client"), (post, "client"), (server, "server")):
        require(record["kind"] == kind and record["status"] == "CLEAN" and
                record["issues"] == [] and record["same_uid_listeners"] == [],
                "cleanup record is not clean for " + kind)
    executions = [read_json(item) for item in
                  (root / "paired").glob("series-*/pair-*/*.execution.json")]
    final_runtimes = {item["runtime"] for item in executions}
    final_ports = {item["port"] for item in executions}
    exploratory_roots = set()
    for name in ("baseline", "candidate"):
        export = read_text(root / "exploratory" / name / "server-export.path").strip()
        exploratory_roots.add(str(Path(export).parent))
    expected_absent_servers = {runtime + ".server" for runtime in final_runtimes} | exploratory_roots
    exploratory_clients = {item[:-len(".server")] + ".client" for item in exploratory_roots}
    expected_absent_clients = {runtime + ".client" for runtime in final_runtimes} | exploratory_clients
    require(set(server["absent_runtime_roots"]) == expected_absent_servers and
            set(post["absent_runtime_roots"]) == expected_absent_clients,
            "cleanup absent-root list differs from measured/exploratory runtimes")
    startup_execution = next((root / "diagnostics/startup").glob(
        "series-*/pair-*/*.execution.json"))
    startup_runtime = read_json(startup_execution)["runtime"]
    require(validation["client_followup_roots_seen_and_removed"] ==
            [startup_runtime + ".client"], "failed-startup client cleanup target mismatch")
    expected_targets = len(executions) + len(exploratory_roots) + 1
    require(client["asserted_targets"] == post["asserted_targets"] ==
            server["asserted_targets"] == validation["verified_known_server_pid_count"] ==
            server["checked_server_pids"] == expected_targets,
            "cleanup target/PID count mismatch")
    require(client["checked_server_pids"] == post["checked_server_pids"] == 0,
            "client cleanup unexpectedly checked server PIDs")
    expected_initial = expected_targets - 1
    require(client["runtime_roots_removed"] == validation["client_initial_roots_removed"] ==
            expected_initial and post["runtime_roots_removed"] == 1 and
            post["runtime_roots_seen"] == 1 and server["runtime_roots_removed"] ==
            validation["server_roots_removed"] == 1,
            "cleanup remove/followup count mismatch")
    require(validation["status"] == "CLEAN" and
            validation["client_followup_absent_root_count"] == expected_initial and
            validation["server_absent_root_count"] == expected_initial and
            validation["server_roots_seen"] == 1,
            "cleanup validation summary mismatch")
    require(client["listening_ports_checked"] == post["listening_ports_checked"] ==
            server["listening_ports_checked"] == len(final_ports) + 1,
            "cleanup listening-port count mismatch")
    other = validation["other_uid_listeners_untouched"]
    require(bool(other) and other == client["other_uid_listeners"] == post["other_uid_listeners"] and
            all(item["same_uid"] is False for item in other),
            "different-UID listener preservation record mismatch")
    return {
        "receipt_scope": "historical cleanup records only; no live probes",
        "status": validation["status"],
        "verified_server_pid_count": expected_targets,
        "listening_ports_checked": len(final_ports) + 1,
        "initial_client_roots_removed": expected_initial,
        "followup_client_roots_removed": post["runtime_roots_removed"],
        "server_roots_removed": server["runtime_roots_removed"],
        "other_uid_listeners_left_untouched": len(other),
    }


def check_ascii_and_links(root, require_closure_links):
    for relative in ("README.md", "verify.py", "tools/render_readme.py",
                     "source/identities.json", "source/candidate-client.diff",
                     "analysis/paired-analysis.json", "analysis/analysis-summary.txt",
                     "analysis/paired-analysis.sha256"):
        read_text(root / relative, "ascii")
    for path in root.rglob("*"):
        require(not path.is_symlink(), "symlinks are not admitted: " + str(path))
    require(not any(path.is_file() and path.name == "auth.token" for path in root.rglob("*")),
            "authentication token file entered the bundle")
    report = read_text(root / "README.md", "ascii")
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", report):
        if "://" in target or target.startswith("#"):
            continue
        if not require_closure_links and target in ("verification.json", "SHA256SUMS"):
            continue
        require((root / target).exists(), "broken README relative link: " + target)
    return True


def iter_artifact_files(root):
    result = []
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        require(not any(part == "__pycache__" for part in relative.parts),
                "__pycache__ entered the bundle")
        require(path.suffix != ".pyc", "Python bytecode entered the bundle")
        if path.is_dir():
            continue
        require(path.is_file() and not path.is_symlink(), "non-regular artifact: " + str(path))
        if relative.as_posix() != "SHA256SUMS":
            result.append(path)
    return sorted(result, key=lambda path: path.relative_to(root).as_posix())


def manifest_text(root):
    return "".join("%s  %s\n" % (sha256(path), path.relative_to(root).as_posix())
                   for path in iter_artifact_files(root))


def verify_existing_manifest(root):
    path = root / "SHA256SUMS"
    require(path.is_file(), "SHA256SUMS is missing")
    require(read_text(path, "ascii") == manifest_text(root),
            "SHA256SUMS is stale or incomplete")
    return len(iter_artifact_files(root))


def build_record(root):
    result = verify_derived(root)
    paired = verify_paired_receipts(root, result)
    source = verify_source_and_binaries(root)
    exploratory = verify_exploratory(root)
    startup = verify_startup(root)
    additional = verify_additional_verification(root)
    cleanup = verify_cleanup(root)
    check_ascii_and_links(root, False)
    promotion = result["promotion"]
    require(not promotion["qualifying_gain_demonstrated"] and
            promotion["decision"] == "no demonstrated qualifying gain" and
            result["scope"]["earlier_exploratory_blocks_included"] is False,
            "paired decision/scope mismatch")
    return {
        "schema_version": 1,
        "bundle": "append-retry-boundary",
        "analysis": {
            "paired_analysis_sha256": sha256(root / "analysis/paired-analysis.json"),
            "analysis_summary_sha256": sha256(root / "analysis/analysis-summary.txt"),
            "readme_sha256": sha256(root / "README.md"),
            "decision": promotion["decision"],
            "qualifying_gain_demonstrated": promotion["qualifying_gain_demonstrated"],
            "observed": promotion["observed"],
            "criteria": promotion["criteria"],
            "production_disposition": "not promoted; production source/default unchanged",
        },
        "paired": paired,
        "source_and_binaries": source,
        "exploratory": exploratory,
        "startup": startup,
        "additional_verification": additional,
        "cleanup": cleanup,
        "offline_only": True,
        "readme_links_and_ascii_checked": True,
    }


def replace_once(path, old, new):
    text = read_text(path)
    require(text.count(old) == 1, "self-test mutation anchor is not unique: " + str(path))
    replacement = text.replace(old, new, 1)
    path.unlink()
    write_text(path, replacement, "utf-8")


def expect_rejection(case, destination, path, old, new, expected_error):
    replace_once(path, old, new)
    try:
        verify_derived(destination)
    except (ANALYZER.EvidenceError, VerifyError) as error:
        require(expected_error in str(error),
                "%s rejected for the wrong reason: %s" % (case, error))
        return {"case": case, "rejected": True, "error_type": type(error).__name__}
    raise VerifyError("negative self-test falsely accepted: " + case)


def self_tests(root):
    results = []
    schema_results = []
    # Scratch belongs to the invoking operator, not the bundle. Do not delete it.
    with nullcontext(tempfile.mkdtemp(prefix="append-retry-boundary-selftest-")) as temporary:
        temporary_root = Path(temporary)
        modern = temporary_root / "modern-retry-totals.txt"
        legacy = temporary_root / "legacy-retry-totals.txt"
        write_text(modern, "RETRY_TOTALS mode=shared retries=7\n")
        write_text(legacy, "RETRY_TOTALS single=0 shared_same_file=7 separate_files=0\n")
        ANALYZER.validate_retry_totals(modern, 3, 4)
        ANALYZER.validate_retry_totals(legacy, 3, 4)
        schema_results = ["modern_accepted", "legacy_accepted"]
        destination = temporary_root / "mutated-bundle"
        destination.mkdir()
        # Unchanged files are read-only-by-convention symlink inputs. Every
        # mutation unlinks its mirror path first, so no bundle file is modified.
        for directory in ("paired", "analysis", "harness"):
            shutil.copytree(str(root / directory), str(destination / directory),
                            copy_function=os.symlink)
        for relative in ("README.md", "source/candidate-client.diff",
                         "diagnostics/startup/port-attribution.txt",
                         "diagnostics/startup/stale-server-cleanup.log",
                         "diagnostics/additional-verification/deferred-candidate-local-test.log",
                         "diagnostics/cleanup/lab-cleanup-validation.json"):
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(root / relative), str(target))
        verify_derived(destination)
        cases = ("report_median", "hashed_raw_record", "execution_port", "retry_summary")
        for case in cases:
            if case == "report_median":
                target = destination / "README.md"
                analysis = read_json(destination / "analysis/paired-analysis.json")
                median = analysis["series"]["candidate"]["a"]["median_mib_per_second"]
                old = "%.9f" % median
                new = "%.9f" % (median + 0.000000001)
                expected_error = "README.md is stale or mismatched"
            elif case == "hashed_raw_record":
                target = destination / "paired/series-candidate/pair-00/a-baseline.raw/shared.results.jsonl"
                lines = read_text(target).splitlines()
                first = json.loads(lines[0])
                old = '"wall_ns":%d' % first["trial"]["wall_ns"]
                new = '"wall_ns":%d' % (first["trial"]["wall_ns"] + 1)
                expected_error = "paired-analysis.json is stale or mismatched"
            elif case == "execution_port":
                target = destination / "paired/series-candidate/pair-00/a-baseline.execution.json"
                metadata = read_json(target)
                old = '"port": %d,' % metadata["port"]
                new = '"port": %d,' % (metadata["port"] + 1000)
                expected_error = "paired port identity mismatch"
            else:
                target = destination / "paired/series-candidate/pair-00/a-baseline.raw/retry-totals.txt"
                text = read_text(target).strip()
                match = re.fullmatch(r"RETRY_TOTALS mode=shared retries=(\d+)", text)
                require(match is not None, "modern retry summary is absent for self-test")
                old = text
                new = "RETRY_TOTALS mode=shared retries=%d" % (int(match.group(1)) + 1)
                expected_error = "does not match mounted-client counters"
            results.append(expect_rejection(case, destination, target, old, new, expected_error))
            original = root / target.relative_to(destination)
            target.unlink()
            os.symlink(str(original), str(target))
        verify_derived(destination)
    verify_derived(root)
    return {"negative_controls": results, "retry_summary_schemas": schema_results,
            "disposable_mirror_before_and_after_accepted": True,
            "original_revalidated_after_mutations": True}


def write_analysis(root, result):
    write_text(root / "analysis/paired-analysis.json", analysis_serialization(result))
    write_text(root / "analysis/analysis-summary.txt", ANALYZER.render_summary(result))
    hashes = "".join("%s  %s\n" % (sha256(root / "analysis" / name), name)
                     for name in ("paired-analysis.json", "analysis-summary.txt"))
    write_text(root / "analysis/paired-analysis.sha256", hashes)


def record_verification(root):
    record = build_record(root)
    record["self_tests"] = self_tests(root)
    write_text(root / "verification.json", json_text(record))
    return record


def summary_line(record):
    paired = record["paired"]
    return ("VERIFIED arms=%d measured_trials=%d warmups=%d backend_receipts=%d "
            "exploratory_trials=%d negative_self_tests=%d") % (
        paired["completed_arms"], paired["measured_trial_records"], paired["warmups"],
        paired["backend_payload_receipts"],
        record["exploratory"]["measured_trial_records_excluded_from_promotion"],
        len(record["self_tests"]["negative_controls"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-analysis", action="store_true",
                        help="rederive and replace analysis JSON/summary from paired/")
    parser.add_argument("--render", action="store_true",
                        help="deterministically render README.md")
    parser.add_argument("--check", action="store_true", help="validate all bundle evidence")
    parser.add_argument("--self-test", action="store_true",
                        help="prove rejection using disposable mutated copies")
    parser.add_argument("--record", action="store_true",
                        help="check, self-test, and write deterministic verification.json")
    parser.add_argument("--manifest", action="store_true",
                        help="require current verification.json, then write SHA256SUMS")
    args = parser.parse_args(argv)
    if not any(vars(args).values()):
        parser.error("select --write-analysis/--render, --check, --record, or --manifest")
    try:
        if args.write_analysis or args.render:
            result = ANALYZER.build_analysis(ROOT / "paired")
            if args.write_analysis:
                write_analysis(ROOT, result)
                print("REGENERATED analysis/paired-analysis.json analysis/analysis-summary.txt analysis/paired-analysis.sha256")
            if args.render:
                write_text(ROOT / "README.md", RENDERER.render(ROOT, result))
                print("RENDERED README.md")
        if args.record:
            record = record_verification(ROOT)
            print(summary_line(record))
            print("RECORDED verification.json")
        elif args.check or args.self_test:
            record = build_record(ROOT)
            if args.self_test:
                record["self_tests"] = self_tests(ROOT)
            else:
                record["self_tests"] = {"negative_controls": []}
            verification_path = ROOT / "verification.json"
            if verification_path.exists():
                expected_record = read_json(verification_path)
                recorded_tests = expected_record.pop("self_tests", None)
                actual_without_tests = dict(record)
                actual_without_tests.pop("self_tests")
                require(expected_record == actual_without_tests,
                        "verification.json core record is stale; rerun --record")
                if args.self_test:
                    require(recorded_tests == record["self_tests"],
                            "verification.json self-test record is stale; rerun --record")
            if (ROOT / "SHA256SUMS").exists():
                count = verify_existing_manifest(ROOT)
                print("MANIFEST_MATCH files=%d" % count)
            print(summary_line(record))
        if args.manifest:
            expected = read_json(ROOT / "verification.json")
            actual = build_record(ROOT)
            actual["self_tests"] = self_tests(ROOT)
            require(expected == actual, "verification.json is stale; rerun --record before --manifest")
            count = len(iter_artifact_files(ROOT))
            write_text(ROOT / "SHA256SUMS", manifest_text(ROOT))
            print("MANIFEST_WRITTEN files=%d path=SHA256SUMS" % count)
        return 0
    except (ANALYZER.EvidenceError, VerifyError, OSError, KeyError, TypeError,
            ValueError, tarfile.TarError) as error:
        print("VERIFY_ERROR %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
