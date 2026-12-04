#!/usr/bin/env python3
"""Paired direct-read=true/false harness using one current client binary.

Run only on iml310. The server is on iml39 and is shared by every arm. Each
measurement gets a fresh client process/mount and a private server-side copy
of a deterministic source file. The focused default is read-buffered-1m.
The candidate differs from baseline only by --no-direct-read; placebo uses
baseline configuration. No function in this driver changes project sources.
"""

import argparse
import csv
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import time

QD1 = "randwrite-4k-qd1"
QD32 = "randwrite-4k-qd32"
APPEND = "append-microprobe"
READ_BUFFERED = "read-buffered-1m"
WORKLOADS = (READ_BUFFERED, QD1, APPEND, QD32)
ROLES = ("baseline", "candidate", "placebo")
# All three client roles intentionally execute the same current source bytes.
# The only candidate contrast is effective direct-read=false.
CURRENT_BASE_CLIENT_SHA256 = "d08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a"
CANDIDATE_CLIENT_SHA256 = CURRENT_BASE_CLIENT_SHA256
FROZEN_SERVER_SHA256 = "a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0"
CURRENT_BASE_CLIENT_SOURCE_SHA256 = "f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999"
CURRENT_BASE_TRANSPORT_SOURCE_SHA256 = "7e573ec0c21198970870548c3a946beaa72275173d9cdbb0985b630c286e7754"
CANDIDATE_TRANSPORT_SOURCE_SHA256 = CURRENT_BASE_TRANSPORT_SOURCE_SHA256
CURRENT_SOURCE_ARCHIVE_SHA256 = "485c813e4f9ba55197e36bbe8500130cc3c15d3e2e8a92ccbb9a3359300047ad"
SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MIB = 1024 * 1024
GIB = 1024 * MIB
APPEND_BLOCK = 16384
APPEND_ITERATIONS = 4096
CLIENT_KNOBS = (
    ("--min-connections", "2"),
    ("--max-connections", "16"),
    ("--request-deadline-ms", "0"),
    ("--io-timeout-ms", "0"),
    ("--tcp-send-buffer", "4194304"),
    ("--tcp-recv-buffer", "4194304"),
    ("--write-coalesce-size", "1048576"),
    ("--write-max-in-flight", "16"),
    ("--fuse-max-pages", "512"),
    ("--fuse-read-threads", "8"),
)
EXPECTED_CLIENT = {
    "min-connections": "2", "max-connections": "16",
    "request-deadline-ms": "0", "io-timeout-ms": "0",
    "write-coalesce-size": "1048576", "write-max-in-flight": "16",
    "fuse-max-pages": "512", "fuse-read-threads": "8",
    "read-ahead-size": "4194304", "read-prefetch-depth": "2",
    "direct-write": "1",
}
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
    "client.read.fh.requested_bytes", "client.read.fh.returned_bytes",
    "client.read.fh.latency_ns", "client.read.requested_bytes",
    "client.read.remote_request_ns", "client.read.remote_response_bytes",
    "client.read.direct_response_bytes", "client.read.direct_requests",
    "client.read.prefetch_issued", "client.read.prefetch_depth",
    "client.read.prefetch_hits", "client.read.prefetch_misses",
    "client.read.prefetch_stale_drops", "client.read.prefetch_wait_ns",
    "client.read.buffer_hit_bytes", "client.read.buffer_hits",
    "client.read.copy_to_fuse_ns", "client.read.eof", "client.read.eof_local",
)


class Failure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def now_ns():
    return time.time_ns()


def iso_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def json_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def jsonl_append(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(value, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def sha256_file(path, remote=None):
    if remote is None:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(MIB), b""):
                digest.update(chunk)
        return digest.hexdigest()
    command = "/usr/bin/sha256sum -- " + shlex.quote(str(path))
    output = remote_shell(remote, command, 120)
    return output.splitlines()[0].split()[0]


def clean_environment():
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("VBAURFS_") and not key.startswith("VB_")}
    environment["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    environment["LC_ALL"] = "C"
    return environment


def local_command(arguments, timeout=60, input_text=None):
    result = subprocess.run(arguments, input=input_text, text=True,
                            capture_output=True, timeout=timeout,
                            env=clean_environment())
    if result.returncode != 0:
        raise Failure("command failed ({}): {}\n{}\n{}".format(
            result.returncode, shlex.join(arguments), result.stdout, result.stderr))
    return result.stdout


def remote_shell(host, script, timeout=60):
    marker = "READ_CONFIG_PAIR_REMOTE_OK"
    result = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", host, "/bin/bash -s"],
        input="set -euo pipefail\n" + script + "\nprintf '\\n" + marker + "\\n'\n",
        text=True, capture_output=True, timeout=timeout, env=clean_environment())
    lines = result.stdout.splitlines()
    require(result.returncode == 0 and lines and lines[-1] == marker,
            "remote command failed on {} (rc={}):\n{}\n{}".format(
                host, result.returncode, result.stdout, result.stderr))
    return "\n".join(lines[:-1])


def owned_regular_file(path):
    path = Path(path)
    require(path.is_absolute(), "not an absolute path: {}".format(path))
    info = path.lstat()
    require(path.is_file() and not path.is_symlink(), "not a regular non-symlink file: {}".format(path))
    require(info.st_uid == os.getuid(), "wrong owner ({}): {}".format(info.st_uid, path))
    return path


def owned_directory(path):
    path = Path(path)
    require(path.is_absolute(), "not an absolute path: {}".format(path))
    info = path.lstat()
    require(path.is_dir() and not path.is_symlink(), "not a real directory: {}".format(path))
    require(info.st_uid == os.getuid(), "wrong owner ({}): {}".format(info.st_uid, path))
    return path


def safe_private_root(value, name):
    path = Path(value)
    require(path.is_absolute(), "{} must be absolute".format(name))
    require(str(path).startswith("/dev/shm/vbaurfs-"), "{} must be below /dev/shm and named vbaurfs-*".format(name))
    require(path != Path("/dev/shm") and len(path.parts) >= 4, "unsafe {}: {}".format(name, path))
    return owned_directory(path)


def check_no_symlink_components(path):
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if current.exists() or current.is_symlink():
            require(not current.is_symlink(), "symlink path component refused: {}".format(current))


def parse_ini(text):
    result = {}
    for line in text.splitlines():
        if not line or line.startswith(("#", ";")):
            continue
        # partition(), rather than split(), deliberately preserves any
        # embedded '=' in an INI value. The inspected CLI11 dump has no
        # header; '#' and ';' headers/comments are skipped above, and any
        # other unexpected line fails loudly below.
        key, separator, value = line.partition("=")
        require(bool(separator), "bad config line: {}".format(line))
        result[key] = value
    return result


def metric_value(config, key):
    value = config[key].strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return {"true": "1", "false": "0"}.get(value.lower(), value)


def assert_client_config(config, role):
    require(role in ROLES, "unknown client config role: " + role)
    for key, expected in EXPECTED_CLIENT.items():
        require(key in config and metric_value(config, key) == expected,
                "effective {} is not {} for {}: {}".format(
                    key, expected, role, config.get(key)))
    expected_read = "0" if role == "candidate" else "1"
    require(metric_value(config, "direct-read") == expected_read,
            "wrong effective direct-read for {}: {}".format(
                role, config.get("direct-read")))


def parse_metrics(path):
    snapshots = []
    current = None
    with path.open() as stream:
        for row in csv.reader(stream):
            if not row:
                continue
            if row[0].startswith("# vbaurfs metrics snapshot unix_ns="):
                current = {"unix_ns": int(row[0].rsplit("=", 1)[1]),
                           "counters": {}, "summaries": {}}
                snapshots.append(current)
            elif row[0] == "# type":
                continue
            elif row[0] == "counter":
                require(current is not None and len(row) == 6, "bad counter row in {}".format(path))
                current["counters"][row[1]] = {"count": int(row[2]), "total": int(row[3]),
                                                "min": int(row[4]), "max": int(row[5])}
            elif row[0] == "summary":
                require(current is not None and len(row) == 6, "bad summary row in {}".format(path))
                current["summaries"][row[1]] = {"count": int(row[2]), "total": int(row[3]),
                                                 "min": int(row[4]), "max": int(row[5])}
            else:
                raise Failure("unknown metrics row in {}: {}".format(path, row))
    return {"snapshots": snapshots}


METRIC_TYPES = {"counters": "counter", "summaries": "summary"}


def selected_metrics(snapshot):
    observations = {}
    missing = []
    for name in SELECTED_METRICS:
        per_name = {METRIC_TYPES[kind]: snapshot[kind][name]
                    for kind in ("counters", "summaries") if name in snapshot[kind]}
        if per_name:
            observations[name] = per_name
        else:
            missing.append(name)
    return {"observations": observations, "missing": missing}


