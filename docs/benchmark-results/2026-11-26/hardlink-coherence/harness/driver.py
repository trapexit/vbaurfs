#!/usr/bin/env python3
"""Run one isolated vbaurfs/SSHFS comparison phase on iml310."""
import argparse
import ctypes
import datetime
import hashlib
import json
import math
import multiprocessing as mp
import os
import pathlib
import platform
import queue
import secrets
import shlex
import signal
import statistics
import subprocess
import sys
import time

import backend as bh

MIB = 1024 * 1024
RECORD = 16 * 1024
CLIENT_PIN = "2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d"
SERVER_PIN = "596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1"
SSHFS_PIN = "bd0cfdca025f0fc85d39272a05fb0ba709ba1b91b001d7d7428ddbe3d38ebea8"
FIO_PIN = "534a63f5b4a33ab58b55867b4f451d5c7cd1d894bec53037fc47d1705182029b"
PLUGIN_PIN = "507cc15ca2f11ed2459b6929fc2e823fbdabf431335a343898551e3fb7d73c09"
SAFE_PREFIX = "/dev/shm/vbaurfs-parity-impl."


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def ns():
    return time.perf_counter_ns()


def ascii_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as stream:
        for block in iter(lambda: stream.read(8 * MIB), b""):
            digest.update(block)
    return digest.hexdigest()


def command(argv, timeout=120, stdout=None, env=None, check=True, stdin=None):
    return subprocess.run(argv, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                          stdout=stdout if stdout is not None else subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=check, env=env)


def ssh(host, argv, timeout=120, stdout=None, check=True):
    return command(["ssh", "-T", "-o", "BatchMode=yes", host] + argv,
                   timeout=timeout, stdout=stdout, check=check)


def remote_json(host, argv, timeout=240):
    result = ssh(host, argv, timeout=timeout)
    text = result.stdout.decode("ascii").strip()
    return json.loads(text.splitlines()[-1])


def percentile(values, probability):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(probability * len(ordered)) - 1)]


def time_stats(values):
    if not values:
        return None
    return {"count": len(values), "min_ns": min(values),
            "p50_ns": percentile(values, 0.50), "p95_ns": percentile(values, 0.95),
            "p99_ns": percentile(values, 0.99), "max_ns": max(values),
            "mean_ns": sum(values) / len(values)}


def scrub_environment():
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("VBAURFS_"):
            del env[key]
    return env


def append_writer(path, writer, count, gate, ready, answers):
    result = {"writer": writer, "count": count, "record_bytes": RECORD,
              "expected_sha256": hashlib.sha256(b"".join(
                  bh.make_p4_record(writer, sequence, count) for sequence in range(count))).hexdigest(),
              "errors": [], "writes_completed": 0}
    fd = None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        ready.put(writer)
        gate.wait()
        for sequence in range(count):
            payload = bh.make_p4_record(writer, sequence, count)
            try:
                wrote = os.write(fd, payload)
                if wrote != RECORD:
                    raise OSError("short append: %d of %d" % (wrote, RECORD))
                result["writes_completed"] += 1
            except OSError as error:
                result["errors"].append({"stage": "write", "sequence": sequence,
                                         "errno": error.errno, "text": str(error)})
                break
        try:
            os.fsync(fd)
            result["fsync"] = "ok"
        except OSError as error:
            result["errors"].append({"stage": "fsync", "errno": error.errno, "text": str(error)})
            result["fsync"] = "error"
        try:
            os.close(fd)
            fd = None
            result["close"] = "ok"
        except OSError as error:
            result["errors"].append({"stage": "close", "errno": error.errno, "text": str(error)})
            result["close"] = "error"
        answers.put(result)
    except BaseException as error:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        result["errors"].append({"stage": "worker", "text": repr(error)})
        answers.put(result)


class Arm:
    def __init__(self, name, family, vb_extra=None, ssh_options=None, vb_binary=None):
        self.name = name
        self.family = family
        self.vb_extra = list(vb_extra or [])
        self.ssh_options = list(ssh_options or [])
        self.vb_binary = vb_binary or "vbaurfs-client"


