#!/usr/bin/env python3
"""Specialized interleaved O_APPEND timing study using the parity harness."""
import argparse
import collections
import hashlib
import json
import os
import pathlib
import sys

import backend as bh
import append_backend as fast_backend
import parity_driver as base

MIB = 1024 * 1024
RECORD = 16 * 1024
SSHFS_PIN = "bd0cfdca025f0fc85d39272a05fb0ba709ba1b91b001d7d7428ddbe3d38ebea8"
FIO_PIN = "534a63f5b4a33ab58b55867b4f451d5c7cd1d894bec53037fc47d1705182029b"
PLUGIN_PIN = "507cc15ca2f11ed2459b6929fc2e823fbdabf431335a343898551e3fb7d73c09"
DEFAULT_SSHFS = "/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/bin/sshfs"
DEFAULT_FIO = "/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/bin/fio"
DEFAULT_PLUGIN = "/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64/fio/fio-libaio.so"


def option_keys(tokens):
    result = set()
    for token in tokens:
        if token.startswith("--"):
            result.add(token[2:].split("=", 1)[0])
    return result


def read_config(path):
    result = {}
    for line in path.read_text(encoding="ascii").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


class AppendStudy(base.Study):
    def __init__(self, args):
        super().__init__(args)
        self.backend = self.bin / "append_backend.py"

    def start(self):
        super().start()
        client_validation = fast_backend.validate_generator()
        server_validation = self.backend_remote("validate-generator", self.export, timeout=120)
        self.output["append_generator_validation"] = {
            "client": client_validation, "server": server_validation,
            "pinned_backend_preserved": "backend.py remains byte-pinned; append_backend.py imports it without editing",
        }
        self.event("append_generator_validated", records_per_host=client_validation["records_compared"])

    def choose_arms(self):
        if not self.args.candidate_vb_extra:
            raise RuntimeError("candidate buffered mode requires explicit option tokens")
        self.arms = [
            base.Arm("v16-strict", "vb", vb_binary="vbaurfs-client-baseline"),
            base.Arm("candidate-off", "vb", vb_extra=list(self.args.candidate_off_extra)),
            base.Arm("candidate-buffered", "vb", vb_extra=list(self.args.candidate_vb_extra)),
            base.Arm("ssh-cached", "ssh"),
            base.Arm("ssh-strict", "ssh", ssh_options=["sshfs_sync", "direct_io"]),
        ]
        if self.args.mode == "close-only":
            self.arms = [arm for arm in self.arms
                         if arm.name in ("candidate-off", "candidate-buffered", "ssh-cached")]
        self.output["arms"] = [
            {"name": arm.name, "family": arm.family, "vb_extra": arm.vb_extra,
             "ssh_options": arm.ssh_options, "vb_binary": arm.vb_binary}
            for arm in self.arms
        ]
        self.output["binary_roles"] = {
            "client": "new candidate used by candidate-off and candidate-buffered",
            "baseline_client": "frozen protocol-v16 client used by v16-strict",
            "server": "frozen protocol-v16 server shared by all vbaurfs arms",
            "sshfs": "SSHFS 3.7.7 used by both SSHFS arms",
        }
        self.output["write_return_contracts"] = {
            "v16-strict": "direct-write O_APPEND: write returns after remote acknowledgement",
            "candidate-off": "candidate with opt-in buffered append disabled: strict remote acknowledgement",
            "candidate-buffered": "opt-in buffered append: local acceptance until ordered bounded-queue backpressure; fsync and close drain and return delayed errors",
            "ssh-cached": "default cached SSHFS: write may return at client cache acceptance; final fsync and close are completion boundaries",
            "ssh-strict": "sshfs_sync,direct_io: synchronous SSHFS acknowledgement control",
        }
        self.output["contract_scope"] = (
            "Measured ordinary O_WRONLY|O_CREAT|O_EXCL|O_APPEND streams only. "
            "No durability claim is made before the stated completion boundary; "
            "O_SYNC and O_DSYNC behavior is outside this timing study."
        )

    def mount_all(self):
        for arm in self.arms:
            self.mount_one(arm)
        off = read_config(self.results / "candidate-off-config.ini")
        buffered = read_config(self.results / "candidate-buffered-config.ini")
        ignored = {"mount"}
        differences = {key: {"off": off.get(key), "buffered": buffered.get(key)}
                       for key in sorted(set(off) | set(buffered))
                       if key not in ignored and off.get(key) != buffered.get(key)}
        expected = option_keys(self.args.candidate_vb_extra) | option_keys(
            self.args.candidate_off_extra)
        if set(differences) != expected or not expected:
            raise RuntimeError("candidate option engagement mismatch: differences=%r expected=%r" %
                               (sorted(differences), sorted(expected)))
        self.output["candidate_option_engagement"] = {
            "ok": True, "differences": differences,
            "expected_option_keys": sorted(expected),
            "method": "compared effective --dump-config for two mounts of the same candidate executable",
        }
        self.event("candidate_options_engaged", keys=sorted(expected))

    def append_payload(self, size_mib):
        count = size_mib * MIB // RECORD
        data = b"".join(bh.make_p4_record(0, sequence, count, RECORD)
                        for sequence in range(count))
        if len(data) != size_mib * MIB:
            raise RuntimeError("payload generator size mismatch")
        return data

    def append_trial(self, arm, rep, measured, data, digest, size_mib, mode, position):
        count = len(data) // RECORD
        filename = "append-%s-%s-%dmib-r%d-%s.bin" % (
            arm.name, mode, size_mib, rep, "measured" if measured else "warm")
        path = self.mount_root / arm.name / filename
        backend_path = self.export / filename
        view = memoryview(data)
        latencies = []
        errors = []
        fd = None
        open_start = base.ns()
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
            fd = os.open(path, flags, 0o600)
        except BaseException as error:
            errors.append({"stage": "open", "error": repr(error)})
        data_start = base.ns()
        data_end = data_start
        fsync_start = data_start
        fsync_end = data_start
        close_start = data_start
        close_end = data_start
        if fd is not None:
            try:
                for index in range(count):
                    start = base.ns()
                    try:
                        wrote = os.write(fd, view[index * RECORD:(index + 1) * RECORD])
                        end = base.ns()
                        latencies.append(end - start)
                        if wrote != RECORD:
                            raise RuntimeError("short append: %d of %d" % (wrote, RECORD))
                    except BaseException as error:
                        errors.append({"stage": "write", "record": index, "error": repr(error)})
                        break
            finally:
                data_end = base.ns()
            if mode == "fsync-close":
                fsync_start = base.ns()
                try:
                    os.fsync(fd)
                except BaseException as error:
                    errors.append({"stage": "fsync", "error": repr(error)})
                fsync_end = base.ns()
            else:
                fsync_start = fsync_end = data_end
            close_start = base.ns()
            try:
                os.close(fd)
                fd = None
            except BaseException as error:
                errors.append({"stage": "close", "error": repr(error)})
            close_end = base.ns()
        client_size = None
        try:
            client_size = os.stat(path).st_size
        except BaseException as error:
            errors.append({"stage": "client-stat", "error": repr(error)})
        verification = None
        verification_error = None
        try:
            verification = self.backend_remote(
                "verify-p4", backend_path, "--writers", "1", "--count", str(count),
                "--record-size", str(RECORD), timeout=300)
        except BaseException as error:
            verification_error = repr(error)
        backend_ok = bool(verification and verification.get("ok") and
                          verification.get("sha256") == digest and
                          verification.get("per_writer_order_ok") and
                          verification.get("size") == len(data))
        cleanup_receipt = None
        if backend_ok:
            cleanup_receipt = self.backend_remote("stat", backend_path, "--unlink")
        syscall_stats = base.time_stats(latencies)
        valid = not errors and backend_ok and client_size == len(data)
        trial = {
            "workload": "append-16k", "arm": arm.name, "rep": rep,
            "measured": measured, "size_mib": size_mib, "mode": mode,
            "order_position": position, "bytes": len(data), "records": count,
            "record_sha256_and_order_scope": (
                "server-side independent VBP4TAG1 regeneration of every record at every position; "
                "monotonic sequence, per-record CRC and whole-file SHA-256"),
            "expected_sha256": digest,
            "open_ns": data_start - open_start,
            "write_ns": data_end - data_start,
            "fsync_ns": (fsync_end - fsync_start) if mode == "fsync-close" else None,
            "close_ns": close_end - close_start,
            "write_fsync_close_ns": close_end - data_start,
            "open_to_close_ns": close_end - open_start,
            "data_mib_per_s": (len(data) * 1e9 / ((data_end - data_start) * MIB)
                               if data_end > data_start else None),
            "write_fsync_close_mib_per_s": (len(data) * 1e9 / ((close_end - data_start) * MIB)
                                            if close_end > data_start else None),
            "open_to_close_mib_per_s": (len(data) * 1e9 / ((close_end - open_start) * MIB)
                                        if close_end > open_start else None),
            "client_size_after_close": client_size,
            "latency": syscall_stats,
            "latency_scope": "direct application os.write(16 KiB) syscall timing; no stdio buffering",
            "application_errors": errors,
            "backend_verification": verification,
            "backend_verification_error": verification_error,
            "backend_cleanup": cleanup_receipt,
            "backend_ok": backend_ok,
            "backend_ok_immediately_after_close": backend_ok,
            "integrity_ok": valid,
            "label": filename[:-4],
        }
        latency_dir = self.results / "latencies"
        latency_dir.mkdir(exist_ok=True)
        latency_name = filename[:-4] + ".json"
        latency_document = {
            "arm": arm.name, "rep": rep, "measured": measured, "size_mib": size_mib,
            "mode": mode, "record_bytes": RECORD, "write_latencies_ns": latencies,
            "count": len(latencies), "summary": syscall_stats,
        }
        (latency_dir / latency_name).write_text(
            json.dumps(latency_document, sort_keys=True) + "\n", encoding="ascii")
        trial["latency_artifact"] = "latencies/" + latency_name
        self.output["append_trials"].append(trial)
        self.save()
        if measured and not valid:
            raise RuntimeError("integrity failure in measured trial %s" % filename)
        if not measured and not valid:
            raise RuntimeError("integrity failure in warmup trial %s" % filename)
        self.event("append_trial", arm=arm.name, rep=rep, size_mib=size_mib,
                   mode=mode, measured=measured, order_position=position,
                   integrity_ok=valid)

    def run_append(self):
        sizes = [int(value) for value in self.args.append_mibs.split(",")]
        if not sizes or any(value not in (64, 128) for value in sizes):
            raise RuntimeError("--append-mibs must be a comma-separated subset of 64,128")
        if self.args.rounds < 5:
            raise RuntimeError("at least five measured interleaved rounds are required")
        payloads = {size: self.append_payload(size) for size in sizes}
        digests = {size: hashlib.sha256(payloads[size]).hexdigest() for size in sizes}
        self.output["append_workload"] = {
            "record_bytes": RECORD, "size_mibs": sizes,
            "flags": "O_WRONLY|O_CREAT|O_EXCL|O_APPEND",
            "mode": self.args.mode, "rounds": self.args.rounds,
            "fresh_file_per_trial": True,
            "verification": "server verifies full SHA-256, every tagged record, exact monotonic order and size immediately after close",
            "invalid_output_policy": "measured timing is rejected and the study aborts on any application or integrity error",
            "ordering": "all arms adjacent and interleaved; arm and size order reverse on odd rounds",
            "generator": "VBP4TAG1 writer=0 sequence=0..N-1 with sequence-varying payload and per-record CRC32",
        }
        position = 0
        for arm in self.arms:
            self.append_trial(arm, -1, False, payloads[sizes[0]], digests[sizes[0]],
                              sizes[0], self.args.mode, position)
            position += 1
        for rep in range(self.args.rounds):
            size_order = sizes if rep % 2 == 0 else list(reversed(sizes))
            arm_order = self.arms if rep % 2 == 0 else list(reversed(self.arms))
            for size in size_order:
                for arm in arm_order:
                    self.append_trial(arm, rep, True, payloads[size], digests[size],
                                      size, self.args.mode, position)
                    position += 1
        self.output["payload_sha256_by_size"] = digests
        self.event("append_complete", measured_trials=sum(
            row["measured"] for row in self.output["append_trials"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--server-host", default="iml39.nyp-lab.ms.com")
    parser.add_argument("--server-ip", default="10.253.3.139")
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--baseline-client-sha256", required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--sshfs", default=DEFAULT_SSHFS)
    parser.add_argument("--fio", default=DEFAULT_FIO)
    parser.add_argument("--libaio-plugin", default=DEFAULT_PLUGIN)
    parser.add_argument("--phase", default="append", choices=("append",))
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--append-mibs", default="64,128")
    parser.add_argument("--candidate-vb-extra", action="append", default=[])
    parser.add_argument("--candidate-off-extra", action="append", default=[])
    parser.add_argument("--mode", choices=("fsync-close", "close-only"), default="fsync-close")
    parser.add_argument("--metrics", action="store_false", default=False,
                        help="retained for base harness compatibility; metrics are always disabled")
    parser.add_argument("--memory-probe", action="store_false", default=False)
    parser.add_argument("--arms", default="")
    parser.add_argument("--append-mib", type=int, default=64)
    parser.add_argument("--read-mib", type=int, default=0)
    parser.add_argument("--multi-mib", type=int, default=0)
    parser.add_argument("--random-file-mib", type=int, default=0)
    parser.add_argument("--random-ios", type=int, default=0)
    parser.add_argument("--qd1-ios", type=int, default=0)
    parser.add_argument("--p4-records", type=int, default=0)
    parser.add_argument("--error-records", type=int, default=0)
    parser.add_argument("--file-limit-kb", type=int, default=0)
    parser.add_argument("--fio-timeout", type=int, default=0)
    args = parser.parse_args()
    if args.metrics or args.memory_probe:
        parser.error("metrics and memory probes are not permitted in this uninstrumented timing study")
    study = AppendStudy(args)
    return study.run()


if __name__ == "__main__":
    sys.exit(main())