def monotonic_metric_deltas(before, after):
    """Validate cumulative fields across two real snapshots of one process.

    min/max are deliberately not deltas: a new observation can lower min or
    raise max. A counter/summary that was absent before a fresh process's
    first captured snapshot starts at zero otherwise, not as observed data.
    Missing at both ends is retained in the result and selected_metrics's
    explicit missing-name list; disappearance after being observed is fatal.
    """
    result = {}
    for name in SELECTED_METRICS:
        for kind, kind_name in METRIC_TYPES.items():
            old = before[kind].get(name)
            new = after[kind].get(name)
            key = name + ":" + kind_name
            if old is None and new is None:
                result[key] = {"type": None, "before_present": False,
                               "after_present": False,
                               "count_delta": None, "total_delta": None}
                continue
            require(new is not None,
                    "metric disappeared between snapshots: " + key)
            old_count = old["count"] if old is not None else 0
            old_total = old["total"] if old is not None else 0
            if kind == "counters":
                require((old is None or old_count == 1) and new["count"] == 1,
                        "invalid counter cardinality: " + key)
            count_delta = new["count"] - old_count
            total_delta = new["total"] - old_total
            require(count_delta >= 0 and total_delta >= 0,
                    "decreasing cumulative metric: {} delta_count={} delta_total={}".format(
                        key, count_delta, total_delta))
            result[key] = {"type": kind_name, "before_present": old is not None,
                           "after_present": True,
                           "count_delta": count_delta, "total_delta": total_delta}
    return result


def assert_read_metric_paths(role, deltas):
    def total(name):
        return sum(entry["total_delta"] or 0 for key, entry in deltas.items()
                   if key.rsplit(":", 1)[0] == name)

    for key, entry in deltas.items():
        if key.startswith("client.write."):
            require((entry["total_delta"] or 0) == 0 and (entry["count_delta"] or 0) == 0,
                    "write metric observed during buffered read {}: {}".format(role, key))
    require(total("client.read.fh.returned_bytes") >= GIB,
            "FUSE read path returned fewer than 1 GiB for " + role)
    require(total("client.read.remote_response_bytes") >= GIB,
            "remote read path returned fewer than 1 GiB for " + role)
    direct_requests = total("client.read.direct_requests")
    if role == "candidate":
        require(direct_requests == 0,
                "direct-read requests observed in candidate buffered path")
    else:
        require(direct_requests > 0,
                "baseline/placebo buffered read never used direct-read requests")
        # Only the first non-sequential read is guaranteed to take the direct
        # path; sequential continuations may use buffered prefetch instead.
        require(total("client.read.direct_response_bytes") > 0,
                "baseline/placebo direct-read path produced no response bytes")