class Study:
    def __init__(self, args):
        self.args = args
        self.root = pathlib.Path(args.root)
        self.bin = self.root / "bin"
        self.backend = self.bin / "backend.py"
        self.results = self.root / "results"
        self.mount_root = self.root / "mnt"
        self.export = self.root / "export"
        self.runtime = self.root / "runtime"
        self.state_path = self.runtime / "state.json"
        self.output = {"schema_version": 2, "phase": args.phase, "started_utc": utc(),
                       "arguments": vars(args).copy(), "append_trials": [], "fio_trials": [],
                       "visibility": [], "p4": [], "append_errors": [], "fallocate": [],
                       "cached_classification": [],
                       "events": []}
        self.state = {"schema_version": 1, "root": str(self.root), "phase": args.phase,
                      "driver_pid": os.getpid(), "driver_exe": os.path.realpath(sys.executable),
                      "mounts": [], "server": {}, "status": "starting"}
        self.clients = {}
        self.client_logs = {}
        self.mount_names = {}
        self.server_process = None
        self.server_log = None
        self.server_pid = None
        self.endpoint = None
        self.arms = []
        self.token = None

    def save(self):
        temporary = self.results / "results.json.tmp"
        with open(temporary, "w", encoding="ascii") as stream:
            json.dump(self.output, stream, indent=2, sort_keys=True, ensure_ascii=True)
            stream.write("\n")
        os.replace(temporary, self.results / "results.json")

    def event(self, name, **values):
        row = {"utc": utc(), "event": name}
        row.update(values)
        self.output["events"].append(row)
        self.save()
        with open(self.results / "events.jsonl", "a", encoding="ascii") as stream:
            stream.write(ascii_json(row) + "\n")
            stream.flush()

    def save_state(self):
        temporary = self.state_path.with_suffix(".tmp")
        with open(temporary, "w", encoding="ascii") as stream:
            json.dump(self.state, stream, indent=2, sort_keys=True, ensure_ascii=True)
            stream.write("\n")
        os.replace(temporary, self.state_path)

    def sync_server_state(self):
        if self.state_path.exists():
            command(["scp", "-q", "-o", "BatchMode=yes", str(self.state_path),
                     self.args.server_host + ":" + str(self.state_path)], check=False)

    def backend_remote(self, command_name, path, *extra, timeout=240):
        return remote_json(self.args.server_host,
                           ["python3", str(self.backend), command_name, str(path)] + list(extra),
                           timeout=timeout)

    def choose_arms(self):
        strict = [Arm("vb-direct", "vb"),
                  Arm("ssh-strict", "ssh", ssh_options=["sshfs_sync", "direct_io"])]
        cached = [Arm("vb-cached", "vb", vb_extra=["--no-direct-write"]),
                  Arm("ssh-cached", "ssh")]
        if self.args.phase == "preflight":
            arms = [Arm("vb-direct", "vb"), Arm("ssh-default", "ssh")]
        elif self.args.phase == "append":
            arms = strict + cached
        elif self.args.phase == "append-error":
            arms = cached
        elif self.args.phase == "cached-diagnose":
            arms = [Arm("vb-cached", "vb", vb_extra=["--no-direct-write"])]
        elif self.args.phase in ("read", "read-placebo", "smallread", "smallread-placebo"):
            arms = [Arm("vb-default", "vb"),
                    Arm("vb-ra512k", "vb", vb_extra=["--read-ahead-size", "524288"]),
                    Arm("vb-ra1m", "vb", vb_extra=["--read-ahead-size", "1048576"]),
                    Arm("ssh-default", "ssh"),
                    Arm("ssh-x4", "ssh", ssh_options=["max_conns=4"])]
            if self.args.phase in ("read-placebo", "smallread-placebo"):
                arms = [Arm("vb-default", "vb"), Arm("vb-placebo", "vb")]
        elif self.args.phase in ("multiwrite", "multi-placebo"):
            arms = [Arm("vb-w16", "vb", vb_extra=["--write-max-in-flight", "16"]),
                    Arm("vb-w8", "vb", vb_extra=["--write-max-in-flight", "8"]),
                    Arm("vb-w4", "vb", vb_extra=["--write-max-in-flight", "4"]),
                    Arm("ssh-x4", "ssh", ssh_options=["max_conns=4"])]
            if self.args.phase == "multi-placebo":
                arms = [Arm("vb-w16", "vb", vb_extra=["--write-max-in-flight", "16"]),
                        Arm("vb-w16-placebo", "vb", vb_extra=["--write-max-in-flight", "16"])]
        elif self.args.phase in ("randwrite", "rand-placebo"):
            arms = [Arm("vb-default", "vb"), Arm("ssh-default", "ssh"),
                    Arm("ssh-x4", "ssh", ssh_options=["max_conns=4"])]
            if self.args.phase == "rand-placebo":
                arms = [Arm("vb-default", "vb"), Arm("vb-placebo", "vb")]
        elif self.args.phase == "randgrid":
            arms = [
                Arm("vb-d32", "vb", vb_extra=["--write-max-in-flight", "32"]),
                Arm("vb-d32-c4k", "vb", vb_extra=["--write-max-in-flight", "32",
                                                   "--write-coalesce-size", "4096"]),
                Arm("vb-d64", "vb", vb_extra=["--write-max-in-flight", "64"]),
                Arm("vb-d64-c4k", "vb", vb_extra=["--write-max-in-flight", "64",
                                                   "--write-coalesce-size", "4096"]),
                Arm("vb-d32-c4k-t16", "vb", vb_extra=["--write-max-in-flight", "32",
                                                       "--write-coalesce-size", "4096",
                                                       "--fuse-read-threads", "16"]),
                Arm("vb-d32-c4k-t32", "vb", vb_extra=["--write-max-in-flight", "32",
                                                       "--write-coalesce-size", "4096",
                                                       "--fuse-read-threads", "32"]),
                Arm("ssh-default", "ssh"),
                Arm("ssh-x4", "ssh", ssh_options=["max_conns=4"])]
        elif self.args.phase == "randlow":
            arms = [
                Arm("vb-default", "vb"),
                Arm("vb-d32", "vb", vb_extra=["--write-max-in-flight", "32"]),
                Arm("vb-d32-t1", "vb", vb_extra=["--write-max-in-flight", "32",
                                                  "--fuse-read-threads", "1"]),
                Arm("vb-d32-t2", "vb", vb_extra=["--write-max-in-flight", "32",
                                                  "--fuse-read-threads", "2"]),
                Arm("vb-d32-t4", "vb", vb_extra=["--write-max-in-flight", "32",
                                                  "--fuse-read-threads", "4"]),
                Arm("ssh-default", "ssh"),
                Arm("ssh-x4", "ssh", ssh_options=["max_conns=4"])]
        else:
            raise ValueError(self.args.phase)
        for arm in arms:
            if arm.name == "vb-default":
                arm.vb_extra.extend(self.args.candidate_vb_extra)
        if self.args.baseline_client_sha256 and self.args.phase in ("read", "smallread", "multiwrite", "randwrite", "randgrid", "randlow"):
            if self.args.phase == "multiwrite":
                arms.insert(0, Arm("vb-baseline-w2", "vb", vb_extra=["--write-max-in-flight", "2"],
                                   vb_binary="vbaurfs-client-baseline"))
            arms.insert(0, Arm("vb-baseline", "vb", vb_binary="vbaurfs-client-baseline"))
        if self.args.phase in ("multiwrite", "multi-placebo") and "vb-w16-bytes2m" in self.args.arms.split(","):
            arms.append(Arm("vb-w16-bytes2m", "vb",
                            vb_extra=["--write-max-in-flight", "16", "--write-max-in-flight-bytes", "2097152"]))
        if self.args.phase in ("multiwrite", "multi-placebo") and "vb-w16-bytes1m" in self.args.arms.split(","):
            arms.append(Arm("vb-w16-bytes1m", "vb",
                            vb_extra=["--write-max-in-flight", "16", "--write-max-in-flight-bytes", "1048576"]))
        if self.args.arms:
            wanted = self.args.arms.split(",")
            if (self.args.baseline_client_sha256 and self.args.phase in
                    ("read", "smallread", "multiwrite", "randwrite", "randgrid", "randlow") and
                    "vb-baseline" not in wanted):
                wanted.insert(0, "vb-baseline")
            arms = [arm for arm in arms if arm.name in wanted]
            if len(arms) != len(wanted):
                raise RuntimeError("unknown or duplicate --arms selection")
        self.arms = arms
        self.output["arms"] = [{"name": arm.name, "family": arm.family,
                                "vb_extra": arm.vb_extra, "ssh_options": arm.ssh_options,
                                "vb_binary": arm.vb_binary}
                               for arm in arms]

    def start(self):
        if not self.args.root.startswith(SAFE_PREFIX) or ".." in self.root.parts:
            raise RuntimeError("unsafe runtime root")
        if not platform.node().startswith("iml310"):
            raise RuntimeError("driver must run on iml310")
        if self.results.exists() or self.mount_root.exists():
            raise RuntimeError("runtime results/mount roots already exist")
        self.results.mkdir()
        self.mount_root.mkdir()
        self.runtime.mkdir(exist_ok=True)
        self.save_state()
        self.token = secrets.token_hex(32) + "\n"
        token_path = self.root / "auth.token"
        token_path.write_text(self.token, encoding="ascii")
        token_path.chmod(0o600)
        command(["scp", "-q", "-o", "BatchMode=yes", str(token_path),
                 self.args.server_host + ":" + str(token_path)])
        ssh(self.args.server_host, ["chmod 600 %s" % token_path])
        client_sha = sha256_file(self.bin / "vbaurfs-client")
        server_sha = ssh(self.args.server_host,
                         ["sha256sum %s" % (self.bin / "vbaurfs-server")]).stdout.decode("ascii").split()[0]
        sshfs_sha = sha256_file(self.args.sshfs)
        fio_sha = sha256_file(self.args.fio)
        plugin_sha = sha256_file(self.args.libaio_plugin)
        expected = [(client_sha, self.args.client_sha256, "client"),
                    (server_sha, self.args.server_sha256, "server"),
                    (sshfs_sha, SSHFS_PIN, "sshfs"), (fio_sha, FIO_PIN, "fio"),
                    (plugin_sha, PLUGIN_PIN, "fio libaio plugin")]
        for actual, wanted, label in expected:
            if actual != wanted:
                raise RuntimeError("%s hash mismatch: %s != %s" % (label, actual, wanted))
        self.output["binary_sha256"] = {"client": client_sha, "server": server_sha,
                                       "sshfs": sshfs_sha, "fio": fio_sha, "fio_libaio": plugin_sha}
        if self.args.baseline_client_sha256:
            baseline_path = self.bin / "vbaurfs-client-baseline"
            baseline_sha = sha256_file(baseline_path)
            if baseline_sha != self.args.baseline_client_sha256:
                raise RuntimeError("baseline companion client hash mismatch")
            self.output["binary_sha256"]["baseline_client"] = baseline_sha
        self.output["versions"] = {
            "client": command([str(self.bin / "vbaurfs-client"), "--version"]).stdout.decode("ascii").strip(),
            "sshfs": command([str(self.args.sshfs), "--version"]).stdout.decode("ascii").strip(),
            "fio": command([str(self.args.fio), "--version"]).stdout.decode("ascii").strip(),
            "python": sys.version, "client_kernel": platform.release()}
        self.output["hosts"] = {
            "client": {"hostname": platform.node(), "loadavg": pathlib.Path("/proc/loadavg").read_text().strip(),
                       "shm": command(["df", "-T", str(self.root)]).stdout.decode("ascii")},
            "server": {"hostname": ssh(self.args.server_host, ["hostname"]).stdout.decode("ascii").strip(),
                       "loadavg": ssh(self.args.server_host, ["cat /proc/loadavg"]).stdout.decode("ascii").strip(),
                       "shm": ssh(self.args.server_host, ["df -T /dev/shm"]).stdout.decode("ascii")}}
        inherited = sorted(key for key in os.environ if key.startswith("VBAURFS_"))
        remote_inherited = ssh(self.args.server_host,
            ["python3 -c 'import os; print(\",\".join(sorted(k for k in os.environ if k.startswith(\"VBAURFS_\"))))'"]
            ).stdout.decode("ascii").strip()
        if inherited or remote_inherited:
            raise RuntimeError("instrumented VBAURFS environment: client=%r server=%r" %
                               (inherited, remote_inherited))
        self.output["metrics_environment"] = {"client_inherited": inherited,
                                             "server_inherited": remote_inherited,
                                             "metrics_enabled": self.args.metrics,
                                             "purpose": "diagnostic engagement only" if self.args.metrics else "uninstrumented timing"}
        control = self.root / "runtime/client-control"
        control.write_bytes(b"client-positive-control\n")
        if control.read_bytes() != b"client-positive-control\n":
            raise RuntimeError("client positive control failed")
        control.unlink()
        remote_control = self.export / ".server-control"
        self.backend_remote("empty", remote_control)
        st = self.backend_remote("stat", remote_control, "--unlink")
        if st["size"] != 0:
            raise RuntimeError("server positive control failed")
        self.output["positive_controls"] = {"client_readback": True, "server_readback": True}
        self.save()
        self.start_server()
        self.choose_arms()
        self.mount_all()

    def start_server(self):
        probe = ("import socket;s=socket.socket();s.bind((%r,0));print(s.getsockname()[1]);s.close()" %
                 self.args.server_ip)
        port = int(ssh(self.args.server_host, ["python3 -c %s" % shlex.quote(probe)]
                       ).stdout.decode("ascii").strip())
        self.endpoint = "%s:%d" % (self.args.server_ip, port)
        server_bin = self.bin / "vbaurfs-server"
        common = [str(server_bin), "--export", str(self.export), "--listen", self.endpoint,
                  "--workers", "16", "--auth-token-file", str(self.root / "auth.token")]
        dump = ssh(self.args.server_host, common + ["--dump-config"]).stdout.decode("ascii")
        if self.token in dump:
            raise RuntimeError("server dump-config exposed token")
        (self.results / "server-config.ini").write_text(dump, encoding="ascii")
        if self.args.metrics:
            argv = ["env", "VBAURFS_METRICS=1"] + common
        else:
            argv = ["env", "-u", "VBAURFS_METRICS", "-u", "VBAURFS_METRICS_FILE",
                    "-u", "VBAURFS_METRICS_INTERVAL_SECONDS"] + common
        if self.args.file_limit_kb:
            argv = ["bash", str(self.bin / "limit-exec.sh"), str(self.args.file_limit_kb)] + argv
        self.output["server_command"] = ["ssh", self.args.server_host, "bash",
                                         str(self.bin / "ssh-bound")] + argv
        self.server_log = open(self.results / "server.log", "wb")
        self.server_process = subprocess.Popen(
            ["ssh", "-T", "-o", "BatchMode=yes", self.args.server_host, "bash",
             str(self.bin / "ssh-bound")] + argv,
            stdout=self.server_log, stderr=subprocess.STDOUT, env=scrub_environment())
        self.state["server"] = {"host": self.args.server_host, "endpoint": self.endpoint,
                                "executable": str(server_bin), "running": True, "pid": None}
        self.save_state()
        for unused in range(200):
            line = ssh(self.args.server_host, ["ss -ltn 'sport = :%d'" % port]).stdout.decode("ascii")
            if "LISTEN" in line:
                break
            if self.server_process.poll() is not None:
                raise RuntimeError("server exited before listening")
            time.sleep(0.05)
        else:
            raise RuntimeError("server listener timeout")
        found = self.backend_remote("find-pid", server_bin)
        if len(found["pids"]) != 1:
            raise RuntimeError("owned server PID lookup failed: %r" % found)
        self.server_pid = found["pids"][0]
        self.state["server"]["pid"] = self.server_pid
        self.save_state()
        identity = remote_json(self.args.server_host,
                               ["python3", str(self.backend), "pid-exe", str(self.server_pid)])
        if identity["exe"] != str(server_bin):
            raise RuntimeError("server executable identity mismatch")
        self.output["server"] = {"endpoint": self.endpoint, "pid": self.server_pid,
                                 "listener_positive": True, "executable_identity_positive": True}
        self.event("server_ready", endpoint=self.endpoint, pid=self.server_pid)
        self.sync_server_state()

    def client_environment(self):
        env = scrub_environment()
        if self.args.metrics:
            env["VBAURFS_METRICS"] = "1"
        return env

    def client_argv(self, arm, mount):
        if arm.family == "vb":
            return [str(self.bin / arm.vb_binary), "--server", self.endpoint,
                    "--mount", str(mount), "--auth-token-file", str(self.root / "auth.token")] + arm.vb_extra
        options = ["BatchMode=yes", "default_permissions", "idmap=user"] + arm.ssh_options
        return [str(self.args.sshfs), "%s:%s" % (self.args.server_host, self.export),
                str(mount), "-f", "-o", ",".join(options)]

    def mount_one(self, arm, suffix=""):
        name = arm.name + suffix
        mount = self.mount_root / name
        mount.mkdir()
        argv = self.client_argv(arm, mount)
        if arm.family == "vb":
            dump = command(argv + ["--dump-config"], env=scrub_environment()).stdout.decode("ascii")
            if self.token in dump:
                raise RuntimeError("client dump-config exposed token")
            (self.results / (name + "-config.ini")).write_text(dump, encoding="ascii")
            if arm.name in ("vb-default", "vb-baseline"):
                configured = dict(line.split("=", 1) for line in dump.splitlines() if "=" in line)
                for option, compiled_default in (("--fuse-read-threads", "8"),
                                                 ("--write-max-in-flight", "16")):
                    if option not in self.args.candidate_vb_extra:
                        continue
                    if arm.name == "vb-baseline":
                        expected = compiled_default
                    else:
                        index = self.args.candidate_vb_extra.index(option)
                        if (index + 1 >= len(self.args.candidate_vb_extra) or
                                self.args.candidate_vb_extra[index + 1].startswith("--")):
                            raise RuntimeError("candidate option requires a value: " + option)
                        expected = self.args.candidate_vb_extra[index + 1]
                    actual = configured.get(option[2:])
                    if actual != expected:
                        raise RuntimeError("effective %s mismatch on %s: expected %s got %r" %
                                           (option, arm.name, expected, actual))
                    self.output.setdefault("candidate_option_assertions", []).append(
                        {"arm": arm.name, "option": option, "expected": expected, "actual": actual})
        log = open(self.results / (name + ".log"), "wb")
        process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=self.client_environment())
        self.clients[name] = process
        self.client_logs[name] = log
        self.mount_names[name] = arm
        state_mount = {"name": name, "mount": str(mount), "pid": process.pid,
                       "executable": str(self.bin / arm.vb_binary) if arm.family == "vb" else str(self.args.sshfs),
                       "mounted": False}
        self.state["mounts"].append(state_mount)
        self.save_state()
        for unused in range(240):
            if os.path.ismount(mount):
                break
            if process.poll() is not None:
                raise RuntimeError("mount exited: %s rc=%r" % (name, process.returncode))
            time.sleep(0.05)
        else:
            raise RuntimeError("mount timeout: %s" % name)
        state_mount["mounted"] = True
        self.save_state()
        actual_exe = os.path.realpath("/proc/%d/exe" % process.pid)
        if actual_exe != state_mount["executable"]:
            raise RuntimeError("mount executable mismatch for %s: %s" % (name, actual_exe))
        self.output.setdefault("mount_commands", {})[name] = argv
        self.output.setdefault("mount_table", []).extend(
            line for line in pathlib.Path("/proc/self/mounts").read_text().splitlines() if str(mount) in line)
        self.output.setdefault("mount_identity", {})[name] = {
            "pid": process.pid, "exe": actual_exe, "ismount": True,
            "findmnt": command(["findmnt", "-T", str(mount), "-n", "-o", "SOURCE,FSTYPE,OPTIONS"]
                               ).stdout.decode("ascii").strip()}
        self.event("mount_ready", arm=name, pid=process.pid)

    def mount_all(self):
        second = self.args.phase == "append"
        for arm in self.arms:
            self.mount_one(arm)
            if second:
                self.mount_one(arm, "-b")
        if self.args.file_limit_kb and any(arm.family == "ssh" for arm in self.arms):
            # Reconfigure SSHFS mounts to use a private size-limited SFTP server.
            self.remount_limited_sftp()

    def remount_limited_sftp(self):
        # This method is called only after the normal mounts have proven their
        # identities. It replaces each SSHFS mount with the same options plus
        # a private sftp_server wrapper enforcing the requested file cap.
        for name, arm in list(self.mount_names.items()):
            if arm.family != "ssh":
                continue
            self.close_mount(name)
        server_path = ssh(self.args.server_host,
                          ["test -x /usr/libexec/openssh/sftp-server && printf /usr/libexec/openssh/sftp-server"]
                          ).stdout.decode("ascii").strip()
        wrapper = self.bin / "sftp-limit"
        wrapper.write_text("#!/bin/bash\nset -euo pipefail\ntrap '' XFSZ\nulimit -f %d\nexec %s \"$@\"\n" %
                           (self.args.file_limit_kb, server_path), encoding="ascii")
        wrapper.chmod(0o700)
        command(["scp", "-q", "-o", "BatchMode=yes", str(wrapper),
                 self.args.server_host + ":" + str(wrapper)])
        for name, arm in list(self.mount_names.items()):
            if arm.family != "ssh":
                continue
            mount = self.mount_root / name
            argv = self.client_argv(arm, mount) + ["-o", "sftp_server=" + str(wrapper)]
            log = open(self.results / (name + "-limited.log"), "wb")
            process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=self.client_environment())
            self.clients[name] = process
            self.client_logs[name] = log
            state_mount = next(row for row in self.state["mounts"] if row["name"] == name)
            state_mount.update({"pid": process.pid, "mounted": False})
            self.output["mount_commands"][name + "-limited"] = argv
            for unused in range(240):
                if os.path.ismount(mount):
                    break
                if process.poll() is not None:
                    raise RuntimeError("limited SFTP mount exited")
                time.sleep(0.05)
            else:
                raise RuntimeError("limited SFTP mount timeout")
            state_mount["mounted"] = True
            state_mount["pid"] = process.pid
            self.save_state()
            self.event("limited_sftp_ready", arm=name, pid=process.pid)

    def append_payload(self):
        total = self.args.append_mib * MIB
        block = bytes(range(256)) * (RECORD // 256)
        result = bytearray(total)
        for index in range(total // RECORD):
            record = index.to_bytes(8, "little") + b"VBPAPPND" * 2 + block[24:]
            result[index * RECORD:(index + 1) * RECORD] = record
        return bytes(result)

    def append_trial(self, arm, rep, measured, data, digest):
        filename = "append-%s-r%d-%s.bin" % (arm.name, rep, "measured" if measured else "warm")
        path = self.mount_root / arm.name / filename
        backend_path = self.export / filename
        view = memoryview(data)
        latencies = []
        open_start = ns()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        data_start = ns()
        try:
            for index in range(len(data) // RECORD):
                start = ns()
                wrote = os.write(fd, view[index * RECORD:(index + 1) * RECORD])
                end = ns()
                if wrote != RECORD:
                    raise RuntimeError("short append: %d" % wrote)
                latencies.append(end - start)
            data_end = ns()
            fsync_start = ns()
            os.fsync(fd)
            fsync_end = ns()
        finally:
            close_start = ns()
            os.close(fd)
            close_end = ns()
        st = os.stat(path)
        if st.st_size != len(data):
            raise RuntimeError("append client size mismatch")
        trial = {"workload": "append-16k", "arm": arm.name, "rep": rep, "measured": measured,
                 "bytes": len(data), "records": len(data) // RECORD, "expected_sha256": digest,
                 "open_ns": data_start - open_start, "write_ns": data_end - data_start,
                 "fsync_ns": fsync_end - fsync_start, "close_ns": close_end - close_start,
                 "open_to_close_ns": close_end - open_start,
                 "data_mib_per_s": len(data) * 1e9 / ((data_end - data_start) * MIB),
                 "open_to_close_mib_per_s": len(data) * 1e9 / ((close_end - open_start) * MIB),
                 "client_size_after_close": st.st_size, "latency": time_stats(latencies),
                 "latency_scope": "application os.write(16 KiB) calls; close and fsync timed separately"}
        backend_attempts = []
        for attempt in range(6):
            verified = self.backend_remote("hash", backend_path, "--size", str(len(data)),
                                           "--sha256", digest, "--unlink")
            backend_attempts.append(verified)
            if verified["ok"]:
                break
            if attempt < 5:
                time.sleep(0.2)
        trial["backend_attempts"] = backend_attempts
        trial["backend"] = backend_attempts[-1]
        trial["backend_ok"] = backend_attempts[-1]["ok"]
        trial["backend_ok_immediately_after_close"] = backend_attempts[0]["ok"]
        trial["long_one_writer_tagged_order_ok"] = trial["backend_ok"]
        trial["tagged_order_proof"] = ("direct backend sha256 of every byte; each record's first eight "
                                        "bytes are its increasing little-endian sequence index")
        self.output["append_trials"].append(trial)
        self.save()

    def run_append(self):
        data = self.append_payload()
        digest = hashlib.sha256(data).hexdigest()
        self.output["append_workload"] = {
            "bytes_per_trial": len(data), "record_bytes": RECORD, "flags": "O_WRONLY|O_CREAT|O_EXCL|O_APPEND",
            "write_fsync_close_boundary": "complete data loop, explicit fsync on open fd, then close",
            "rounds": self.args.rounds, "strict_pair": ["vb-direct", "ssh-strict"],
            "cached_pair": ["vb-cached", "ssh-cached"]}
        lookup = {arm.name: arm for arm in self.arms}
        selected = [arm for arm in self.arms]
        for arm in selected:
            self.append_trial(arm, -1, False, data, digest)
        pairs = [(["vb-direct", "ssh-strict"], "strict"),
                 (["vb-cached", "ssh-cached"], "cached")]
        pairs = [(names, label) for names, label in pairs if all(name in lookup for name in names)]
        for rep in range(self.args.rounds):
            ordered_pairs = pairs if rep % 2 == 0 else list(reversed(pairs))
            for names, label in ordered_pairs:
                ordered = names if rep % 2 == 0 else list(reversed(names))
                for name in ordered:
                    self.append_trial(lookup[name], rep, True, data, digest)
        if all(name in lookup for name in ("vb-direct", "ssh-strict", "vb-cached", "ssh-cached")):
            for arm in selected:
                self.visibility_trial(arm)
            for arm in selected:
                self.p4_trial(arm)
        self.event("append_complete", measured_trials=sum(row["measured"] for row in self.output["append_trials"]))

    def mounted_read(self, path, size, digest, timeout=4):
        argv = ["python3", str(self.backend), "read-mounted", str(path),
                "--size", str(size), "--sha256", digest, "--direct"]
        start = ns()
        try:
            result = command(argv, timeout=timeout, check=False)
            row = {"returncode": result.returncode, "elapsed_ns": ns() - start,
                   "stderr": result.stderr.decode("ascii", "replace")[-1000:]}
            if result.stdout.strip():
                row.update(json.loads(result.stdout.decode("ascii").strip().splitlines()[-1]))
            return row
        except subprocess.TimeoutExpired:
            return {"ok": False, "timeout": True, "elapsed_ns": ns() - start}

    def visibility_trial(self, arm):
        filename = "visibility-%s.bin" % arm.name
        backend_path = self.export / filename
        self.backend_remote("empty", backend_path)
        payload = bh.make_p4_record(9, 3, 1)
        digest = hashlib.sha256(payload).hexdigest()
        path_a = self.mount_root / arm.name / filename
        path_b = self.mount_root / (arm.name + "-b") / filename
        fd = os.open(path_a, os.O_WRONLY | os.O_APPEND)
        write_start = ns()
        wrote = os.write(fd, payload)
        write_end = ns()
        if wrote != len(payload):
            raise RuntimeError("short visibility append")
        immediate = self.mounted_read(path_b, len(payload), digest)
        fsync_start = ns()
        fsync_error = None
        try:
            os.fsync(fd)
        except OSError as error:
            fsync_error = error.errno
        fsync_end = ns()
        os.close(fd)
        after_fsync = self.mounted_read(path_b, len(payload), digest)
        polls = 0
        final = after_fsync
        while not final.get("ok") and polls < 10:
            time.sleep(0.2)
            polls += 1
            final = self.mounted_read(path_b, len(payload), digest)
        backend = self.backend_remote("hash", backend_path, "--size", str(len(payload)),
                                      "--sha256", digest, "--unlink")
        row = {"arm": arm.name, "write_ns": write_end - write_start, "fsync_ns": fsync_end - fsync_start,
               "fsync_error": fsync_error, "immediate_second_mount": immediate,
               "after_fsync_second_mount": after_fsync, "eventual_second_mount": final,
               "extra_polls": polls, "backend": backend,
               "immediate_pass": bool(immediate.get("ok")) and fsync_error is None}
        self.output["visibility"].append(row)
        self.save()

    def p4_trial(self, arm):
        count = self.args.p4_records
        filename = "p4-%s.bin" % arm.name
        backend_path = self.export / filename
        self.backend_remote("empty", backend_path)
        context = mp.get_context("fork")
        gate = context.Event()
        ready = context.Queue()
        answers = context.Queue()
        children = []
        for writer in range(2):
            # Each process uses its own independently mounted namespace path.
            mounted_path = self.mount_root / (arm.name + ("-b" if writer else "")) / filename
            child = context.Process(target=append_writer,
                                    args=(str(mounted_path), writer, count, gate, ready, answers))
            child.start()
            children.append(child)
        try:
            for unused in range(2):
                ready.get(timeout=60)
            start = ns()
            gate.set()
            writers = [answers.get(timeout=180) for unused in range(2)]
            wall = ns() - start
            for child in children:
                child.join(timeout=10)
                if child.exitcode != 0:
                    raise RuntimeError("P4 child exit %r" % child.exitcode)
            verified = self.backend_remote("verify-p4", backend_path, "--writers", "2",
                                           "--count", str(count), "--record-size", str(RECORD), "--unlink")
            errors = [{"writer": row["writer"], "errors": row["errors"]} for row in writers if row["errors"]]
            ok = verified["ok"] and not errors and all(row["writes_completed"] == count for row in writers)
            self.output["p4"].append({"arm": arm.name, "records_per_writer": count,
                                      "record_bytes": RECORD, "wall_ns": wall, "writers": writers,
                                      "backend_verification": verified, "writer_errors": errors, "ok": ok})
            self.save()
        finally:
            gate.set()
            for child in children:
                if child.is_alive():
                    child.terminate()
                child.join(timeout=5)

    def run_cached_diagnose(self):
        data = self.append_payload()
        digest = hashlib.sha256(data).hexdigest()
        arm = self.arms[0]
        self.append_trial(arm, -2, False, data, digest)
        trial = self.output["append_trials"][-1]
        filename = "append-%s-r-2-warm.bin" % arm.name
        entry = {"expected_sha256": digest, "immediate_backend_ok":
                 trial["backend_ok_immediately_after_close"], "eventual_backend_ok": trial["backend_ok"],
                 "backend_attempts": trial["backend_attempts"],
                 "hostile_timing": "%d back-to-back 16 KiB appends, then fsync, close and immediate backend read" % (len(data) // RECORD)}
        if not trial["backend_ok"]:
            entry["classification"] = self.backend_remote(
                "classify-append", self.export / filename, "--size", str(len(data)), "--unlink", timeout=600)
        self.output["cached_classification"].append(entry)
        self.save()

    def run_append_errors(self):
        for arm in self.arms:
            filename = "error-%s.bin" % arm.name
            path = self.mount_root / arm.name / filename
            backend_path = self.export / filename
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
            payload = bh.make_p4_record(4, 0, self.args.error_records)
            errors = []
            completed = 0
            for sequence in range(self.args.error_records):
                payload = bh.make_p4_record(4, sequence, self.args.error_records)
                try:
                    wrote = os.write(fd, payload)
                    if wrote != RECORD:
                        raise OSError("short error append")
                    completed += 1
                except OSError as error:
                    errors.append({"stage": "write", "sequence": sequence,
                                   "errno": error.errno, "text": str(error)})
                    break
            for stage, call in (("fsync", lambda: os.fsync(fd)), ("close", lambda: os.close(fd))):
                try:
                    call()
                    errors.append({"stage": stage, "errno": 0, "text": "ok"})
                except OSError as error:
                    errors.append({"stage": stage, "errno": error.errno, "text": str(error)})
            stat = self.backend_remote("stat", backend_path)
            prefix_records = min(completed, stat["size"] // RECORD)
            expected = b"".join(bh.make_p4_record(4, sequence, self.args.error_records)
                                for sequence in range(prefix_records))
            backend = self.backend_remote("hash", backend_path, "--size", str(len(expected)),
                                          "--sha256", hashlib.sha256(expected).hexdigest(), "--unlink")
            reported = [row for row in errors if row["errno"] in (27, 5)]
            row = {"arm": arm.name, "file_limit_kb": self.args.file_limit_kb,
                   "records_attempted": self.args.error_records, "records_returned": completed,
                   "calls": errors, "backend": backend,
                   "error_prefix_records": prefix_records,
                   "backend_prefix_ok": backend["ok"],
                   "prefix_order_proof": "whole backend sha256 of deterministic tagged records 0..prefix_records-1",
                   "error_reported": bool(reported),
                   "deferred_error": completed == self.args.error_records and bool(reported)}
            self.output["append_errors"].append(row)
            self.save()
        self.event("append_errors_complete")

    def native_fallocate(self, arm):
        filename = "native-fallocate-%s.bin" % arm.name
        path = self.mount_root / arm.name / filename
        size = 16 * MIB
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        result = {"arm": arm.name, "method": "libc fallocate -> Linux fallocate(2), no posix_fallocate emulation",
                  "mode": 0, "offset": 0, "length": size}
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fallocate = libc.fallocate
            fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_long, ctypes.c_long]
            fallocate.restype = ctypes.c_int
            call_start = ns()
            rc = fallocate(fd, 0, 0, size)
            error_number = ctypes.get_errno() if rc else 0
            result.update({"returncode": rc, "errno": error_number,
                           "error": os.strerror(error_number) if error_number else "ok"})
            result["call_ns"] = ns() - call_start
        finally:
            os.close(fd)
        result["backend"] = self.backend_remote("stat", self.export / filename, "--unlink")
        if result["returncode"] == 0 and result["backend"]["size"] != size:
            raise RuntimeError("successful fallocate did not set requested size")
        result["native_reservation_positive"] = (result["returncode"] == 0 and
            result["backend"]["st_blocks"] * 512 >= size)
        self.output["fallocate"].append(result)
        self.save()

    def fio(self, label, base_args, jobs, expected_direction, expected_bytes_per_job,
            expected_jobs=1, verify_read=False, depth=None):
        output_path = self.results / (label + ".json")
        argv = [str(self.args.fio), "--output-format=json", "--eta=never",
                "--output=" + str(output_path)] + base_args
        for job_name, filename in jobs:
            argv += ["--name=" + job_name, "--filename=" + str(filename)]
        env = scrub_environment()
        env["LD_LIBRARY_PATH"] = str(pathlib.Path(self.args.libaio_plugin).parent.parent)
        stdout_path = self.results / (label + ".stdout.log")
        start = ns()
        with open(stdout_path, "wb") as stdout:
            result = command(argv, timeout=self.args.fio_timeout, stdout=stdout, env=env, check=False)
        wall = ns() - start
        if result.returncode != 0 or not output_path.exists():
            raise RuntimeError("FIO failed %s rc=%r stderr=%s" %
                               (label, result.returncode, result.stderr.decode("ascii", "replace")[-2000:]))
        data = json.loads(output_path.read_text(encoding="ascii"))
        if len(data.get("jobs", [])) != expected_jobs:
            raise RuntimeError("FIO job count mismatch %s: %d" % (label, len(data.get("jobs", []))))
        job_rows = []
        for job in data["jobs"]:
            if job["error"] != 0:
                raise RuntimeError("FIO job error %s: %r" % (label, job["error"]))
            operation = job[expected_direction]
            if operation["io_bytes"] != expected_bytes_per_job:
                raise RuntimeError("FIO byte mismatch %s: %r expected %d" %
                                   (label, operation["io_bytes"], expected_bytes_per_job))
            if operation.get("short_ios", 0) or operation.get("drop_ios", 0):
                raise RuntimeError("FIO short/dropped I/O in " + label)
            clat = operation["clat_ns"]
            row = {"jobname": job["jobname"], "io_bytes": operation["io_bytes"],
                   "total_ios": operation["total_ios"], "runtime_ms": operation["runtime"],
                   "mean_clat_ns": clat["mean"],
                   "p50_clat_ns": clat["percentile"]["50.000000"],
                   "p95_clat_ns": clat["percentile"]["95.000000"],
                   "p99_clat_ns": clat["percentile"]["99.000000"],
                   "bw_kib_per_s": operation["bw"], "iops": operation["iops"],
                   "job_runtime_ms": job.get("job_runtime"), "elapsed_s": job.get("elapsed"),
                   "iodepth_level": job.get("iodepth_level"),
                   "job_options": job.get("job options", {})}
            if depth is not None:
                levels = job.get("iodepth_level", {})
                if float(levels.get(str(depth), 0.0)) <= 0.0:
                    raise RuntimeError("FIO did not reach requested depth %d in %s: %r" %
                                       (depth, label, levels))
                row["requested_depth_positive"] = True
            if verify_read:
                if job["read"]["io_bytes"] < expected_bytes_per_job or job["read"]["total_ios"] <= 0:
                    raise RuntimeError("FIO CRC readback absent or short in " + label)
                verify_mode = (job.get("job options", {}).get("verify") or
                               data.get("global options", {}).get("verify"))
                if verify_mode != "crc32c":
                    raise RuntimeError("FIO verify mode missing in " + label)
                row["verify_read_bytes"] = job["read"]["io_bytes"]
                row["verify_read_ios"] = job["read"]["total_ios"]
            job_rows.append(row)
        summary = {"label": label, "command": argv, "returncode": result.returncode,
                   "wall_ns": wall, "global_options": data.get("global options", {}),
                   "jobs": job_rows, "consumer_bytes": expected_bytes_per_job * expected_jobs,
                   "consumer_mib_per_s": expected_bytes_per_job * expected_jobs * 1e9 / (wall * MIB),
                   "median_job_p50_clat_ns": statistics.median(row["p50_clat_ns"] for row in job_rows),
                   "median_job_p95_clat_ns": statistics.median(row["p95_clat_ns"] for row in job_rows),
                   "median_job_p99_clat_ns": statistics.median(row["p99_clat_ns"] for row in job_rows),
                   "percentile_aggregation": "median of per-job FIO clat percentiles, not pooled samples",
                   "wall_scope": "whole fio process, including setup and any requested verification"}
        return summary

    def make_read_sources(self):
        identities = []
        for index in range(4):
            path = self.export / ("read-source.%d.bin" % index)
            if index == 0:
                row = self.backend_remote("make-source", path, "--size", str(self.args.read_mib * MIB),
                                          "--block-size", str(128 * 1024), timeout=600)
            else:
                source = self.export / "read-source.0.bin"
                ssh(self.args.server_host, ["cp --reflink=auto --sparse=always %s %s" % (source, path)],
                    timeout=300)
                row = self.backend_remote("hash", path, "--size", str(self.args.read_mib * MIB),
                                          "--sha256", identities[0]["sha256"])
            identities.append(row)
        if len(set(row["sha256"] for row in identities)) != 1:
            raise RuntimeError("read source mismatch")
        self.output["read_sources"] = identities
        self.save()

    def run_read(self):
        self.make_read_sources()
        per_job_bytes = self.args.read_mib * MIB
        families = (["read-4k"] if self.args.phase.startswith("smallread") else
                    ["read-128k", "read-1m", "read-1m-x4"])
        for arm in self.arms:
            for family in families:
                self.read_trial(arm, family, -1, False, per_job_bytes)
        for rep in range(self.args.rounds):
            families = list(families)
            if rep % 2:
                families.reverse()
            arms = self.arms if rep % 2 == 0 else list(reversed(self.arms))
            for family in families:
                for arm in arms:
                    self.read_trial(arm, family, rep, True, per_job_bytes)
        for index in range(4):
            ssh(self.args.server_host, ["rm -f -- %s" % (self.export / ("read-source.%d.bin" % index))])
        self.event("read_complete")

    def read_trial(self, arm, family, rep, measured, per_job_bytes):
        mount = self.mount_root / arm.name
        common = ["--rw=read", "--readonly", "--ioengine=sync", "--direct=1", "--invalidate=1"]
        if family == "read-4k":
            jobs = [("r4k", mount / "read-source.0.bin")]
            common += ["--bs=4k", "--size=%dm" % self.args.read_mib,
                       "--number_ios=%d" % (per_job_bytes // 4096)]
        elif family == "read-128k":
            jobs = [("r128", mount / "read-source.0.bin")]
            common += ["--bs=128k", "--size=%dm" % self.args.read_mib,
                       "--number_ios=%d" % (per_job_bytes // (128 * 1024))]
        elif family == "read-1m":
            jobs = [("r1m", mount / "read-source.0.bin")]
            common += ["--bs=1m", "--size=%dm" % self.args.read_mib,
                       "--number_ios=%d" % (per_job_bytes // MIB)]
        else:
            jobs = [("r1mx4-%d" % index, mount / ("read-source.%d.bin" % index)) for index in range(4)]
            common += ["--bs=1m", "--size=%dm" % self.args.read_mib,
                       "--number_ios=%d" % (per_job_bytes // MIB)]
        expected_jobs = 4 if family.endswith("x4") else 1
        label = "fio-%s-%s-r%d%s" % (family, arm.name, rep, "" if measured else "-warm")
        trial = self.fio(label, common, jobs, "read", per_job_bytes, expected_jobs)
        trial.update({"family": family, "arm": arm.name, "rep": rep, "measured": measured})
        self.output["fio_trials"].append(trial)
        self.save()

    def run_multiwrite(self):
        for arm in self.arms:
            self.native_fallocate(arm)
        policies = ["default", "default-parallel", "none"]
        for arm in self.arms:
            for policy in policies:
                self.multi_trial(arm, policy, -1, False)
        for rep in range(self.args.rounds):
            ordered = policies if rep % 2 == 0 else list(reversed(policies))
            for policy in ordered:
                arms = self.arms if rep % 2 == 0 else list(reversed(self.arms))
                for arm in arms:
                    # One-MiB is a bounded three-rep exploration alongside the
                    # requested seven-rep two-MiB confirmation, not a new gate.
                    if arm.name == "vb-w16-bytes1m" and rep >= 3:
                        continue
                    self.multi_trial(arm, policy, rep, True)
        self.event("multiwrite_complete")

    def multi_trial(self, arm, policy, rep, measured):
        mount = self.mount_root / arm.name
        prefix = "mw-%s-%s-r%d%s" % (arm.name, policy, rep, "" if measured else "-warm")
        jobs = [("mw%d" % index, mount / (prefix + ".%d.bin" % index)) for index in range(4)]
        # No fallocate argument at all in either default policy. The explicit
        # none policy is symmetrical for all targets. create_serialize changes
        # only creation/reservation overlap, not the data or completion policy.
        args = ["--rw=write", "--bs=1m", "--size=%dm" % self.args.multi_mib,
                "--ioengine=sync", "--direct=0", "--end_fsync=0", "--fsync_on_close=0",
                "--buffer_pattern=0xac"]
        if policy == "none":
            args.append("--fallocate=none")
        elif policy == "default-parallel":
            args.append("--create_serialize=0")
        label = "fio-multi-%s-%s-r%d%s" % (arm.name, policy, rep, "" if measured else "-warm")
        trial = self.fio(label, args, jobs, "write", self.args.multi_mib * MIB, 4)
        trial.update({"family": "multi-write-1m-x4", "arm": arm.name, "rep": rep,
                      "measured": measured, "allocation_policy": policy,
                      "default_fallocate_omitted": policy != "none",
                      "create_serialize_explicit_zero": policy == "default-parallel"})
        backends = []
        for index in range(4):
            backend_path = self.export / (prefix + ".%d.bin" % index)
            row = self.backend_remote("verify-pattern", backend_path, "--size", str(self.args.multi_mib * MIB),
                                      "--byte", "0xac", "--unlink", timeout=600)
            backends.append(row)
        if len(set(row["sha256"] for row in backends)) != 1:
            raise RuntimeError("multiwrite backend hashes diverged within one arm")
        trial["backend"] = backends
        trial["all_backend_content_positive"] = True
        self.output["fio_trials"].append(trial)
        self.save()

    def client_memory(self, name):
        process = self.clients[name]
        desired = ("VmSize", "VmRSS", "VmHWM", "RssAnon", "VmData")
        fields = {}
        for line in pathlib.Path("/proc/%d/status" % process.pid).read_text(encoding="ascii").splitlines():
            parts = line.split()
            if parts and parts[0].rstrip(":") in desired:
                fields[parts[0].rstrip(":") + "_kib"] = int(parts[1])
        return {"pid": process.pid, **fields}

    def random_trial(self, arm, qd, rep, measured):
        filename = "rand-%s-qd%d-r%d%s.bin" % (arm.name, qd, rep, "" if measured else "-warm")
        path = self.mount_root / arm.name / filename
        size = self.args.random_file_mib * MIB
        count = self.args.random_ios if qd == 32 else self.args.qd1_ios
        if count > size // 4096:
            raise RuntimeError("random I/O count exceeds unique block population")
        args = ["--rw=randwrite", "--bs=4k", "--size=%dm" % self.args.random_file_mib,
                "--ioengine=external:" + str(self.args.libaio_plugin), "--direct=1",
                "--iodepth=%d" % qd, "--number_ios=%d" % count,
                "--randseed=%d" % (731 + rep + (0 if qd == 32 else 100)),
                "--randrepeat=1", "--fallocate=none", "--end_fsync=0", "--fsync_on_close=0",
                "--verify=crc32c", "--do_verify=1", "--verify_fatal=1", "--verify_dump=1",
                "--unlink=0"]
        label = "fio-random-%s-qd%d-r%d%s" % (arm.name, qd, rep, "" if measured else "-warm")
        memory_before = self.client_memory(arm.name) if self.args.memory_probe else None
        trial = self.fio(label, args, [("rand", path)], "write", count * 4096, 1,
                         verify_read=True, depth=qd)
        if memory_before is not None:
            memory_after = self.client_memory(arm.name)
            trial["client_memory"] = {
                "scope": "whole client process VmRSS/VmHWM; not isolated write-buffer billing; warmups included",
                "before": memory_before, "after": memory_after,
                "after_minus_before_kib": {key: memory_after[key] - memory_before.get(key, 0)
                                            for key in memory_after if key != "pid"}}
        trial.update({"family": "random-write-4k-libaio", "arm": arm.name, "queue_depth": qd,
                      "rep": rep, "measured": measured, "expected_unique_ios": count,
                      "verification": "FIO crc32c mounted readback plus direct backend size and whole-file sha256"})
        trial["backend"] = self.backend_remote("hash-random", self.export / filename,
                                               "--size", str(size), "--writes", str(count),
                                               "--unlink", timeout=600)
        observed_unique = trial["backend"]["nonzero_blocks"]
        trial["backend"]["unique_write_count_matches_requested"] = observed_unique == count
        trial["backend"]["random_block_population"] = size // 4096
        trial["backend"]["whole_file_size_expected"] = trial["backend"]["size"] == size
        self.output["fio_trials"].append(trial)
        self.save()
        if observed_unique != count:
            raise RuntimeError("random unique-write count mismatch: %d != %d" % (observed_unique, count))
        return trial["backend"]["payload_sha256"]

    def run_random(self):
        for arm in self.arms:
            self.random_trial(arm, 32, -1, False)
        payload_comparisons = []
        for rep in range(self.args.rounds):
            hashes = set()
            order = self.arms if rep % 2 == 0 else list(reversed(self.arms))
            for arm in order:
                hashes.add(self.random_trial(arm, 32, rep, True))
            payload_comparisons.append({"rep": rep, "distinct_observational_hashes": len(hashes),
                                        "equal": len(hashes) == 1, "diagnostic_only": True})
            # QD1 is a deliberately shorter separate control, not mixed into
            # the QD32 throughput, tuning-grid, or latency samples.
            if self.args.phase not in ("randgrid", "randlow"):
                for arm in reversed(order):
                    self.random_trial(arm, 1, rep, True)
        self.output["random_crc32c_mounted_readback_verified"] = True
        self.output["random_backend_size_and_whole_hash_recorded"] = True
        self.output["random_observational_post44_payload_comparisons"] = payload_comparisons
        self.output["random_cross_arm_whole_hash_comparison"] = {
            "performed": False,
            "reason": "FIO verify headers embed wall-clock time; whole-file bytes are not expected to match across runs"}
        self.event("random_complete")

    def close_mount(self, name):
        process = self.clients.pop(name, None)
        if process is None:
            return
        mount = self.mount_root / name
        errors = []
        if os.path.ismount(mount):
            result = command(["fusermount3", "-u", str(mount)], timeout=60, check=False)
            if result.returncode != 0:
                errors.append(result.stderr.decode("ascii", "replace")[-1000:])
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self.client_logs[name].close()
        state_mount = next(row for row in self.state["mounts"] if row["name"] == name)
        state_mount["mounted"] = False
        state_mount["pid"] = None
        self.save_state()
        self.output.setdefault("mount_cleanup", {})[name] = {
            "process_returncode": process.returncode, "unmount_errors": errors,
            "mountpoint_after": os.path.ismount(mount)}

    def cleanup(self):
        errors = []
        for name in list(self.clients):
            try:
                self.close_mount(name)
            except BaseException as error:
                errors.append(repr(error))
                try:
                    command(["fusermount3", "-uz", str(self.mount_root / name)], timeout=20, check=False)
                except BaseException as second:
                    errors.append(repr(second))
        for child in mp.active_children():
            child.terminate()
            child.join(timeout=5)
        if self.server_process is not None:
            try:
                if self.server_pid is not None:
                    identity = remote_json(self.args.server_host,
                        ["python3", str(self.backend), "pid-exe", str(self.server_pid)])
                    if identity["exe"] == str(self.bin / "vbaurfs-server"):
                        ssh(self.args.server_host, ["kill -TERM %d" % self.server_pid])
                self.server_process.wait(timeout=30)
            except BaseException as error:
                errors.append(repr(error))
                self.server_process.terminate()
                try:
                    self.server_process.wait(timeout=10)
                except BaseException as second:
                    errors.append(repr(second))
            finally:
                self.state.setdefault("server", {})["running"] = False
                self.save_state()
                self.server_log.close()
        self.output["cleanup_errors"] = errors
        self.output["finished_utc"] = utc()
        self.state["status"] = "stopped"
        self.save_state()
        self.sync_server_state()
        self.save()

    def run(self):
        try:
            self.start()
            if self.args.phase == "preflight":
                self.native_fallocate(self.arms[0])
                if len(self.arms) > 1:
                    self.native_fallocate(self.arms[1])
            elif self.args.phase == "append":
                self.run_append()
            elif self.args.phase == "append-error":
                self.run_append_errors()
            elif self.args.phase == "cached-diagnose":
                self.run_cached_diagnose()
            elif self.args.phase in ("read", "read-placebo", "smallread", "smallread-placebo"):
                self.run_read()
            elif self.args.phase in ("multiwrite", "multi-placebo"):
                self.run_multiwrite()
            elif self.args.phase in ("randwrite", "rand-placebo", "randgrid", "randlow"):
                self.run_random()
            self.output["status"] = "COMPLETE"
            return 0
        except BaseException as error:
            self.output["status"] = "FAILED"
            self.output["fatal"] = repr(error)
            print("STUDY_FATAL " + repr(error), file=sys.stderr, flush=True)
            return 1
        finally:
            self.cleanup()
            self.event("study_stopped", status=self.output["status"])
            print("STUDY_%s results=%s" % (self.output["status"], self.results / "results.json"), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--server-host", default="iml39.nyp-lab.ms.com")
    parser.add_argument("--server-ip", default="10.253.3.139")
    parser.add_argument("--client-sha256", default=CLIENT_PIN)
    parser.add_argument("--baseline-client-sha256", default="")
    parser.add_argument("--server-sha256", default=SERVER_PIN)
    parser.add_argument("--sshfs", default="/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/bin/sshfs")
    parser.add_argument("--fio", default="/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/bin/fio")
    parser.add_argument("--libaio-plugin", default="/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64/fio/fio-libaio.so")
    parser.add_argument("--phase", required=True,
                        choices=("preflight", "append", "append-error", "cached-diagnose", "read", "read-placebo", "smallread", "smallread-placebo",
                                 "multiwrite", "multi-placebo", "randwrite", "rand-placebo", "randgrid", "randlow"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--metrics", action="store_true")
    parser.add_argument("--memory-probe", action="store_true",
                        help="record whole-client VmRSS/VmHWM around random trials; not a timing baseline")
    parser.add_argument("--candidate-vb-extra", action="append", default=[],
                        help="one extra primary-candidate argv token; repeat and use = for leading dashes")
    parser.add_argument("--arms", default="")
    parser.add_argument("--append-mib", type=int, default=64)
    parser.add_argument("--read-mib", type=int, default=256)
    parser.add_argument("--multi-mib", type=int, default=256)
    parser.add_argument("--random-file-mib", type=int, default=64)
    parser.add_argument("--random-ios", type=int, default=10000)
    parser.add_argument("--qd1-ios", type=int, default=1000)
    parser.add_argument("--p4-records", type=int, default=64)
    parser.add_argument("--error-records", type=int, default=96)
    parser.add_argument("--file-limit-kb", type=int, default=0)
    parser.add_argument("--fio-timeout", type=int, default=900)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.phase == "append-error" and not args.file_limit_kb:
        args.file_limit_kb = 1024
    study = Study(args)
    return study.run()


if __name__ == "__main__":
    sys.exit(main())
