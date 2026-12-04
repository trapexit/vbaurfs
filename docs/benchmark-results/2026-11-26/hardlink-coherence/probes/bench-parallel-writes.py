#!/usr/bin/env python3
"""Interleaved A/B of default write-only data paths on this kernel.

Arms (same client binary):
  coherent : default; on a pre-6.6 kernel write-only handles use the page
             cache because readable handles do (no mixed modes)
  direct   : explicit --direct-read, which keeps FOPEN_DIRECT_IO write-only
             handles (the pre-change data path; mmap ENODEV on old kernels)
Workloads, each timed from first open to last close including fsync:
  par8     : 8 threads x 32 MiB, 1 MiB writes, separate files
  seq      : 1 thread x 1 GiB, 1 MiB writes
Prints one line per (round, arm, workload) and the effective mode counters.
"""
import os
import sys
import threading
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin = sys.argv[2], sys.argv[3]
rounds = int(sys.argv[4])
metrics_dir = sys.argv[5]
MIB = 1 << 20
ARMS = [("coherent", []), ("direct", ["--direct-read"])]
BLOCK = af.nonzero_pattern(MIB, 5)


def write_file(path, mib, errors):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            for _ in range(mib):
                af.write_full(fd, BLOCK)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException as error:  # reported after join
        errors.append(error)


def run(mnt, name, threads, mib):
    paths = [os.path.join(mnt, "%s-%d" % (name, i)) for i in range(threads)]
    errors = []
    workers = [threading.Thread(target=write_file, args=(p, mib, errors))
               for p in paths]
    start = time.monotonic()
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    elapsed = time.monotonic() - start
    if errors:
        raise SystemExit("write errors: %r" % errors)
    for path in paths:
        if os.stat(path).st_size != mib * MIB:
            raise SystemExit("short file %s" % path)
        os.unlink(path)
    return threads * mib / elapsed


base_env = af.clean_child_env
for rnd in range(rounds):
    for arm, args in (ARMS if rnd % 2 == 0 else list(reversed(ARMS))):
        metrics = os.path.join(metrics_dir, "r%d-%s.csv" % (rnd, arm))

        def env(_m=metrics):
            e = base_env()
            e["VBAURFS_METRICS"] = "1"
            e["VBAURFS_METRICS_FILE"] = _m
            return e

        af.clean_child_env = env
        fixture = af.Fixture("pw-%s" % arm, server_bin, client_bin,
                             client_args=args)
        try:
            fixture.start_server()
            fixture.start_clients()
            for name, threads, mib in (("par8", 8, 32), ("seq", 1, 1024)):
                rate = run(fixture.mnt, name, threads, mib)
                print("round=%d arm=%s workload=%s MiBps=%.1f"
                      % (rnd, arm, name, rate), flush=True)
        finally:
            fixture.close()
            fixture.remove_root()
            af.clean_child_env = base_env
        modes = {}
        for line in open(metrics):
            parts = line.split(",")
            if len(parts) > 3 and parts[0] == "counter" and parts[1] in (
                    "client.fuse.direct_write_handles",
                    "client.fuse.direct_write_disabled_for_coherence",
                    "client.fuse.direct_io_disabled_for_mmap"):
                modes[parts[1].split(".")[-1]] = parts[3]
        print("round=%d arm=%s counters=%s" % (rnd, arm, modes), flush=True)