class Driver:
    def __init__(self, args):
        self.args = args
        self.output = Path(args.output)
        self.lab_root = Path(args.lab_root)
        self.work_root = Path(args.work_root)
        self.label = args.label
        self.runtime = self.lab_root / "run" / ("readpair-" + self.label)
        self.remote_runtime = self.work_root / "run" / ("readpair-" + self.label)
        self.export = self.remote_runtime / "export"
        self.server_host = args.server_host
        self.server_ip = args.server_ip
        self.output_ready = False
        self.remote_runtime_owned = False
        self.server_process = None
        self.server_pid = None
        self.server_starttime = None
        self.clients = {}
        self.cleanup_events = []
        self.binaries = {}
        self.trial_counter = 0
        self.trial_order_path = self.output / "receipts" / "trial-order.jsonl"
        self.content_path = self.output / "receipts" / "content-comparisons.jsonl"

    def preflight(self):
        require(os.uname().nodename.startswith("iml310"), "run on iml310.nyp-lab.ms.com")
        require(SAFE_LABEL.fullmatch(self.label), "unsafe label")
        require(self.args.workloads, "empty workload list")
        for workload in self.args.workloads:
            require(workload in WORKLOADS, "unknown workload: {}".format(workload))
        require(len(set(self.args.workloads)) == len(self.args.workloads), "duplicate workload")
        require(1 <= self.args.repetitions <= 25, "repetitions must be 1..25")
        require(1 <= self.args.qd32_repetitions <= 25, "qd32-repetitions must be 1..25")
        self.lab_root = safe_private_root(self.lab_root, "lab-root")
        require(self.work_root.is_absolute() and str(self.work_root).startswith("/dev/shm/vbaurfs-")
                and len(self.work_root.parts) >= 4, "unsafe remote work-root")
        owned_directory(self.output.parent)
        check_no_symlink_components(self.output)
        require(not self.output.exists() and not self.output.is_symlink(),
                "output already exists: {}".format(self.output))
        require(not self.runtime.exists() and not self.runtime.is_symlink(),
                "local runtime already exists: {}".format(self.runtime))
        self.output.mkdir(mode=0o700)
        self.output_ready = True
        (self.output / "receipts").mkdir()
        (self.output / "configs").mkdir()
        (self.output / "provenance").mkdir()
        self.runtime.mkdir(parents=True, mode=0o700)
        (self.runtime / "logs").mkdir()
        (self.runtime / "metrics").mkdir()
        (self.runtime / "mnt").mkdir()
        (self.runtime / "config-mnt").mkdir()
        require(local_command(["/usr/bin/stat", "-f", "-c", "%T", str(self.lab_root)]).strip() == "tmpfs",
                "lab-root is not memory-backed")
        remote = "host={}\npath={}\n".format(self.server_host, shlex.quote(str(self.work_root)))
        remote_result = remote_shell(self.server_host,
            "p={}; test -d \"$p\"; test ! -L \"$p\"; test \"$(stat -c %u \"$p\")\" = \"$(id -u)\"; "
            "test \"$(stat -f -c %T \"$p\")\" = tmpfs; mkdir -p -- {}; test ! -e {}".format(
                shlex.quote(str(self.work_root)), shlex.quote(str(self.remote_runtime.parent)),
                shlex.quote(str(self.remote_runtime))), 30)
        require(remote_result == "", "unexpected remote preflight output: " + remote)
        self.remote_runtime_owned = True
        self.collect_inputs()
        self.refuse_overlap()

    def collect_inputs(self):
        self.binaries = {
            "baseline": owned_regular_file(self.args.baseline_client),
            "candidate": owned_regular_file(self.args.candidate_client),
            "placebo": owned_regular_file(self.args.placebo_client or self.args.baseline_client),
        }
        self.server_binary = owned_regular_file(self.args.server)
        self.fio = owned_regular_file(self.args.fio)
        self.engine = owned_regular_file(self.args.fio_libaio)
        self.micro = owned_regular_file(self.args.microprobe)
        self.helpers = {
            "mount-and-bench.sh": owned_regular_file(self.args.mount_helper),
            "discovery-workloads.sh": owned_regular_file(self.args.discovery_helper),
            "run-fuse-battery.sh": owned_regular_file(self.args.battery_helper),
            "ssh-bound": owned_regular_file(self.args.ssh_bound),
            "microprobe.cpp": owned_regular_file(self.args.microprobe_source),
        }
        hashes = {role: sha256_file(path) for role, path in self.binaries.items()}
        # Binary identity is required, not evidence of configuration identity.
        # Effective-config assertions below distinguish the actual candidate.
        require(hashes["candidate"] == CANDIDATE_CLIENT_SHA256,
                "candidate client is not the current pinned binary")
        require(hashes["baseline"] == CURRENT_BASE_CLIENT_SHA256,
                "baseline client is not the current pinned binary")
        require(hashes["baseline"] == hashes["candidate"] == hashes["placebo"],
                "all roles must execute the identical current client binary")
        hashes["server"] = self.server_hash = sha256_file(self.server_binary, self.server_host)
        require(self.server_hash == FROZEN_SERVER_SHA256,
                "server is not the frozen measured server")
        files = {"fio": self.fio, "fio-libaio": self.engine, "microprobe": self.micro,
                 "driver.py": Path(__file__).resolve(), **self.helpers}
        hashes.update({name: sha256_file(path) for name, path in files.items()})
        for name, path in files.items():
            shutil.copyfile(path, self.output / "provenance" / Path(name).name)
        archive = owned_regular_file(self.args.source_archive)
        hashes["source-archive"] = sha256_file(archive)
        require(hashes["source-archive"] == CURRENT_SOURCE_ARCHIVE_SHA256,
                "source archive is not the current pinned baseline source")
        for role, relative_root in (("baseline", self.args.baseline_source_tree),
                                    ("candidate", self.args.candidate_source_tree)):
            relative_root = Path(relative_root)
            for relative in ("src/client.cpp", "src/metrics.cpp", "src/connection_pool.cpp"):
                path = owned_regular_file(relative_root / relative)
                key = role + "-source:" + relative
                hashes[key] = sha256_file(path)
                destination = self.output / "provenance" / "source" / role / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, destination)
        for role in ("baseline", "candidate"):
            require(hashes[role + "-source:src/client.cpp"] == CURRENT_BASE_CLIENT_SOURCE_SHA256,
                    role + " client.cpp does not match the current source pin")
            require(hashes[role + "-source:src/connection_pool.cpp"] == CURRENT_BASE_TRANSPORT_SOURCE_SHA256,
                    role + " transport source does not match the current source pin")
            for relative in ("src/client.cpp", "src/metrics.cpp", "src/connection_pool.cpp"):
                require(hashes[role + "-source:" + relative] == hashes["baseline-source:" + relative],
                        "configuration-only study contains a source delta: " + relative)
        self.input_hashes = hashes
        json_write(self.output / "provenance" / "sha256.json", hashes)

    def refuse_overlap(self):
        paths = {str(path) for path in self.binaries.values()}
        ps_probe = subprocess.run(["ps", "-C", "vbaurfs-client", "-o", "pid=,args="],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, check=False, env=clean_environment())
        if ps_probe.returncode not in (0, 1):
            raise Failure("failed to enumerate client processes: " + ps_probe.stderr.strip())
        listing = ps_probe.stdout
        active = [line for line in listing.splitlines() if line.split() and line.split()[1] in paths]
        require(not active, "owned client already running:\n" + "\n".join(active))
        mounts = local_command(["findmnt", "-rn", "-o", "TARGET"]).splitlines()
        owned_mounts = [target for target in mounts if target.startswith(str(self.lab_root) + "/")]
        require(not owned_mounts, "mounts already exist below lab-root:\n" + "\n".join(owned_mounts))
        server_processes = remote_shell(
            self.server_host, "ps -C vbaurfs-server -o pid=,args= || test $? -eq 1")
        active_server = "\n".join(
            line for line in server_processes.splitlines()
            if len(line.split()) >= 2 and line.split()[1] == str(self.server_binary))
        require(not active_server.strip(), "owned server already running:\n" + active_server)

    def client_arguments(self, endpoint, mount, role, extra=()):
        require(role in ROLES, "cannot construct arguments for role: " + role)
        arguments = ["--server", endpoint, "--mount", str(mount),
                     "--auth-token-file", str(self.runtime / "token")]
        for key, value in CLIENT_KNOBS:
            arguments.extend((key, value))
        # Only the candidate overrides the current binary's direct-read default.
        # No role receives a literal --direct-read flag.
        if role == "candidate":
            arguments.append("--no-direct-read")
        arguments.append("--direct-write")
        arguments.extend(extra)
        # Prevent role aliasing/replay from silently producing a second control.
        require(("--no-direct-read" in arguments) == (role == "candidate"),
                "candidate read-mode flag construction error")
        require("--direct-read" not in arguments,
                "literal direct-read override is forbidden in this read study")
        return arguments

    def configure_and_start_server(self):
        token = secrets.token_hex(32) + "\n"
        token_path = self.runtime / "token"
        token_path.write_text(token)
        token_path.chmod(0o600)
        remote_shell(self.server_host, "mkdir -p -- {} {}; chmod 700 -- {} {}".format(
            shlex.quote(str(self.remote_runtime)), shlex.quote(str(self.export)),
            shlex.quote(str(self.remote_runtime)), shlex.quote(str(self.export))))
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes", str(token_path),
                        "{}:{}/token".format(self.server_host, self.remote_runtime)],
                       check=True, env=clean_environment())
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes", str(self.helpers["ssh-bound"]),
                        "{}:{}/ssh-bound".format(self.server_host, self.remote_runtime)],
                       check=True, env=clean_environment())
        remote_shell(self.server_host, "chmod 600 {0}; chmod 700 {1}".format(
            shlex.quote(str(self.remote_runtime / "token")),
            shlex.quote(str(self.remote_runtime / "ssh-bound"))))
        port_script = "import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()"
        port = remote_shell(self.server_host, "python3 -c {} {}".format(
            shlex.quote(port_script), shlex.quote(self.server_ip))).strip()
        require(port.isdigit(), "invalid server port: " + port)
        self.endpoint = "{}:{}".format(self.server_ip, port)
        server_config_args = [str(self.server_binary), "--listen", self.endpoint,
                              "--export", str(self.export),
                              "--auth-token-file", str(self.remote_runtime / "token"),
                              "--workers", str(self.args.server_workers),
                              "--tcp-send-buffer", "4194304", "--tcp-recv-buffer", "4194304",
                              "--dump-config"]
        server_config_text = remote_shell(self.server_host, shlex.join(server_config_args))
        (self.output / "configs" / "server.ini").write_text(server_config_text + "\n")
        server_config = parse_ini(server_config_text)
        require(metric_value(server_config, "workers") == str(self.args.server_workers), "wrong server workers")
        json_write(self.output / "configs" / "server-effective.json", server_config)

        self.effective_configs = {}
        for role, binary in self.binaries.items():
            arguments = [str(binary)] + self.client_arguments(
                "127.0.0.1:1", self.runtime / "config-mnt", role) + ["--dump-config"]
            text = local_command(arguments)
            (self.output / "configs" / (role + ".ini")).write_text(text)
            config = parse_ini(text)
            assert_client_config(config, role)
            self.effective_configs[role] = config
            json_write(self.output / "configs" / (role + "-effective.json"), config)
        baseline_config = self.effective_configs["baseline"]
        placebo_config = self.effective_configs["placebo"]
        normalized = {role: {key: metric_value(config, key) for key in config}
                      for role, config in self.effective_configs.items()}
        keys = set(normalized["baseline"]) | set(normalized["candidate"])
        differences = {key for key in keys
                       if normalized["baseline"].get(key) != normalized["candidate"].get(key)}
        require(differences == {"direct-read"},
                "candidate effective config delta is not exactly direct-read: {}".format(
                    sorted(differences)))
        require(normalized["candidate"]["direct-read"] == "0" and
                normalized["baseline"]["direct-read"] == "1",
                "wrong normalized baseline/candidate direct-read values")
        require(all(normalized["baseline"].get(key) == normalized["candidate"].get(key)
                    for key in keys - {"direct-read"}),
                "non-read effective configuration differs")
        require(normalized["placebo"] == normalized["baseline"],
                "placebo effective config must equal baseline after normalization")
        require(placebo_config == baseline_config,
                "placebo rendered config must equal baseline exactly")

        argv = ["env", "VBAURFS_METRICS=1",
                "VBAURFS_METRICS_FILE={}/server-metrics.csv".format(self.remote_runtime),
                str(self.server_binary), "--listen", self.endpoint, "--export", str(self.export),
                "--auth-token-file", str(self.remote_runtime / "token"),
                "--workers", str(self.args.server_workers),
                "--tcp-send-buffer", "4194304", "--tcp-recv-buffer", "4194304"]
        bound = [str(self.remote_runtime / "ssh-bound"), "--stop-timeout", "20"] + argv
        server_log_path = self.runtime / "logs" / "server.log"
        self.server_log = server_log_path.open("w")
        command = "bash " + shlex.join(bound)
        self.server_process = subprocess.Popen(
            ["ssh", "-T", "-o", "BatchMode=yes", self.server_host, command],
            stdin=subprocess.DEVNULL, stdout=self.server_log, stderr=subprocess.STDOUT,
            env=clean_environment())
        (self.output / "configs" / "server.argv.json").write_text(json.dumps(argv, indent=2) + "\n")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if server_log_path.exists() and "vbaurfs-server exporting" in server_log_path.read_text(errors="replace"):
                break
            require(self.server_process.poll() is None, "server exited before readiness")
            time.sleep(0.1)
        else:
            raise Failure("server readiness timeout")
        identity_script = r'''
import json,os,sys
binary=sys.argv[1]; export=sys.argv[2]; uid=os.getuid(); found=[]
for name in os.listdir('/proc'):
    if not name.isdigit(): continue
    try:
        if os.readlink('/proc/'+name+'/exe') != binary: continue
        if os.stat('/proc/'+name).st_uid != uid: continue
        argv=open('/proc/'+name+'/cmdline','rb').read().split(b'\0')
        if os.fsencode(export) not in argv: continue
        stat=open('/proc/'+name+'/stat','rb').read().rsplit(b') ',1)[1].split()
        found.append({'pid':int(name),'starttime':int(stat[19]),'executable':binary,'uid':uid})
    except (FileNotFoundError,ProcessLookupError,PermissionError): pass
print(json.dumps(found))
'''
        found = json.loads(remote_shell(self.server_host, "python3 -c {} {} {}".format(
            shlex.quote(identity_script), shlex.quote(str(self.server_binary)), shlex.quote(str(self.export)))))
        require(len(found) == 1, "expected one exact owned server, got {}".format(found))
        self.server_pid = found[0]["pid"]
        self.server_starttime = found[0]["starttime"]
        json_write(self.output / "receipts" / "server-identity.json", found[0])
        remote_shell(self.server_host, "mkdir -p -- {} {}".format(
            shlex.quote(str(self.export / "source")), shlex.quote(str(self.export / "trials"))))

    def prepare_templates(self):
        # Real regular-file templates are copied before every execution. The
        # 1 MiB period repeats all byte values; every write uses explicit 0x5a.
        script = r'''
import hashlib,json,os,sys
root=sys.argv[1]
qd=os.path.join(root,'random.bin'); empty=os.path.join(root,'append-empty.bin')
if not os.path.exists(qd):
    block=bytes(range(256))*4096
    tmp=qd+'.tmp'
    with open(tmp,'xb') as f:
        for _ in range(1024): f.write(block)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp,qd)
if not os.path.exists(empty):
    with open(empty,'xb'): pass
def sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(1048576),b''): h.update(b)
    return h.hexdigest()
assert os.path.getsize(qd)==1073741824
print(json.dumps({'random':sha(qd),'append':sha(empty)}))
'''
        result = remote_shell(self.server_host, "python3 -c {} {}".format(
            shlex.quote(script), shlex.quote(str(self.export / "source"))), 180)
        self.template_hashes = json.loads(result)
        require(set(self.template_hashes) == {"random", "append"},
                "unexpected source template set")
        require(len(self.template_hashes["random"]) == 64,
                "missing 1 GiB read template hash")
        json_write(self.output / "receipts" / "source-templates.json", self.template_hashes)

    def start_client(self, execution_id, role):
        mount = self.runtime / "mnt" / execution_id
        mount.mkdir()
        metrics = self.runtime / "metrics" / (execution_id + ".csv")
        require(not metrics.exists(), "metrics already exist before client: " + execution_id)
        require(not subprocess.run(["/usr/bin/mountpoint", "-q", str(mount)],
                                   capture_output=True).returncode == 0,
                "fresh execution mountpoint is already mounted: " + execution_id)
        assert_client_config(self.effective_configs[role], role)
        argv = [str(self.binaries[role])] + self.client_arguments(self.endpoint, mount, role)
        environment = clean_environment()
        environment["VBAURFS_METRICS"] = "1"
        environment["VBAURFS_METRICS_FILE"] = str(metrics)
        # One-second snapshots are enabled identically for every arm.  They let
        # each fresh process provide a real pre-workload capture, rather than
        # treating an empty list created by this driver as measured zeroes.
        environment["VBAURFS_METRICS_INTERVAL_SECONDS"] = "1"
        log_path = self.runtime / "logs" / (execution_id + ".client.log")
        log = log_path.open("w")
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, env=environment)
        self.clients[execution_id] = {"process": process, "log": log, "mount": mount,
                                      "metrics": metrics, "role": role, "log_path": log_path,
                                      "argv": argv, "unmounted": False}
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if subprocess.run(["/usr/bin/mountpoint", "-q", str(mount)]).returncode == 0:
                break
            require(process.poll() is None, "client exited before mount: " + execution_id)
            time.sleep(0.1)
        else:
            raise Failure("mount timeout: " + execution_id)
        deadline = time.monotonic() + 20
        pre_record = None
        last_parse_error = None
        while time.monotonic() < deadline:
            try:
                parsed = parse_metrics(metrics)
                if len(parsed["snapshots"]) >= 2:
                    # A second header can be written only after the first dump
                    # is closed, so snapshots[0] is a completed observation.
                    pre_record = {
                        "boundary": "first_complete_periodic_snapshot_after_fresh_mount_before_workload",
                        "snapshot_interval_seconds": 1,
                        "snapshots": [parsed["snapshots"][0]],
                    }
                    break
                last_parse_error = None
            except (OSError, ValueError, Failure) as error:
                # Only retry a snapshot while its writer may still be active.
                # The bounded exit reports the last real error if it persists.
                last_parse_error = str(error)
            time.sleep(0.1)
        require(pre_record is not None,
                "timed out waiting for a complete pre-workload snapshot in {}: {}".format(
                    execution_id, last_parse_error))
        self.clients[execution_id]["pre_metrics"] = pre_record
        json_write(self.output / "receipts" / "trials" / (execution_id + ".pre-metrics.json"), pre_record)

    def stop_client(self, execution_id, required=True):
        item = self.clients.get(execution_id)
        if item is None:
            return 0
        process, mount = item["process"], item["mount"]
        actions = []
        is_mounted = subprocess.run(["/usr/bin/mountpoint", "-q", str(mount)]).returncode == 0
        if is_mounted:
            result = subprocess.run(["/usr/bin/fusermount3", "-u", str(mount)],
                                    capture_output=True, text=True, timeout=25)
            actions.append({"action": "unmount", "rc": result.returncode, "stderr": result.stderr})
            item["unmounted"] = result.returncode == 0
        still_mounted = subprocess.run(["/usr/bin/mountpoint", "-q", str(mount)]).returncode == 0
        if still_mounted:
            # Lazy unmount is only the documented last resort after an ordinary
            # unmount failed; every use is surfaced in the cleanup receipt.
            result = subprocess.run(["/usr/bin/fusermount3", "-uz", str(mount)],
                                    capture_output=True, text=True, timeout=25)
            actions.append({"action": "lazy_unmount_last_resort", "rc": result.returncode,
                            "stderr": result.stderr})
            item["unmounted"] = result.returncode == 0
        try:
            rc = process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.terminate()
            actions.append({"action": "terminate_exact_pid", "pid": process.pid})
            try:
                rc = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                actions.append({"action": "kill_exact_pid", "pid": process.pid})
                rc = process.wait(timeout=10)
        item["log"].close()
        actions.append({"action": "wait", "pid": process.pid, "exit_status": rc})
        self.cleanup_events.append({"execution_id": execution_id, "actions": actions})
        mounted = subprocess.run(["/usr/bin/mountpoint", "-q", str(mount)]).returncode == 0
        require(not mounted, "mount survived cleanup: {}".format(mount))
        item["cleanup_complete"] = not mounted and process.poll() is not None
        require(item["cleanup_complete"], "client process or mount survived cleanup: " + execution_id)
        shutil.copyfile(item["log_path"], self.output / "receipts" / "trials" / (execution_id + ".client.log"))
        require(not required or rc == 0, "client exit status {}: {}".format(rc, execution_id))
        require(item["metrics"].is_file(), "missing final metrics: " + execution_id)
        post = parse_metrics(item["metrics"])
        require(len(post["snapshots"]) >= 2,
                "missing periodic pre/workload snapshots and final snapshot: " + execution_id)
        json_write(self.output / "receipts" / "trials" / (execution_id + ".post-metrics.json"), post)
        shutil.copyfile(item["metrics"], self.output / "receipts" / "trials" / (execution_id + ".metrics.csv"))
        return post["snapshots"][-1]

    def copy_source(self, workload, execution_id):
        template = "append-empty.bin" if workload == APPEND else "random.bin"
        source = self.export / "source" / template
        destination = self.export / "trials" / (execution_id + ".bin")
        script = "cp -- {} {}; chmod 600 -- {}; /usr/bin/sha256sum -- {}".format(
            shlex.quote(str(source)), shlex.quote(str(destination)),
            shlex.quote(str(destination)), shlex.quote(str(destination)))
        initial_sha = remote_shell(self.server_host, script, 180).split()[0]
        return destination, initial_sha

    def assert_mounted_read_filename(self, execution_id, mounted_file):
        expected_mount = self.runtime / "mnt" / execution_id
        try:
            mounted_file.relative_to(expected_mount)
        except ValueError:
            raise Failure("FIO filename escapes fresh mount: {}".format(mounted_file))
        listing = local_command(["findmnt", "-rn", "-T", str(mounted_file),
                                 "-o", "TARGET,FSTYPE"]).splitlines()
        require(len(listing) == 1, "cannot identify filesystem for FIO file: " + execution_id)
        fields = listing[0].split()
        require(len(fields) == 2 and Path(fields[0]) == expected_mount,
                "FIO file is not beneath its exact fresh mount: {}".format(listing))
        require(fields[1] == "fuse" or fields[1].startswith("fuse."),
                "FIO read target is local/backend rather than FUSE: {}".format(listing))
        return {"filename": str(mounted_file), "mount": str(expected_mount),
                "findmnt_target": fields[0], "findmnt_fstype": fields[1]}

    def run_bounded(self, arguments, timeout, log_path):
        start_ns = now_ns()
        start_utc = iso_now()
        with log_path.open("w") as log:
            process = subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, env=clean_environment(),
                                       start_new_session=True)
            try:
                rc = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise Failure("workload timeout ({}s): {}".format(timeout, shlex.join(arguments)))
        return {"returncode": rc, "start_epoch_ns": start_ns, "end_epoch_ns": now_ns(),
                "start_utc": start_utc, "argv": arguments}

    def measure(self, workload, repetition, role, pair_kind, pair_id, warmup):
        self.trial_counter += 1
        execution_id = "t{:04d}-{}-{}-r{}-{}".format(
            self.trial_counter, workload, role, repetition, "warmup" if warmup else pair_kind)
        require(len(execution_id) < 180, "execution id too long")
        destination, initial_sha = self.copy_source(workload, execution_id)
        mounted_file = self.runtime / "mnt" / execution_id / "trials" / (execution_id + ".bin")
        self.start_client(execution_id, role)
        output_dir = self.output / "receipts" / "trials"
        output_dir.mkdir(parents=True, exist_ok=True)
        record = {"execution_id": execution_id, "workload": workload,
                  "repetition": repetition, "role": role, "pair_kind": pair_kind,
                  "pair_id": pair_id, "warmup": warmup, "binary_sha256": self.input_hashes[role],
                  "effective_direct_read": metric_value(self.effective_configs[role], "direct-read"),
                  "backend_file": str(destination), "initial_sha256": initial_sha}
        try:
            if workload == READ_BUFFERED:
                record["mounted_read_file"] = self.assert_mounted_read_filename(execution_id, mounted_file)
                require(record["effective_direct_read"] == ("0" if role == "candidate" else "1"),
                        "replayed/mislabeled read-mode role: " + role)
                mounted_stat = mounted_file.stat()
                require(stat.S_ISREG(mounted_stat.st_mode) and mounted_stat.st_size == GIB,
                        "mounted read source is not a regular 1 GiB file: {} mode={} size={}".format(
                            mounted_file, mounted_stat.st_mode, mounted_stat.st_size))
                record["mounted_read_source_stat"] = {
                    "mode": mounted_stat.st_mode, "size": mounted_stat.st_size}
            if workload == APPEND:
                arguments = [str(self.micro), "append", str(mounted_file),
                             str(APPEND_BLOCK), str(APPEND_ITERATIONS)]
                raw_path = output_dir / (execution_id + ".microprobe.txt")
                timing = self.run_bounded(arguments, 120, self.runtime / "logs" / (execution_id + ".workload.log"))
                record.update(timing)
                shutil.copyfile(self.runtime / "logs" / (execution_id + ".workload.log"),
                                output_dir / (execution_id + ".workload.log"))
                require(timing["returncode"] == 0, "microprobe failed: " + execution_id)
                text = self.runtime.joinpath("logs", execution_id + ".workload.log").read_text()
                require(text.count("RESULT mode=") == 1, "missing microprobe RESULT")
                values = dict(token.split("=", 1) for token in shlex.split(text.strip().splitlines()[-1])[1:])
                require(values["initial_bytes"] == "0" and values["final_bytes"] == str(APPEND_BLOCK * APPEND_ITERATIONS),
                        "append size mismatch")
                require(values["iterations"] == str(APPEND_ITERATIONS) and
                        values["block_bytes"] == str(APPEND_BLOCK) and
                        values["write_calls"] == str(APPEND_ITERATIONS), "append short/dropped I/O")
                require(int(values["operation_ns"]) > 0 and int(values["total_ns"]) > 0,
                        "invalid append timing")
                duration_ns = int(values["total_ns"])
                record.update({"result": values, "elapsed_ns": duration_ns,
                               "metric_name": "append_total_ns_including_open_write_fsync_close",
                               "performance_value": duration_ns, "higher_is_better": False,
                               "rate_bytes_per_second": APPEND_BLOCK * APPEND_ITERATIONS * 1e9 / duration_ns})
            elif workload != READ_BUFFERED:
                seed = 73000 + repetition
                filename = str(mounted_file)
                arguments = [str(self.fio), "--name=" + workload, "--output-format=json",
                             "--output=" + str(self.runtime / (execution_id + ".fio.tmp")),
                             "--directory=" + str(self.runtime / "mnt" / execution_id / "trials")]
                if workload == QD1:
                    arguments += ["--filename=" + filename, "--rw=randwrite", "--bs=4k", "--size=1g",
                                  "--number_ios=10000", "--ioengine=sync", "--direct=1", "--iodepth=1",
                                  "--randseed=" + str(seed), "--randrepeat=1", "--norandommap=1", "--end_fsync=0"]
                    timeout = 180
                else:
                    # Deterministic unique-offset variant of the preserved QD32
                    # workload. Omitting norandommap enables the default block map,
                    # so equal seeds produce identical, non-overlapping writes.
                    arguments += ["--filename=" + filename, "--rw=randwrite", "--bs=4k", "--size=1g",
                                  "--ioengine=external:" + str(self.engine), "--direct=1", "--iodepth=32",
                                  "--randseed=" + str(seed), "--randrepeat=1", "--number_ios=50000"]
                    timeout = 180
                arguments += ["--buffer_pattern=0x5a"]  # Additional deterministic payload only.
                timing = self.run_bounded(arguments, timeout, self.runtime / "logs" / (execution_id + ".workload.log"))
                record.update(timing)
                shutil.copyfile(self.runtime / "logs" / (execution_id + ".workload.log"),
                                output_dir / (execution_id + ".workload.log"))
                temporary = self.runtime / (execution_id + ".fio.tmp")
                require(timing["returncode"] == 0 and temporary.is_file(), "FIO failed: " + execution_id)
                shutil.copyfile(temporary, output_dir / (execution_id + ".fio.json"))
                document = json.loads(temporary.read_text())
                require(len(document.get("jobs", [])) == 1, "expected exactly one FIO job")
                job = document["jobs"][0]
                write = job["write"]
                require(job["error"] == 0, "FIO job error")
                require(write["short_ios"] == 0 and write["drop_ios"] == 0, "short/dropped FIO I/O")
                require(write["io_kbytes"] > 0 and write["total_ios"] > 0, "zero FIO I/O")
                require(job["read"]["io_kbytes"] == 0 and job["trim"]["io_kbytes"] == 0, "unexpected non-write I/O")
                if workload == QD1:
                    require(write["total_ios"] == 10000 and write["io_kbytes"] == 40000 and
                            write["io_bytes"] == 40960000, "incomplete QD1 I/O")
                    require(write["runtime"] > 0, "zero QD1 runtime")
                    performance = write["runtime"] * 1000000
                    higher = False
                    metric_name = "fio_write_runtime_ns"
                else:
                    require(write["total_ios"] == 50000 and write["io_bytes"] == 204800000,
                            "incomplete deterministic QD32 I/O")
                    require(write["bw_bytes"] > 0, "zero QD32 bandwidth")
                    performance = write["bw_bytes"]
                    higher = True
                    metric_name = "fio_write_bw_bytes_per_second"
                record.update({"fio_write": write, "performance_value": performance,
                               "higher_is_better": higher, "metric_name": metric_name,
                               "rate_bytes_per_second": write["bw_bytes"]})
            else:
                filename = str(mounted_file)
                arguments = [
                    str(self.fio), "--name=" + workload, "--output-format=json",
                    "--output=" + str(self.runtime / (execution_id + ".fio.tmp")),
                    # One absolute filename only: this FIO joins --directory
                    # with --filename even when the latter is absolute.
                    "--filename=" + filename, "--rw=read", "--readonly",
                    "--bs=1m", "--size=1g", "--filesize=1g", "--ioengine=sync", "--direct=0",
                    "--invalidate=1",
                ]
                timing = self.run_bounded(arguments, 300, self.runtime / "logs" / (execution_id + ".workload.log"))
                record.update(timing)
                shutil.copyfile(self.runtime / "logs" / (execution_id + ".workload.log"),
                                output_dir / (execution_id + ".workload.log"))
                temporary = self.runtime / (execution_id + ".fio.tmp")
                require(timing["returncode"] == 0 and temporary.is_file(),
                        "buffered-read FIO failed: " + execution_id)
                shutil.copyfile(temporary, output_dir / (execution_id + ".fio.json"))
                document = json.loads(temporary.read_text())
                require(len(document.get("jobs", [])) == 1,
                        "buffered read requires exactly one FIO job")
                job = document["jobs"][0]
                require(job.get("jobname") == workload and job["error"] == 0,
                        "wrong or failed buffered-read FIO job")
                read, write, trim = job["read"], job["write"], job["trim"]
                require(read["short_ios"] == 0 and read["drop_ios"] == 0,
                        "short/dropped buffered FIO reads")
                require(read["total_ios"] > 0 and read["io_kbytes"] == 1048576 and
                        read["io_bytes"] == GIB, "buffered read did not transfer exactly 1 GiB")
                require(read["runtime"] > 0 and read["bw_bytes"] > 0,
                        "missing FIO-internal buffered-read timing/rate")
                require(write["io_bytes"] == 0 and write["io_kbytes"] == 0 and
                        write["total_ios"] == 0 and trim["io_bytes"] == 0 and
                        trim["io_kbytes"] == 0 and trim["total_ios"] == 0,
                        "buffered read accidentally wrote or trimmed")
                required_arguments = {
                    "--filename=" + filename, "--rw=read", "--readonly", "--bs=1m",
                    "--size=1g", "--filesize=1g", "--ioengine=sync", "--direct=0", "--invalidate=1",
                }
                require(required_arguments.issubset(arguments) and
                        "--direct=1" not in arguments and "--rw=randwrite" not in arguments and
                        not any(argument.startswith("--directory=") for argument in arguments) and
                        not any(argument.startswith("--buffer_pattern=") for argument in arguments) and
                        not any(str(destination) in argument for argument in arguments),
                        "buffered-read FIO shape changed or escaped to backend")
                wrapper_ns = timing["end_epoch_ns"] - timing["start_epoch_ns"]
                require(wrapper_ns > 0, "nonpositive complete FIO wrapper interval")
                complete_rate = read["io_bytes"] * 1e9 / wrapper_ns
                record.update({
                    "fio_read": read, "elapsed_ns": wrapper_ns,
                    "wrapper_interval_ns": wrapper_ns,
                    "fio_read_runtime_ns": read["runtime"] * 1000000,
                    "performance_value": complete_rate, "higher_is_better": True,
                    "metric_name": "fio_complete_trial_read_bw_bytes_per_second",
                    "rate_bytes_per_second": complete_rate,
                    "complete_trial_read_bw_bytes_per_second": complete_rate,
                    "fio_internal_performance_value": read["bw_bytes"],
                    "fio_internal_rate_bytes_per_second": read["bw_bytes"],
                    "fio_internal_metric_name": "fio_read_bw_bytes_per_second",
                    "read_io_bytes": read["io_bytes"], "read_total_ios": read["total_ios"],
                })
            if workload == READ_BUFFERED:
                # FIO success alone does not establish content equivalence. Read
                # the complete payload through the SAME live FUSE mount, while
                # excluding this verification traffic from the timed FIO interval.
                self.assert_mounted_read_filename(execution_id, mounted_file)
                mounted_sha = local_command(
                    ["/usr/bin/sha256sum", "--", filename], 180).split()[0]
                require(mounted_sha == initial_sha,
                        "mounted read payload differs from backend source: " + execution_id)
                record["mounted_source_sha256"] = mounted_sha
                record["mounted_source_payload_verified"] = True
                record["payload_verification_scope"] = (
                    "complete untimed SHA-256 read through the same live FUSE mount, "
                    "after the timed FIO wrapper completed")
            snapshot = self.stop_client(execution_id)
            before = self.clients[execution_id]["pre_metrics"]["snapshots"][0]
            require(before["unix_ns"] <= snapshot["unix_ns"],
                    "snapshot time order reversed: " + execution_id)
            record["pre_snapshot_unix_ns"] = before["unix_ns"]
            record["post_snapshot_unix_ns"] = snapshot["unix_ns"]
            record["metric_deltas"] = monotonic_metric_deltas(before, snapshot)
            if workload == READ_BUFFERED:
                assert_read_metric_paths(role, record["metric_deltas"])
            record["selected_metrics"] = selected_metrics(snapshot)
            final_sha = remote_shell(self.server_host, "/usr/bin/sha256sum -- " + shlex.quote(str(destination)), 180).split()[0]
            final_size = int(remote_shell(self.server_host, "stat -c %s -- " + shlex.quote(str(destination))))
            expected_size = APPEND_BLOCK * APPEND_ITERATIONS if workload == APPEND else GIB
            require(final_size == expected_size, "wrong final file size: {} != {}".format(final_size, expected_size))
            record.update({"final_sha256": final_sha, "final_size": final_size,
                           "client_cleanup_complete": self.clients[execution_id].get("cleanup_complete", False),
                           "status": "completed"})
            require(record["client_cleanup_complete"], "missing per-client cleanup proof")
            if workload == READ_BUFFERED:
                require(final_sha == initial_sha,
                        "buffered read mutated the per-trial source file")
                template = self.export / "source" / "random.bin"
                template_after = remote_shell(
                    self.server_host, "/usr/bin/sha256sum -- " + shlex.quote(str(template)), 180).split()[0]
                require(template_after == self.template_hashes["random"] == initial_sha,
                        "1 GiB immutable read template changed or copy differed")
                record["source_template_sha256_after"] = template_after
                record["read_source_unchanged"] = True
            json_write(output_dir / (execution_id + ".json"), record)
            jsonl_append(self.trial_order_path, {key: record[key] for key in (
                "execution_id", "workload", "repetition", "role", "pair_kind", "pair_id",
                "warmup", "start_epoch_ns", "end_epoch_ns", "start_utc",
                "performance_value", "metric_name", "effective_direct_read",
                "rate_bytes_per_second", "fio_internal_rate_bytes_per_second",
                "fio_internal_performance_value", "wrapper_interval_ns", "fio_read_runtime_ns",
                "read_io_bytes", "read_total_ios", "source_template_sha256_after",
                "initial_sha256", "final_sha256", "status")
                   if key in record})
            return record
        except Exception as error:
            record["status"] = "failed"
            record["error"] = str(error)
            json_write(output_dir / (execution_id + ".failed.json"), record)
            if execution_id in self.clients:
                try:
                    self.stop_client(execution_id, required=False)
                except Exception as cleanup_error:
                    self.cleanup_events.append({"execution_id": execution_id,
                                                "preservation_cleanup_error": str(cleanup_error)})
            raise

    def compare_pair(self, records, workload, repetition, pair_kind, warmup):
        require(len(records) == 2, "pair did not complete")
        baseline = next(record for record in records if record["role"] == "baseline")
        other_role = "candidate" if pair_kind == "candidate" else "placebo"
        other = next(record for record in records if record["role"] == other_role)
        first, second = records
        require(first["initial_sha256"] == second["initial_sha256"], "initial source hashes differ")
        comparison = {"workload": workload, "repetition": repetition, "pair_kind": pair_kind,
                      "warmup": warmup, "baseline_execution": baseline["execution_id"],
                      "other_execution": other["execution_id"], "other_role": other_role,
                      "order": [record["role"] for record in records],
                      "initial_sha256_equal": True,
                      "final_sha256_equal": baseline["final_sha256"] == other["final_sha256"],
                      "baseline_final_sha256": baseline["final_sha256"],
                      "other_final_sha256": other["final_sha256"]}
        require(comparison["final_sha256_equal"], "resulting file content differs: {}".format(comparison))
        if workload == READ_BUFFERED:
            require(all(record["read_source_unchanged"] and
                        record["mounted_source_payload_verified"] and
                        record["client_cleanup_complete"] for record in records),
                    "read pair lacks mounted-content/source/cleanup proof")
            require(all(record["effective_direct_read"] == "1" for record in records
                        if record["role"] in ("baseline", "placebo")) and
                    all(record["effective_direct_read"] == "0" for record in records
                        if record["role"] == "candidate"),
                    "read pair contains a replayed baseline candidate config")
            comparison["read_io_bytes"] = {
                record["role"]: record["read_io_bytes"] for record in records}
            comparison["complete_trial_rates"] = {
                record["role"]: record["complete_trial_read_bw_bytes_per_second"] for record in records}
            comparison["fio_internal_rates"] = {
                record["role"]: record["fio_internal_rate_bytes_per_second"] for record in records}
        if not warmup:
            if other["higher_is_better"]:
                speedup = other["performance_value"] / baseline["performance_value"]
            else:
                speedup = baseline["performance_value"] / other["performance_value"]
            comparison["speedup_other_over_baseline"] = speedup
            comparison["log_speedup"] = math.log(speedup)
            if workload == READ_BUFFERED:
                internal_speedup = (other["fio_internal_performance_value"] /
                                    baseline["fio_internal_performance_value"])
                require(internal_speedup > 0, "invalid FIO-internal paired rate")
                comparison["fio_internal_speedup_other_over_baseline"] = internal_speedup
                comparison["fio_internal_log_speedup"] = math.log(internal_speedup)
        jsonl_append(self.content_path, comparison)
        # Successful measured payloads are disposable after both hashes and the
        # equality receipt are durable; failed pairs remain for diagnosis.
        paths = [record["backend_file"] for record in records]
        script = "rm -f -- " + " ".join(shlex.quote(path) for path in paths)
        remote_shell(self.server_host, script)
        return comparison

    def run_pair(self, workload, repetition, pair_kind, warmup=False):
        pair_id = "{}-{}-r{}-{}".format(workload, pair_kind, repetition, "warmup" if warmup else "measured")
        if pair_kind == "candidate":
            order = ["baseline", "candidate"] if repetition % 2 else ["candidate", "baseline"]
        else:
            # Adjacent baseline/placebo pair also flips execution order.
            order = ["baseline", "placebo"] if repetition % 2 else ["placebo", "baseline"]
        records = [self.measure(workload, repetition, role, pair_kind, pair_id, warmup) for role in order]
        return self.compare_pair(records, workload, repetition, pair_kind, warmup)

    def run_measurements(self):
        all_comparisons = []
        for workload in self.args.workloads:
            # Warmups are excluded from medians/signs; three fresh mounts keep
            # their mechanics identical to measured executions.
            warm_records = [self.measure(workload, 0, role, "candidate", "warmup-" + workload, True)
                            for role in ROLES]
            warm_comparison = {"workload": workload, "repetition": 0, "pair_kind": "all", "warmup": True,
                               "order": list(ROLES),
                               "initial_sha256_equal": len({r["initial_sha256"] for r in warm_records}) == 1,
                               "final_sha256_equal": len({r["final_sha256"] for r in warm_records}) == 1,
                               "final_sha256": {r["role"]: r["final_sha256"] for r in warm_records}}
            jsonl_append(self.content_path, warm_comparison)
            require(warm_comparison["initial_sha256_equal"] and warm_comparison["final_sha256_equal"],
                    "warmup content mismatch")
            remote_shell(self.server_host, "rm -f -- " + " ".join(
                shlex.quote(record["backend_file"]) for record in warm_records))
            repetitions = self.args.qd32_repetitions if workload == QD32 else self.args.repetitions
            for repetition in range(1, repetitions + 1):
                all_comparisons.append(self.run_pair(workload, repetition, "candidate"))
                all_comparisons.append(self.run_pair(workload, repetition, "placebo"))
        if READ_BUFFERED in self.args.workloads:
            template = self.export / "source" / "random.bin"
            final_template_sha = remote_shell(
                self.server_host, "/usr/bin/sha256sum -- " + shlex.quote(str(template)), 180).split()[0]
            require(final_template_sha == self.template_hashes["random"],
                    "source template hash changed by end of read series")
            json_write(self.output / "receipts" / "final-source-template.json", {
                "path": str(template), "initial_sha256": self.template_hashes["random"],
                "final_sha256": final_template_sha, "unchanged": True})
        json_write(self.output / "receipts" / "paired-comparisons.json", all_comparisons)
        self.analyze(all_comparisons)

    def analyze(self, comparisons):
        trials = [json.loads(line) for line in self.trial_order_path.read_text().splitlines()]
        (self.output / "receipts" / "trials.csv").write_text("")
        with (self.output / "receipts" / "trials.csv").open("w", newline="") as stream:
            fields = ["execution_id", "workload", "repetition", "role", "pair_kind", "warmup",
                      "start_epoch_ns", "end_epoch_ns", "start_utc", "performance_value", "metric_name",
                      "initial_sha256", "final_sha256", "status"]
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(trials)
        summary = {"schema": 2, "status": "complete", "higher_speedup_means": "other arm faster",
                   "primary_read_metric": "1 GiB / complete FIO wrapper interval; FIO-internal read bw_bytes analyzed separately",
                   "note": "Noise bands are descriptive placebo ranges, not significance tests. Metrics are fresh-process cumulative count/total/min/max, never percentiles."}
        by_workload = {}
        for workload in self.args.workloads:
            workload_result = {}
            for pair_kind in ("candidate", "placebo"):
                rows = [row for row in comparisons if row["workload"] == workload and
                        row["pair_kind"] == pair_kind and not row["warmup"]]
                require(rows, "no measured pairs: {} {}".format(workload, pair_kind))
                speedups = [row["speedup_other_over_baseline"] for row in rows]
                logs = [row["log_speedup"] for row in rows]
                median_speedup = statistics.median(speedups)
                result = {"n_pairs": len(rows), "median_speedup": median_speedup,
                          "median_paired_percentage_change": (median_speedup - 1.0) * 100.0,
                          "min_speedup": min(speedups), "max_speedup": max(speedups),
                          "faster_pairs": sum(value > 1.0 for value in speedups),
                          "slower_pairs": sum(value < 1.0 for value in speedups),
                          "equal_pairs": sum(value == 1.0 for value in speedups),
                          "median_time_or_rate_by_repetition": {
                              str(row["repetition"]): row["speedup_other_over_baseline"] for row in rows},
                          "max_absolute_placebo_log_speedup": max(abs(value) for value in logs)}
                workload_result[pair_kind + "_vs_baseline"] = result
            candidate = workload_result["candidate_vs_baseline"]
            placebo = workload_result["placebo_vs_baseline"]
            workload_result["noise_analysis"] = {
                "candidate_median_outside_placebo_range": not (placebo["min_speedup"] <= candidate["median_speedup"] <= placebo["max_speedup"]),
                "candidate_pairs_exceeding_placebo_max_absolute_log": sum(
                    abs(row["log_speedup"]) > placebo["max_absolute_placebo_log_speedup"]
                    for row in comparisons if row["workload"] == workload and
                    row["pair_kind"] == "candidate" and not row["warmup"]),
                "placebo_descriptive_log_noise_band": [-placebo["max_absolute_placebo_log_speedup"],
                                                        placebo["max_absolute_placebo_log_speedup"]],
            }
            clears_noise_rule = (
                candidate["faster_pairs"] == candidate["n_pairs"] and
                math.log(candidate["median_speedup"]) > placebo["max_absolute_placebo_log_speedup"])
            workload_result["protocol_decision"] = {
                "decision": "CLEARED_PROTOCOL_NOISE_RULE" if clears_noise_rule else "NO_DEMONSTRATED_GAIN",
                "rule": "all candidate pairs faster AND log(median paired speedup) exceeds maximum absolute placebo log speedup",
                "scope": "descriptive decision for this workload and protocol only; not a universal win or significance classification",
            }
            if workload == READ_BUFFERED:
                internal = {}
                for pair_kind in ("candidate", "placebo"):
                    rows = [row for row in comparisons if row["workload"] == workload and
                            row["pair_kind"] == pair_kind and not row["warmup"]]
                    rates = [row["fio_internal_speedup_other_over_baseline"] for row in rows]
                    logs = [row["fio_internal_log_speedup"] for row in rows]
                    median = statistics.median(rates)
                    internal[pair_kind] = {
                        "n_pairs": len(rows), "median_speedup": median,
                        "median_paired_percentage_change": (median - 1.0) * 100.0,
                        "min_speedup": min(rates), "max_speedup": max(rates),
                        "faster_pairs": sum(value > 1.0 for value in rates),
                        "slower_pairs": sum(value < 1.0 for value in rates),
                        "equal_pairs": sum(value == 1.0 for value in rates),
                        "max_absolute_placebo_log_speedup": max(abs(value) for value in logs),
                        "speedups_by_repetition": {
                            str(row["repetition"]): row["fio_internal_speedup_other_over_baseline"]
                            for row in rows},
                    }
                candidate_internal = internal["candidate"]
                placebo_internal = internal["placebo"]
                internal_clears = (
                    candidate_internal["faster_pairs"] == candidate_internal["n_pairs"] and
                    math.log(candidate_internal["median_speedup"]) >
                    placebo_internal["max_absolute_placebo_log_speedup"])
                workload_result["fio_internal_read_rate_analysis"] = {
                    "metric": "FIO direction-internal read bw_bytes; distinct from complete wrapper rate",
                    "candidate_vs_baseline": candidate_internal,
                    "placebo_vs_baseline": placebo_internal,
                    "placebo_descriptive_log_noise_band": [
                        -placebo_internal["max_absolute_placebo_log_speedup"],
                        placebo_internal["max_absolute_placebo_log_speedup"]],
                    "protocol_decision": (
                        "CLEARED_PROTOCOL_NOISE_RULE" if internal_clears else "NO_DEMONSTRATED_GAIN"),
                }
            by_workload[workload] = workload_result
        summary["workloads"] = by_workload
        json_write(self.output / "summary.json", summary)
        with (self.output / "summary.csv").open("w", newline="") as stream:
            fields = ["workload", "comparison", "n_pairs", "median_speedup",
                      "median_paired_percentage_change", "min_speedup",
                      "max_speedup", "faster_pairs", "slower_pairs", "equal_pairs"]
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for workload, result in by_workload.items():
                for comparison in ("candidate_vs_baseline", "placebo_vs_baseline"):
                    writer.writerow({"workload": workload, "comparison": comparison,
                                     **{key: result[comparison][key] for key in fields[2:]}})

    def stop_server(self):
        if self.server_pid is not None:
            script = r'''
import os,signal,sys,time
pid=int(sys.argv[1]); start=int(sys.argv[2]); binary=sys.argv[3]; export=sys.argv[4]
def identity():
    stat=open('/proc/%d/stat'%pid,'rb').read().rsplit(b') ',1)[1].split()
    assert int(stat[19])==start
    assert os.readlink('/proc/%d/exe'%pid)==binary
    assert os.stat('/proc/%d'%pid).st_uid==os.getuid()
    assert os.fsencode(export) in open('/proc/%d/cmdline'%pid,'rb').read().split(b'\0')
try:
    identity(); os.kill(pid,signal.SIGTERM)
except ProcessLookupError: pass
for _ in range(200):
    if not os.path.exists('/proc/%d'%pid): break
    time.sleep(.1)
else:
    identity(); os.kill(pid,signal.SIGKILL)
    raise SystemExit('server required SIGKILL after exact identity check')
'''
            result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", self.server_host,
                                     "python3 -c {} {} {} {} {}".format(
                                         shlex.quote(script), self.server_pid, self.server_starttime,
                                         shlex.quote(str(self.server_binary)), shlex.quote(str(self.export)))],
                                    capture_output=True, text=True, timeout=30, env=clean_environment())
            self.cleanup_events.append({"server_stop_rc": result.returncode,
                                        "stdout": result.stdout, "stderr": result.stderr})
        if self.server_process is not None:
            try:
                server_rc = self.server_process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                self.server_process.terminate()
                server_rc = self.server_process.wait(timeout=10)
            self.server_log.close()
            self.cleanup_events.append({"server_ssh_wait_status": server_rc})
        if (self.runtime / "logs" / "server.log").exists():
            shutil.copyfile(self.runtime / "logs" / "server.log", self.output / "receipts" / "server.log")
        metrics_copy = self.output / "receipts" / "server-metrics.csv"
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes",
                        "{}:{}/server-metrics.csv".format(self.server_host, self.remote_runtime), str(metrics_copy)],
                       capture_output=True, timeout=30, env=clean_environment())
        for path in (self.runtime / "token",):
            if path.exists() or path.is_symlink():
                path.unlink()
        if self.remote_runtime_owned:
            remote_shell(self.server_host, "rm -f -- {0}; test ! -e {0}".format(
                shlex.quote(str(self.remote_runtime / "token"))))

    def cleanup(self):
        errors = []
        for execution_id in list(self.clients):
            try:
                self.stop_client(execution_id, required=False)
            except Exception as error:
                errors.append(str(error))
        try:
            self.stop_server()
        except Exception as error:
            errors.append(str(error))
        remaining_mounts = [target for target in local_command(["findmnt", "-rn", "-o", "TARGET"]).splitlines()
                            if target.startswith(str(self.runtime) + "/")]
        remaining_clients = [item["process"].pid for item in self.clients.values() if item["process"].poll() is None]
        remaining_server = ""
        if self.server_pid is not None:
            remaining_server = remote_shell(self.server_host,
                "if test -e /proc/{}; then printf present; fi".format(self.server_pid))
        report = {"cleanup_events": self.cleanup_events, "remaining_mounts": remaining_mounts,
                  "remaining_client_pids": remaining_clients,
                  "remaining_owned_server": bool(remaining_server.strip()), "errors": errors}
        report["complete"] = not remaining_mounts and not remaining_clients and not remaining_server.strip() and not errors
        json_write(self.output / "cleanup.json", report)
        return report["complete"]


