#!/usr/bin/env python3
"""Pack selected phase receipts into compact, path-scrubbed JSON evidence.

Normal admission accepts only COMPLETE phases with full measured repetition
matrices. Use --noncomplete PHASE for a separately requested FAILED/partial
phase; its repetition gaps are recorded and its output is never promoted to a
completed result. Only known result/config/cleanup and raw FIO artifacts are
read. Logs, credentials, binaries, snapshots, and build trees are never copied.
"""

import argparse
import hashlib
import json
import math
import pathlib
import re
import statistics
import sys

SCHEMA = "vbaurfs-compact-evidence-v1"
INDEX_SCHEMA = "vbaurfs-compact-evidence-index-v1"
MIB = 1024 * 1024
FIO_PHASES = {
    "read", "read-placebo", "smallread", "smallread-placebo",
    "multiwrite", "multi-placebo", "randwrite", "rand-placebo", "randgrid", "randlow",
}
RESULT_ARGS = {
    "root", "remote_root", "path", "filename", "auth-token", "auth-token-file",
    "auth_token", "auth_token_file", "password", "secret", "token",
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class PackError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise PackError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def is_sha256(value):
    return isinstance(value, str) and HEX64.fullmatch(value) is not None


def median(values):
    return statistics.median(list(values))


def mib_per_s(byte_count, nanoseconds):
    return byte_count * 1e9 / (nanoseconds * MIB)


def scrub_bytes_json(data, name):
    try:
        return json.loads(data.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise PackError("%s: invalid ASCII JSON: %s" % (name, error))


def phase_cell(row, append=False):
    if append:
        return (row.get("workload", "append-16k"),)
    return (row.get("family"), row.get("allocation_policy"), row.get("queue_depth"))


def option_value(argv, option):
    require(isinstance(argv, list) and all(isinstance(item, str) for item in argv),
            "malformed argv while reading %s" % option)
    values = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == option:
            require(index + 1 < len(argv), "missing value for %s" % option)
            values.append(argv[index + 1])
            index += 2
            continue
        if item.startswith(option + "="):
            values.append(item.split("=", 1)[1])
        index += 1
    require(len(values) <= 1, "duplicate %s options" % option)
    return values[0] if values else None


def primary_direction(global_options):
    rw = str(global_options.get("rw", ""))
    if rw in ("read", "randread"):
        return "read"
    if rw in ("write", "randwrite"):
        return "write"
    raise PackError("unsupported mixed/unknown FIO rw mode: %r" % rw)


def operation_receipt(operation):
    clat = operation.get("clat_ns", {})
    percentiles = clat.get("percentile", {})
    lat = operation.get("lat_ns", {})
    return {
        "io_bytes": operation.get("io_bytes"),
        "total_ios": operation.get("total_ios"),
        "short_ios": operation.get("short_ios"),
        "drop_ios": operation.get("drop_ios"),
        "runtime_ms": operation.get("runtime"),
        "bw_kib_per_s": operation.get("bw"),
        "iops": operation.get("iops"),
        "clat_ns": {
            "N": clat.get("N"), "min": clat.get("min"), "max": clat.get("max"),
            "mean": clat.get("mean"),
            "p50": percentiles.get("50.000000"),
            "p95": percentiles.get("95.000000"),
            "p99": percentiles.get("99.000000"),
        },
        "lat_ns_N": lat.get("N"),
    }


def compact_attempts(attempts):
    groups = []
    for index, receipt in enumerate(attempts, 1):
        if groups and groups[-1]["result"] == receipt:
            groups[-1]["last_attempt"] = index
            groups[-1]["count"] += 1
        else:
            groups.append({"first_attempt": index, "last_attempt": index,
                           "count": 1, "result": receipt})
    return groups


class PhasePacker:
    def __init__(self, directory, noncomplete=False):
        self.directory = directory.resolve(strict=True)
        self.noncomplete = noncomplete
        self.artifacts = {}
        self.replacements = {}
        self.artifact_bytes("results.json")
        self.data = scrub_bytes_json(self.artifacts["results.json"]["data"], "results.json")
        self.artifacts["results.json"].pop("data")
        self.phase = self.data.get("phase")
        self.status = self.data.get("status")
        if noncomplete:
            require(self.status != "COMPLETE", "%s: use --phase for COMPLETE input" % directory)
        else:
            require(self.status == "COMPLETE", "%s: status is %r, not COMPLETE" % (directory, self.status))
        require(isinstance(self.phase, str) and self.phase, "%s: missing phase" % directory)
        require(isinstance(self.data.get("arguments"), dict), "%s: missing arguments" % directory)
        require(self.data["arguments"].get("phase") == self.phase,
                "%s: phase/arguments mismatch" % directory)
        self.root = self.data["arguments"].get("root")
        require(isinstance(self.root, str) and self.root.startswith("/"),
                "%s: missing absolute run root" % directory)
        self.replacements[self.root] = "<RUN_ROOT>"
        self.label = self.directory.name
        self.invocation = self.artifact_json("invocation.json")
        self.launcher = self.artifact_json("launcher-status.json")
        if isinstance(self.invocation.get("label"), str):
            self.label = self.invocation["label"]
        require(SAFE_NAME.fullmatch(self.label) is not None,
                "%s: unsafe phase label" % directory)
        for source, replacement in (
            (self.data["arguments"].get("fio"), "<FIO>"),
            (self.data["arguments"].get("libaio_plugin"), "<FIO_LIBAIO>"),
            (self.data["arguments"].get("sshfs"), "<SSHFS>"),
            (self.invocation.get("server_binary"), "<SERVER_BINARY>"),
            (self.invocation.get("client_binary"), "<CLIENT_BINARY>"),
            (self.invocation.get("baseline_client_binary"), "<BASELINE_CLIENT_BINARY>"),
        ):
            if isinstance(source, str) and source:
                self.replacements[source] = replacement
        started = self.data.get("started_utc")
        self.started_utc = self.invocation.get("started_utc", started)
        require(isinstance(started, str) and started, "%s: missing start timestamp" % directory)
        require(isinstance(self.data.get("finished_utc"), str),
                "%s: cleanup has not finished" % directory)

    def artifact_bytes(self, name, required=True):
        require(SAFE_NAME.fullmatch(name) is not None, "%s: unsafe artifact name %r" % (self.directory, name))
        path = self.directory / name
        if not path.exists():
            require(not required, "%s: missing required artifact %s" % (self.directory, name))
            return None
        require(path.is_file() and not path.is_symlink(),
                "%s: artifact is not a regular non-symlink file: %s" % (self.directory, name))
        data = path.read_bytes()
        self.artifacts[name] = {"sha256": sha256(data), "bytes": len(data), "data": data}
        return data

    def artifact_json(self, name):
        data = self.artifact_bytes(name)
        value = scrub_bytes_json(data, "%s/%s" % (self.directory, name))
        self.artifacts[name].pop("data")
        return value

    def optional_artifact(self, name):
        data = self.artifact_bytes(name, required=False)
        if data is not None:
            self.artifacts[name].pop("data")

    def scrub_text(self, value):
        for source, replacement in sorted(self.replacements.items(), key=lambda item: -len(item[0])):
            value = value.replace(source, replacement)
        value = value.replace("<RUN_ROOT>/auth.token", "<AUTH_TOKEN_FILE>")
        if "auth.token" in value:
            value = value.replace("auth.token", "<AUTH_TOKEN_FILE>")
        if value.startswith("/") and not any(character.isspace() for character in value):
            value = "<PATH>/" + pathlib.PurePath(value).name
        return value

    def scrub(self, value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                lowered = str(key).lower()
                if lowered in RESULT_ARGS or any(word in lowered for word in ("password", "secret")):
                    continue
                if "token" in lowered and lowered != "tokens":
                    continue
                result[str(key)] = self.scrub(item)
            return result
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        if isinstance(value, str):
            return self.scrub_text(value)
        return value

    def scrub_argv(self, argv):
        require(isinstance(argv, list) and all(isinstance(item, str) for item in argv),
                "%s: malformed argv" % self.directory)
        result = []
        redact_next = False
        for item in argv:
            if redact_next:
                result.append("<REDACTED>")
                redact_next = False
                continue
            option = item.split("=", 1)[0]
            if option in ("--auth-token-file", "--auth-token", "--token", "--password"):
                result.append(option)
                if "=" in item:
                    result[-1] += "=<REDACTED>"
                else:
                    redact_next = True
                continue
            result.append(self.scrub_text(item))
        require(not redact_next, "%s: sensitive option has no value" % self.directory)
        return result

    def config(self, name):
        raw = self.artifact_bytes(name)
        self.artifacts[name].pop("data")
        try:
            lines = raw.decode("ascii").splitlines()
        except UnicodeError as error:
            raise PackError("%s: non-ASCII config %s" % (self.directory, name))
        result = {}
        for line in lines:
            if not line or line.lstrip().startswith("#"):
                continue
            require("=" in line, "%s: malformed config line" % name)
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            lowered = key.lower()
            if lowered in ("auth-token", "password", "token"):
                require(value == "", "%s: credential material in %s" % (self.directory, name))
                continue
            if lowered in RESULT_ARGS or "token" in lowered:
                continue
            result[key] = self.scrub_text(value)
        return result

    def validate_binaries_and_arms(self):
        binaries = self.data.get("binary_sha256")
        require(isinstance(binaries, dict), "%s: missing binary hashes" % self.directory)
        for key, value in binaries.items():
            require(is_sha256(value), "%s: bad binary hash for %s" % (self.directory, key))
        for key in ("client", "server", "sshfs", "fio", "fio_libaio"):
            require(is_sha256(binaries.get(key)), "%s: missing %s binary hash" % (self.directory, key))
        for argument, key in (("client_sha256", "client"), ("server_sha256", "server"),
                              ("baseline_client_sha256", "baseline_client")):
            expected = self.data["arguments"].get(argument)
            if expected:
                require(expected == binaries.get(key), "%s: argument/%s hash mismatch" % (self.directory, key))
        arms = self.data.get("arms")
        require(isinstance(arms, list) and arms, "%s: no effective arms" % self.directory)
        names = [arm.get("name") for arm in arms]
        require(len(names) == len(set(names)) and all(isinstance(name, str) and name for name in names),
                "%s: duplicate or invalid arm names" % self.directory)
        mount_commands = self.data.get("mount_commands")
        require(isinstance(mount_commands, dict), "%s: missing mount argv" % self.directory)
        packed_arms = []
        client_configs = {}
        for arm in arms:
            name = arm["name"]
            family = arm.get("family")
            require(family in ("vb", "ssh"), "%s: invalid family for %s" % (self.directory, name))
            command = mount_commands.get(name)
            require(command is not None, "%s: missing effective argv for %s" % (self.directory, name))
            packed = {
                "name": name, "family": family, "vb_binary": arm.get("vb_binary"),
                "vb_extra": arm.get("vb_extra", []), "ssh_options": arm.get("ssh_options", []),
                "argv": self.scrub_argv(command),
            }
            if family == "vb":
                component = "baseline_client" if arm.get("vb_binary") == "vbaurfs-client-baseline" else "client"
                config_name = name + "-config.ini"
                config = self.config(config_name)
                client_configs[name] = config
                direct = config.get("direct-write")
                require(direct is not None, "%s: missing direct-write setting for %s" % (self.directory, name))
                direct_value = str(direct).lower() in ("1", "true")
                no_direct = "--no-direct-write" in packed["vb_extra"]
                require(not (direct_value and no_direct),
                        "%s: contradictory direct-write settings for %s" % (self.directory, name))
                # Mount policy is not a per-handle completion/durability claim.
                # In v16 even --no-direct-write uses direct writable append handles.
                packed["mount_write_options"] = "direct-write" if direct_value else "no-direct-write"
                packed["direct_write"] = direct_value
                packed["config_artifact"] = config_name
            else:
                component = "sshfs"
                options = set(packed["ssh_options"])
                sync_options = {"sshfs_sync", "direct_io"}
                packed["mount_write_options"] = ("sshfs_sync,direct_io" if sync_options <= options else
                                                "mixed" if sync_options & options else "default")
                packed["sshfs_sync"] = "sshfs_sync" in options
                packed["direct_io"] = "direct_io" in options
            require(is_sha256(binaries.get(component)),
                    "%s: no source binary hash for %s" % (self.directory, name))
            packed["source_binary"] = component
            packed["source_binary_sha256"] = binaries[component]
            packed_arms.append(packed)
        server_config = self.config("server-config.ini")
        return binaries, packed_arms, client_configs, server_config

    def pack_fio_trial(self, trial):
        require(isinstance(trial, dict), "%s: malformed FIO trial" % self.directory)
        label = trial.get("label")
        require(isinstance(label, str) and SAFE_NAME.fullmatch(label) is not None,
                "%s: unsafe/missing FIO label" % self.directory)
        measured = trial.get("measured")
        rep = trial.get("rep")
        require(type(measured) is bool and type(rep) is int,
                "%s: invalid measured/repetition status in %s" % (self.directory, label))
        require((measured and rep >= 0) or (not measured and rep < 0),
                "%s: measured/warm repetition mismatch in %s" % (self.directory, label))
        require(trial.get("returncode") == 0, "%s: nonzero FIO status in %s" % (self.directory, label))
        wall_ns = trial.get("wall_ns")
        consumer_bytes = trial.get("consumer_bytes")
        require(type(wall_ns) is int and wall_ns > 0 and type(consumer_bytes) is int and consumer_bytes > 0,
                "%s: zero-work FIO trial %s" % (self.directory, label))
        expected_rate = mib_per_s(consumer_bytes, wall_ns)
        require(math.isfinite(expected_rate) and expected_rate > 0 and
                math.isclose(trial.get("consumer_mib_per_s", -1), expected_rate, rel_tol=1e-12),
                "%s: inconsistent FIO rate in %s" % (self.directory, label))
        raw = self.artifact_json(label + ".json")
        raw_global = raw.get("global options", {})
        require(raw_global == trial.get("global_options"), "%s: FIO options mismatch in %s" % (self.directory, label))
        direction = primary_direction(raw_global)
        raw_jobs = raw.get("jobs")
        source_jobs = trial.get("jobs")
        require(isinstance(raw_jobs, list) and isinstance(source_jobs, list) and
                raw_jobs and len(raw_jobs) == len(source_jobs),
                "%s: FIO job-count mismatch in %s" % (self.directory, label))
        jobs = []
        expected_ios = raw_global.get("number_ios")
        for index, (raw_job, source_job) in enumerate(zip(raw_jobs, source_jobs)):
            require(raw_job.get("jobname") == source_job.get("jobname"),
                    "%s: FIO job order/name mismatch in %s" % (self.directory, label))
            require(raw_job.get("error") == 0, "%s: FIO job error in %s" % (self.directory, label))
            operations = {}
            for name in ("read", "write", "trim"):
                operation = raw_job.get(name)
                require(isinstance(operation, dict), "%s: missing FIO %s counters in %s" % (self.directory, name, label))
                require(operation.get("short_ios", 0) == 0 and operation.get("drop_ios", 0) == 0,
                        "%s: short/dropped FIO I/O in %s" % (self.directory, label))
                operations[name] = operation_receipt(operation)
            primary = raw_job[direction]
            require(primary.get("io_bytes", 0) > 0 and primary.get("total_ios", 0) > 0,
                    "%s: zero-work FIO job in %s" % (self.directory, label))
            require(primary["clat_ns"].get("N") == primary.get("total_ios"),
                    "%s: FIO latency count != I/O count in %s" % (self.directory, label))
            if expected_ios is not None:
                require(primary.get("total_ios") == int(expected_ios),
                        "%s: FIO number_ios mismatch in %s" % (self.directory, label))
            for compact_key, source_key, raw_value in (
                ("io_bytes", "io_bytes", primary.get("io_bytes")),
                ("total_ios", "total_ios", primary.get("total_ios")),
                ("runtime_ms", "runtime_ms", primary.get("runtime")),
                ("mean_clat_ns", "clat_ns", primary.get("clat_ns", {}).get("mean")),
                ("p50_clat_ns", "clat_ns", primary.get("clat_ns", {}).get("percentile", {}).get("50.000000")),
                ("p95_clat_ns", "clat_ns", primary.get("clat_ns", {}).get("percentile", {}).get("95.000000")),
                ("p99_clat_ns", "clat_ns", primary.get("clat_ns", {}).get("percentile", {}).get("99.000000")),
                ("bw_kib_per_s", "bw", primary.get("bw")),
                ("iops", "iops", primary.get("iops")),
                ("job_runtime_ms", "job_runtime", raw_job.get("job_runtime")),
                ("elapsed_s", "elapsed", raw_job.get("elapsed")),
            ):
                require(source_job.get(compact_key) == raw_value,
                        "%s: stale/inconsistent FIO %s in %s" % (self.directory, compact_key, label))
            job_options = raw_job.get("job options", {})
            verify_mode = job_options.get("verify") or raw_global.get("verify")
            if verify_mode is not None:
                require(verify_mode == "crc32c" and str(job_options.get("do_verify", raw_global.get("do_verify"))) == "1"
                        and str(job_options.get("verify_fatal", raw_global.get("verify_fatal"))) == "1",
                        "%s: non-fatal or absent CRC32C verification in %s" % (self.directory, label))
                verified = raw_job["read"]
                require(verified.get("io_bytes") == primary.get("io_bytes") and
                        verified.get("total_ios") == primary.get("total_ios") and
                        verified.get("clat_ns", {}).get("N") == verified.get("total_ios"),
                        "%s: short/absent FIO CRC readback in %s" % (self.directory, label))
                if "verify_read_bytes" in source_job:
                    require(source_job["verify_read_bytes"] == verified.get("io_bytes") and
                            source_job.get("verify_read_ios") == verified.get("total_ios"),
                            "%s: stale FIO verify counts in %s" % (self.directory, label))
            job = {
                "jobname": raw_job.get("jobname"), "error": raw_job.get("error"),
                "operations": operations, "sync_total_ios": raw_job.get("sync", {}).get("total_ios"),
                "job_runtime_ms": raw_job.get("job_runtime"), "elapsed_s": raw_job.get("elapsed"),
                "iodepth_level": raw_job.get("iodepth_level"), "job_options": self.scrub(job_options),
            }
            jobs.append(job)
        require(sum(job["operations"][direction]["io_bytes"] for job in jobs) == consumer_bytes,
                "%s: FIO consumer byte mismatch in %s" % (self.directory, label))
        for field, percentile in (("median_job_p50_clat_ns", "50.000000"),
                                  ("median_job_p95_clat_ns", "95.000000"),
                                  ("median_job_p99_clat_ns", "99.000000")):
            expected = median(job[direction]["clat_ns"]["percentile"][percentile] for job in raw_jobs)
            require(trial.get(field) == expected, "%s: stale FIO tail median in %s" % (self.directory, label))
            require(isinstance(expected, (int, float)) and expected > 0,
                    "%s: missing FIO latency tail in %s" % (self.directory, label))
        if trial.get("expected_unique_ios") is not None:
            require(all(job["operations"][direction]["total_ios"] == trial["expected_unique_ios"] for job in jobs),
                    "%s: FIO expected I/O count mismatch in %s" % (self.directory, label))
        return {
            "label": label, "arm": trial.get("arm"), "rep": rep, "measured": measured,
            "family": trial.get("family"), "allocation_policy": trial.get("allocation_policy"),
            "queue_depth": trial.get("queue_depth"), "wall_ns": wall_ns,
            "consumer_bytes": consumer_bytes, "returncode": trial["returncode"],
            "primary_direction": direction,
            "global_options": self.scrub(raw_global), "command": self.scrub_argv(trial.get("command")),
            "jobs": jobs, "raw_artifact": label + ".json",
            "wall_scope": trial.get("wall_scope"),
            "percentile_aggregation": trial.get("percentile_aggregation"),
        }

    def pack_append_trial(self, trial):
        arm = trial.get("arm")
        rep = trial.get("rep")
        measured = trial.get("measured")
        require(type(rep) is int and type(measured) is bool and
                ((measured and rep >= 0) or (not measured and rep < 0)),
                "%s: invalid append measured/repetition status" % self.directory)
        label = "append-%s-r%d" % (arm, rep)
        byte_count = trial.get("bytes")
        records = trial.get("records")
        require(type(byte_count) is int and byte_count > 0 and type(records) is int and records > 0,
                "%s: zero-work append trial %s" % (self.directory, label))
        for key in ("open_ns", "write_ns", "fsync_ns", "close_ns", "open_to_close_ns"):
            require(type(trial.get(key)) is int and trial[key] > 0,
                    "%s: missing timing %s in %s" % (self.directory, key, label))
        require(trial.get("open_to_close_mib_per_s") == mib_per_s(byte_count, trial["open_to_close_ns"]) and
                trial.get("data_mib_per_s") == mib_per_s(byte_count, trial["write_ns"]),
                "%s: stale append rate in %s" % (self.directory, label))
        latency = trial.get("latency")
        require(isinstance(latency, dict) and latency.get("count") == records and
                records == byte_count // 16384 and byte_count % 16384 == 0,
                "%s: append count/record mismatch in %s" % (self.directory, label))
        for key in ("min_ns", "max_ns", "mean_ns", "p50_ns", "p95_ns", "p99_ns"):
            require(isinstance(latency.get(key), (int, float)) and latency[key] > 0,
                    "%s: missing append tail %s in %s" % (self.directory, key, label))
        expected_sha = trial.get("expected_sha256")
        require(is_sha256(expected_sha), "%s: missing append expected hash" % self.directory)
        attempts = trial.get("backend_attempts")
        backend = trial.get("backend")
        require(isinstance(attempts, list) and attempts and isinstance(backend, dict) and
                attempts[-1] == backend, "%s: append verification attempts mismatch in %s" % (self.directory, label))
        backend_ok = trial.get("backend_ok")
        immediate_ok = trial.get("backend_ok_immediately_after_close")
        require(type(backend_ok) is bool and type(immediate_ok) is bool and
                backend.get("ok") is backend_ok and attempts[0].get("ok") is immediate_ok,
                "%s: inconsistent append integrity status in %s" % (self.directory, label))
        if backend_ok:
            require(backend.get("sha256") == expected_sha and backend.get("expected_sha256") == expected_sha and
                    backend.get("size") == byte_count and backend.get("expected_size") == byte_count and
                    trial.get("client_size_after_close") == byte_count,
                    "%s: false-positive append integrity receipt in %s" % (self.directory, label))
        timing = {
            "label": label, "arm": arm, "rep": rep, "measured": measured,
            "workload": trial.get("workload"), "bytes": byte_count, "records": records,
            "open_ns": trial["open_ns"], "write_ns": trial["write_ns"],
            "fsync_ns": trial["fsync_ns"], "close_ns": trial["close_ns"],
            "open_to_close_ns": trial["open_to_close_ns"], "latency": latency,
            "latency_scope": trial.get("latency_scope"),
        }
        attempt_groups = compact_attempts([self.scrub(attempt) for attempt in attempts])
        integrity = {
            "label": label, "arm": arm, "rep": rep, "measured": measured,
            "expected_sha256": expected_sha, "expected_size": byte_count,
            "client_size_after_close": trial.get("client_size_after_close"),
            "valid": backend_ok, "immediate_valid": immediate_ok,
            "backend": self.scrub(backend), "backend_attempt_count": len(attempts),
            "backend_attempt_groups": attempt_groups,
        }
        return timing, integrity

    def exploratory_repetition_plan(self, arm_name, rounds):
        if self.phase not in ("multiwrite", "multi-placebo") or arm_name != "vb-w16-bytes1m":
            return None
        declarations = {
            "results.arguments.arms": self.data["arguments"].get("arms"),
            "invocation.driver_args": option_value(self.invocation.get("driver_args", []), "--arms"),
            "invocation.local_command": option_value(self.invocation.get("local_command", []), "--arms"),
        }
        for source, declaration in declarations.items():
            require(isinstance(declaration, str) and arm_name in declaration.split(","),
                    "%s: %s lacks explicit %s" % (self.directory, source, arm_name))
        for source, argv in (("driver_args", self.invocation.get("driver_args", [])),
                             ("local_command", self.invocation.get("local_command", []))):
            declared_rounds = option_value(argv, "--rounds")
            require(declared_rounds is not None and int(declared_rounds) == rounds,
                    "%s: %s rounds do not match the measured plan" % (self.directory, source))
        arm = next(row for row in self.data["arms"] if row["name"] == arm_name)
        require(arm.get("family") == "vb" and arm.get("vb_extra") ==
                ["--write-max-in-flight", "16", "--write-max-in-flight-bytes", "1048576"],
                "%s: exploratory arm has unexpected effective settings" % self.directory)
        return list(range(min(rounds, 3)))

    def repetition_gaps(self, rows, arm_names, rounds, append=False):
        groups = {}
        for row in rows:
            key = (phase_cell(row, append), row.get("arm"), row.get("rep"), row.get("measured"))
            require(key not in groups, "%s: duplicate arm/repetition measurement: %r" % (self.directory, key))
            groups[key] = row
        measured = [row for row in rows if row.get("measured")]
        require(all(row.get("arm") in arm_names for row in rows),
                "%s: trial references an undeclared arm" % self.directory)
        gaps = []
        plans = []
        cells = sorted({phase_cell(row, append) for row in measured}, key=lambda value: tuple(str(x) for x in value))
        for cell in cells:
            for arm in arm_names:
                found = sorted(row["rep"] for row in measured if phase_cell(row, append) == cell and row["arm"] == arm)
                require(len(found) == len(set(found)), "%s: duplicate repetitions for %s/%s" % (self.directory, cell, arm))
                exploratory = None if append else self.exploratory_repetition_plan(arm, rounds)
                expected = exploratory if exploratory is not None else list(range(rounds))
                plan = {
                    "measurement": "append" if append else "fio", "cell": list(cell), "arm": arm,
                    "kind": "declared-three-rep-exploration" if exploratory is not None else "requested-rounds",
                    "expected_reps": expected, "found_reps": found,
                    "expected_count": len(expected), "observed_count": len(found),
                    "complete": found == expected,
                }
                if exploratory is not None:
                    plan["scope"] = "bounded exploration, not a requested-rounds confirmation gate"
                plans.append(plan)
                if found != expected:
                    gaps.append({"measurement": plan["measurement"], "cell": list(cell), "arm": arm,
                                 "expected_reps": expected, "found_reps": found})
        return gaps, plans

    def cleanup_receipt(self):
        client = self.artifact_json("cleanup-client.json")
        server = self.artifact_json("cleanup-server.json")
        require(client.get("role") == "client" and server.get("role") == "server" and
                client.get("root") == self.root and server.get("root") == self.root and
                client.get("ok") is True and server.get("ok") is True and
                client.get("errors") == [] and server.get("errors") == [] and
                client.get("state_present") is True and server.get("state_present") is True and
                server.get("owned_server_pids_after") == [],
                "%s: failed, unscoped, or incomplete cleanup receipt" % self.directory)
        require(self.invocation.get("remote_root") == self.root and
                self.launcher.get("remote_root") == self.root,
                "%s: invocation/launcher cleanup scope mismatch" % self.directory)
        rc_keys = ("collection_rc", "driver_rc", "analysis_rc", "client_rescue_rc",
                   "server_rescue_rc", "client_runtime_remove_rc", "server_runtime_remove_rc")
        for key in rc_keys:
            require(type(self.launcher.get(key)) is int, "%s: missing launcher status %s" % (self.directory, key))
        for key in ("client_rescue_rc", "server_rescue_rc", "client_runtime_remove_rc", "server_runtime_remove_rc"):
            require(self.launcher[key] == 0, "%s: cleanup failed at %s" % (self.directory, key))
        if not self.noncomplete:
            require(all(self.launcher[key] == 0 for key in rc_keys),
                    "%s: nonzero completed-phase launcher status" % self.directory)
        mounts = self.data.get("mount_cleanup")
        require(isinstance(mounts, dict), "%s: missing mount cleanup" % self.directory)
        for arm in self.data["arms"]:
            require(arm["name"] in mounts, "%s: missing mount cleanup for %s" % (self.directory, arm["name"]))
        for name, mount in mounts.items():
            require(mount.get("mountpoint_after") is False and mount.get("process_returncode") == 0 and
                    mount.get("unmount_errors") == [], "%s: incomplete mount cleanup for %s" % (self.directory, name))
        if not self.noncomplete:
            require(self.data.get("cleanup_errors") == [], "%s: driver cleanup errors" % self.directory)
            require(self.data.get("positive_controls") == {"client_readback": True, "server_readback": True},
                    "%s: failed positive controls" % self.directory)
            server_state = self.data.get("server", {})
            require(server_state.get("listener_positive") is True and
                    server_state.get("executable_identity_positive") is True,
                    "%s: server identity/listener was not positive" % self.directory)
        return {
            "scope": "<RUN_ROOT>", "client": self.scrub(client), "server": self.scrub(server),
            "mounts": self.scrub(mounts), "driver_errors": self.scrub(self.data.get("cleanup_errors", [])),
            "launcher": {key: self.launcher[key] for key in rc_keys},
            "artifact_sha256": {
                "client": self.artifacts["cleanup-client.json"]["sha256"],
                "server": self.artifacts["cleanup-server.json"]["sha256"],
            },
        }

    def pack(self):
        binaries, arms, client_configs, server_config = self.validate_binaries_and_arms()
        arm_names = {arm["name"] for arm in arms}
        rounds = self.data["arguments"].get("rounds")
        require(type(rounds) is int and rounds > 0, "%s: invalid rounds" % self.directory)
        fio_trials = [self.pack_fio_trial(row) for row in self.data.get("fio_trials", [])]
        labels = [row["label"] for row in fio_trials]
        require(len(labels) == len(set(labels)), "%s: duplicate FIO labels" % self.directory)
        fio_gaps, fio_plan = self.repetition_gaps(fio_trials, arm_names, rounds)
        if self.phase in FIO_PHASES and not any(row["measured"] for row in fio_trials):
            fio_gaps.append({"kind": "fio", "error": "no measured work"})
        append_pairs = [self.pack_append_trial(row) for row in self.data.get("append_trials", [])]
        append_trials = [pair[0] for pair in append_pairs]
        append_integrity = [pair[1] for pair in append_pairs]
        append_labels = [row["label"] for row in append_trials]
        require(len(append_labels) == len(set(append_labels)), "%s: duplicate append arm/repetition" % self.directory)
        append_gaps, append_plan = self.repetition_gaps(append_trials, arm_names, rounds, append=True)
        if self.phase == "append" and not any(row["measured"] for row in append_trials):
            append_gaps.append({"kind": "append", "error": "no measured work"})
        gaps = fio_gaps + append_gaps
        repetition_plan = fio_plan + append_plan
        if not self.noncomplete:
            require(not gaps, "%s: missing/duplicate measured repetitions: %r" % (self.directory, gaps))
        fio_integrity = []
        packed_fio = {row["label"]: row for row in fio_trials}
        for source in self.data.get("fio_trials", []):
            if source.get("family") == "multi-write-1m-x4":
                backends = source.get("backend")
                require(source.get("all_backend_content_positive") is True and
                        isinstance(backends, list) and len(backends) == len(packed_fio[source["label"]]["jobs"]),
                        "%s: incomplete multiwrite content verification in %s" % (self.directory, source["label"]))
                digests = set()
                for job, backend in zip(packed_fio[source["label"]]["jobs"], backends):
                    require(backend.get("pattern") == 172 and
                            backend.get("size") == job["operations"]["write"]["io_bytes"] and
                            is_sha256(backend.get("sha256")),
                            "%s: invalid multiwrite backend receipt in %s" % (self.directory, source["label"]))
                    digests.add(backend["sha256"])
                require(len(digests) == 1,
                        "%s: divergent multiwrite backend hashes in %s" % (self.directory, source["label"]))
            backend = self.scrub(source.get("backend"))
            if source.get("family") == "random-write-4k-libaio" and isinstance(backend, dict):
                for diagnostic in ("first_header_64_hex", "offset_mismatch_examples",
                                   "short_blocks", "magic_set"):
                    backend.pop(diagnostic, None)
            fio_integrity.append({
                "label": source["label"],
                "verification": source.get("verification"),
                "backend": backend,
                "all_backend_content_positive": source.get("all_backend_content_positive"),
            })
        cached = self.scrub(self.data.get("cached_classification", []))
        for entry in cached:
            if "backend_attempts" in entry:
                attempts = entry.pop("backend_attempts")
                entry["backend_attempt_count"] = len(attempts)
                entry["backend_attempt_groups"] = compact_attempts(attempts)
            classification = entry.get("classification")
            if isinstance(classification, dict) and "record_order" in classification:
                order = classification.pop("record_order")
                require(isinstance(order, list), "%s: invalid cache record order" % self.directory)
                classification["record_order_compaction"] = {
                    "count": len(order), "head": order[:16], "tail": order[-16:],
                    "note": "full repeated order omitted; scalar mismatch/reorder counts retained",
                }
        integrity = {
            "positive_controls": self.data.get("positive_controls"),
            "append_trials": append_integrity,
            "append_errors": self.scrub(self.data.get("append_errors", [])),
            "cached_classification": cached,
            "p4": self.scrub(self.data.get("p4", [])),
            "visibility": self.scrub(self.data.get("visibility", [])),
            "fallocate": self.scrub(self.data.get("fallocate", [])),
            "fio_trials": fio_integrity,
            "read_sources": self.scrub(self.data.get("read_sources", [])),
        }
        for key in (
            "random_crc32c_mounted_readback_verified",
            "random_backend_size_and_whole_hash_recorded",
            "random_observational_post44_payload_comparisons",
            "random_cross_arm_whole_hash_comparison",
        ):
            if key in self.data:
                integrity[key] = self.scrub(self.data[key])
        if not self.noncomplete and self.phase in ("randwrite", "rand-placebo", "randgrid", "randlow"):
            require(integrity.get("random_crc32c_mounted_readback_verified") is True and
                    integrity.get("random_backend_size_and_whole_hash_recorded") is True,
                    "%s: randomized FIO verification was not completed" % self.directory)
        for row in self.data.get("append_errors", []):
            require(row.get("arm") in arm_names and row.get("records_attempted", 0) > 0 and
                    row.get("backend", {}).get("size", 0) > 0,
                    "%s: zero-work/mis-scoped append-error result" % self.directory)
        if not self.noncomplete and self.phase == "append-error":
            require(len(self.data.get("append_errors", [])) == len(arm_names),
                    "%s: missing arm append-error results" % self.directory)
        for name in ("summary.json", "summary.txt", "paired-analysis.json", "paired-analysis.txt"):
            self.optional_artifact(name)
        settings = {
            "arguments": self.scrub(self.data["arguments"]),
            "arms_argv": {arm["name"]: arm["argv"] for arm in arms},
            "server_argv": self.scrub_argv(self.data.get("server_command", [])),
            "server_config": server_config,
            "client_config": client_configs,
            "append_workload": self.scrub(self.data.get("append_workload")),
            "metrics_environment": self.scrub(self.data.get("metrics_environment")),
            "versions": self.scrub(self.data.get("versions")),
            "invocation": {
                "schema_version": self.invocation.get("schema_version"),
                "started_utc": self.invocation.get("started_utc"),
                "local_command": self.scrub_argv(self.invocation.get("local_command", [])),
                "driver_args": self.scrub_argv(self.invocation.get("driver_args", [])),
            },
        }
        return {
            "schema": SCHEMA, "label": self.label, "phase": self.phase, "status": self.status,
            "admission": "deliberate-noncomplete" if self.noncomplete else "completed",
            "started_utc": self.started_utc, "finished_utc": self.data.get("finished_utc"),
            "rounds": rounds, "repetition_plan": repetition_plan,
            "binary_sha256": binaries, "arms": arms,
            "effective_settings": settings, "fio_trials": fio_trials, "append_trials": append_trials,
            "integrity": integrity, "cleanup": self.cleanup_receipt(),
            "source_artifacts": self.artifacts,
            "completion_gaps": gaps,
            "fatal": self.scrub_text(self.data["fatal"]) if isinstance(self.data.get("fatal"), str) else None,
            "rate_definition": "MiB/s = bytes * 1e9 / (wall_ns * 1048576); FIO wall is whole process",
            "integrity_policy": "append timing summaries use only measured trials with valid backend hash/size; failures remain integrity data",
            "provenance_note": "source_artifacts hashes bind the original selected receipts; original files are deliberately not copied",
        }


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Example: pack.py -o PACK --phase results/read-_COMPLETE --phase results/append_COMPLETE; "
               "summarize.py PACK -o REPORTS")
    parser.add_argument("-o", "--output", required=True, type=pathlib.Path,
                        help="new or existing empty output directory")
    parser.add_argument("--phase", action="append", type=pathlib.Path, default=[],
                        help="explicit completed phase directory; repeat for each phase")
    parser.add_argument("--noncomplete", action="append", type=pathlib.Path, default=[],
                        help="deliberately admitted FAILED/partial phase directory; repeat separately")
    args = parser.parse_args(argv)
    require(args.phase or args.noncomplete, "name at least one --phase or --noncomplete directory")
    output = args.output.resolve()
    if output.exists():
        require(output.is_dir() and not output.is_symlink() and not any(output.iterdir()),
                "--output must be a real empty directory")
    for source in args.phase + args.noncomplete:
        resolved = source.resolve(strict=True)
        require(resolved.is_dir(), "phase is not a directory: %s" % source)
        require(output != resolved and output not in resolved.parents and resolved not in output.parents,
                "phase and output directories must not contain one another: %s" % source)
    packed = []
    labels = set()
    for source, noncomplete in [(item, False) for item in args.phase] + [(item, True) for item in args.noncomplete]:
        phase = PhasePacker(source, noncomplete=noncomplete).pack()
        require(phase["label"] not in labels, "duplicate phase labels are not admissible: %s" % phase["label"])
        labels.add(phase["label"])
        packed.append(phase)
    output.mkdir(parents=True, exist_ok=True)
    phase_dir = output / "phases"
    phase_dir.mkdir()
    index_rows = []
    sums = []
    for phase in packed:
        name = "phases/%s.json" % phase["label"]
        blob = json_bytes(phase)
        (output / name).write_bytes(blob)
        digest = sha256(blob)
        sums.append((digest, name))
        index_rows.append({
            "file": name, "sha256": digest, "label": phase["label"], "phase": phase["phase"],
            "status": phase["status"], "admission": phase["admission"],
            "source_results_sha256": phase["source_artifacts"]["results.json"]["sha256"],
            "source_artifact_count": len(phase["source_artifacts"]),
        })
    index = {"schema": INDEX_SCHEMA, "phase_count": len(index_rows), "phases": index_rows}
    index_blob = json_bytes(index)
    (output / "index.json").write_bytes(index_blob)
    sums.append((sha256(index_blob), "index.json"))
    (output / "SHA256SUMS").write_text("".join("%s  %s\n" % item for item in sorted(sums, key=lambda item: item[1])),
                                      encoding="ascii")
    print("PACKED phases=%d output=%s" % (len(index_rows), output))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PackError, OSError) as error:
        print("PACK_ERROR: %s" % error, file=sys.stderr)
        raise SystemExit(2)