def parse_args():
    default_root = "/dev/shm/vbaurfs-sshfs-opt.sBHgBN"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-client", required=True)
    parser.add_argument("--candidate-client", required=True)
    parser.add_argument("--placebo-client", help="defaults to baseline-client; SHA-256 must match baseline")
    parser.add_argument("--server", required=True)
    parser.add_argument("--lab-root", required=True,
                        help="existing private /dev/shm/vbaurfs-* root on iml310; never the active matrix root")
    parser.add_argument("--work-root", required=True,
                        help="existing private /dev/shm/vbaurfs-* root on iml39; never the active matrix root")
    parser.add_argument("--output", required=True)
    parser.add_argument("--label", default="readpair01")
    parser.add_argument("--repetitions", type=int, default=9, help="per read/short-workload pair (default 9)")
    parser.add_argument("--qd32-repetitions", type=int, default=5)
    parser.add_argument("--workloads", default=READ_BUFFERED,
                        help="comma list: read-buffered-1m[,randwrite-4k-qd1,append-microprobe,randwrite-4k-qd32]")
    parser.add_argument("--server-host", default="iml39.nyp-lab.ms.com")
    parser.add_argument("--server-ip", default="10.253.3.139")
    parser.add_argument("--server-workers", type=int, default=16)
    parser.add_argument("--fio", default=default_root + "/toolroot/usr/bin/fio")
    parser.add_argument("--fio-libaio", default=default_root + "/toolroot/usr/lib64/fio/fio-libaio.so")
    parser.add_argument("--microprobe", default=default_root + "/toolroot/usr/bin/networkfs-microprobe")
    parser.add_argument("--mount-helper", default=default_root + "/harness/mount-and-bench.sh")
    parser.add_argument("--discovery-helper", default=default_root + "/harness/discovery-workloads.sh")
    parser.add_argument("--battery-helper", default=default_root + "/harness/run-fuse-battery.sh")
    parser.add_argument("--ssh-bound", default=default_root + "/harness/ssh-bound")
    parser.add_argument("--microprobe-source", default=default_root + "/harness/microprobe.cpp")
    parser.add_argument("--baseline-source-tree", required=True,
                        help="baseline source root containing pinned client, metrics, and transport sources")
    parser.add_argument("--candidate-source-tree", required=True,
                        help="candidate source root; bytes must equal the current baseline source")
    parser.add_argument("--source-archive", required=True,
                        help="NFS-visible baseline source archive; SHA-256 must match the current source pin")
    arguments = parser.parse_args()
    arguments.workloads = arguments.workloads.split(",") if arguments.workloads else []
    require(arguments.server_workers > 0, "server-workers must be positive")
    return arguments


def main():
    args = parse_args()
    driver = Driver(args)
    completed = False
    try:
        driver.preflight()
        json_write(driver.output / "invocation.json", {
            "argv": sys.argv, "started_utc": iso_now(), "host": os.uname().nodename,
            "workloads": args.workloads, "repetitions": args.repetitions,
            "qd32_repetitions": args.qd32_repetitions,
            "environment_policy": "all VBAURFS_* and VB_* removed; PATH=/usr/bin:/bin:/usr/sbin:/sbin; LC_ALL=C",
            "configuration_contrast": {
                "baseline": "direct-read=true", "candidate": "direct-read=false",
                "placebo": "same current binary and baseline direct-read=true configuration",
                "direct_write": True, "client_binary_sha256_all_roles": CURRENT_BASE_CLIENT_SHA256,
            },
            "read_buffered_1m_definition": {
                "rw": "read", "readonly": True, "block_bytes": MIB,
                "file_bytes": GIB, "ioengine": "sync", "direct": 0, "invalidate": 1,
                "expected_io_bytes": GIB, "total_ios": "observed; must be positive",
                "primary_metric": "GiB source bytes * 1e9 / complete FIO wrapper interval ns",
                "secondary_metric": "FIO direction-internal read bw_bytes",
            },
            "qd32_definition": {
                "number_ios": 50000, "block_bytes": 4096, "file_bytes": GIB,
                "randrepeat": 1, "norandommap": 0, "time_based": 0,
                "buffer_pattern": "0x5a", "iodepth": 32,
                "deviation": "This private variant replaces the preserved time_based, randrepeat=0, norandommap=1 definition to obtain deterministic unique offsets and byte-comparable files. Do not compare these QD32 rates with that older protocol."}})
        driver.configure_and_start_server()
        driver.prepare_templates()
        driver.run_measurements()
        completed = True
    except Exception as error:
        if driver.output_ready:
            jsonl_append(driver.output / "failure.jsonl", {"utc": iso_now(), "type": type(error).__name__,
                                                           "error": str(error)})
        print("READ_CONFIG_PAIR_FAILED: {}".format(error), file=sys.stderr)
    cleanup_ok = False
    try:
        if driver.output_ready:
            cleanup_ok = driver.cleanup()
    except Exception as error:
        if driver.output_ready:
            jsonl_append(driver.output / "failure.jsonl", {"utc": iso_now(), "type": type(error).__name__,
                                                           "error": "cleanup driver failure: " + str(error)})
    if completed and cleanup_ok:
        try:
            # Binding inputs again catches any mid-run binary replacement.
            for role, path in driver.binaries.items():
                require(sha256_file(path) == driver.input_hashes[role], "client hash changed during run: " + role)
            require(sha256_file(driver.server_binary, driver.server_host) == driver.server_hash,
                    "server hash changed during run")
        except Exception as error:
            jsonl_append(driver.output / "failure.jsonl", {"utc": iso_now(), "type": type(error).__name__,
                                                           "error": str(error)})
            print("READ_CONFIG_PAIR_INCOMPLETE output={} cleanup_ok=True".format(driver.output), file=sys.stderr)
            return 1
        print("READ_CONFIG_PAIR_COMPLETE output={}".format(driver.output))
        return 0
    print("READ_CONFIG_PAIR_INCOMPLETE output={} cleanup_ok={}".format(driver.output, cleanup_ok), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
