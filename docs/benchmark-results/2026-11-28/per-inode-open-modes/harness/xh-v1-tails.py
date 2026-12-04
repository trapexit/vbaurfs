#!/usr/bin/env python3
"""Write-path A/B for per-inode open modes (plan 2.2 V1), run on the client
host against a running server. Records rate and tails.

usage: xh-v1.py ARMS_JSON HOST:PORT TOKEN_FILE WORKDIR ROUNDS SEQ_MIB

ARMS_JSON: [[name, client_bin, [extra args]], ...]; the first arm is the
baseline. Arm order rotates by round so every arm runs in every position.
Each (round, arm) is one fresh mount with VBAURFS_METRICS on (all arms
alike). Workloads (rate timed from first open to last close, fsync
included):
  seq-wronly   1 x SEQ_MIB, O_WRONLY|O_CREAT|O_TRUNC, 1 MiB writes
  par8-wronly  8 threads x 256 MiB, same flags
  seq-rdwr     1 x 1024 MiB, O_RDWR (control: V1 does not change it)
  create4k     2000 x (O_WRONLY|O_CREAT|O_EXCL, 4 KiB, close), then syncfs
  rewrite4k    the same 2000 files reopened O_WRONLY|O_TRUNC, 4 KiB, close
Per result: rate plus open/write p50/p95/p99/max, fsync and close
latencies (each fsync and close for streams; per-file open, write and
close for small files, syncfs once). Latencies are microseconds.
Each written file's size is checked through the mount; seq files are also
read back through a fresh open and compared at 16 sampled 1 MiB blocks;
small files are compared in full. Prints one JSON line per result and
per-mount counters."""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time

arms = json.loads(sys.argv[1])
endpoint, token, work = sys.argv[2:5]
rounds = int(sys.argv[5])
seq_mib = int(sys.argv[6])
MIB = 1 << 20
BLOCK = bytes(((i * 7) % 253) + 1 for i in range(MIB))
SMALL = bytes(((i * 13) % 251) + 1 for i in range(4096))
COUNTERS = ("client.fuse.direct_write_handles",
            "client.fuse.direct_write_per_inode",
            "client.fuse.direct_write_disabled_for_coherence",
            "client.fuse.open_mode.writer_cached",
            "client.fuse.open_mode.reader_direct",
            "client.fuse.open_mode.identity_fetched",
            "client.rpc.FGetAttr.requests",
            "client.rpc.Open.requests",
            "client.rpc.Create.requests")
libc = ctypes.CDLL("libc.so.6", use_errno=True)
ns = time.monotonic_ns


def us(value):
    return round(value / 1000.0, 1)


def summary(values):
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)

    def pct(q):
        return us(ordered[min(n - 1, int(q * n))])
    return {"n": n, "p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99),
            "max": us(ordered[-1])}


def block_for(index):
    # Distinct, deterministic 1 MiB blocks: a misplaced block cannot match.
    tag = index.to_bytes(8, "little")
    return tag + BLOCK[8:]


def write_file(path, mib, flags, errors, lat):
    try:
        t = ns()
        fd = os.open(path, flags, 0o600)
        lat["open"].append(ns() - t)
        try:
            for index in range(mib):
                view = memoryview(block_for(index))
                t = ns()
                while view:
                    view = view[os.write(fd, view):]
                lat["write"].append(ns() - t)
            t = ns()
            os.fsync(fd)
            lat["fsync"].append(ns() - t)
        finally:
            t = ns()
            os.close(fd)
            lat["close"].append(ns() - t)
    except BaseException as error:
        errors.append(error)


def check_seq(path, mib):
    if os.stat(path).st_size != mib * MIB:
        raise SystemExit("short file %s" % path)
    fd = os.open(path, os.O_RDONLY)
    try:
        for k in range(16):
            index = (k * 7919) % mib
            got = os.pread(fd, MIB, index * MIB)
            if got != block_for(index):
                raise SystemExit("content mismatch %s block %d" % (path, index))
    finally:
        os.close(fd)


def streams(mnt, name, threads, mib, flags, check):
    paths = [os.path.join(mnt, "%s-%d" % (name, i)) for i in range(threads)]
    errors = []
    lats = [{"open": [], "write": [], "fsync": [], "close": []} for _ in paths]
    workers = [threading.Thread(target=write_file, args=(p, mib, flags, errors, l))
               for p, l in zip(paths, lats)]
    start = ns()
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    elapsed = (ns() - start) / 1e9
    if errors:
        raise SystemExit("write errors: %r" % errors)
    for p in paths:
        if check:
            check_seq(p, mib)
        elif os.stat(p).st_size != mib * MIB:
            raise SystemExit("short file " + p)
        os.unlink(p)
    merged = {key: [v for l in lats for v in l[key]] for key in lats[0]}
    return threads * mib / elapsed, "MiB/s", merged


def syncfs(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if libc.syncfs(fd) != 0:
            raise OSError(ctypes.get_errno(), "syncfs")
    finally:
        os.close(fd)


def small(mnt, count, flags):
    directory = os.path.join(mnt, "small")
    os.makedirs(directory, exist_ok=True)
    lat = {"open": [], "write": [], "close": [], "syncfs": []}
    start = ns()
    for i in range(count):
        t = ns()
        fd = os.open(os.path.join(directory, "f%05d" % i), flags, 0o600)
        lat["open"].append(ns() - t)
        try:
            t = ns()
            if os.write(fd, SMALL) != len(SMALL):
                raise SystemExit("short small write")
            lat["write"].append(ns() - t)
        finally:
            t = ns()
            os.close(fd)
            lat["close"].append(ns() - t)
    t = ns()
    syncfs(directory)
    lat["syncfs"].append(ns() - t)
    elapsed = (ns() - start) / 1e9
    return count / elapsed, "files/s", lat


def finish_small(mnt, count):
    directory = os.path.join(mnt, "small")
    for i in range(count):
        path = os.path.join(directory, "f%05d" % i)
        with open(path, "rb") as stream:
            if stream.read() != SMALL:
                raise SystemExit("small file mismatch " + path)
        os.unlink(path)
    os.rmdir(directory)


def counters(path):
    out = {}
    if not os.path.exists(path):
        return out
    for line in open(path):
        parts = line.rstrip("\n").split(",")
        if len(parts) > 3 and parts[0] == "counter" and parts[1] in COUNTERS:
            out[parts[1]] = int(parts[3])
    return out


WRONLY = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
for rnd in range(rounds):
    shift = rnd % len(arms)
    order = arms[shift:] + arms[:shift]
    for position, (name, client, extra) in enumerate(order):
        mnt = os.path.join(work, "mnt-%d-%s" % (rnd, name))
        metrics = os.path.join(work, "metrics-%d-%s.csv" % (rnd, name))
        os.mkdir(mnt)
        e = dict(env, VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=metrics)
        log = open(os.path.join(work, "client-%d-%s.log" % (rnd, name)), "w")
        proc = subprocess.Popen([client, "--server", endpoint, "--mount", mnt,
                                 "--auth-token-file", token, "--foreground"]
                                + extra, stdout=log, stderr=subprocess.STDOUT,
                                env=e, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while not os.path.ismount(mnt):
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise SystemExit("mount failed for %s" % name)
                time.sleep(0.05)
            results = [
                ("seq-wronly",) + streams(mnt, "seq", 1, seq_mib, WRONLY, True),
                ("par8-wronly",) + streams(mnt, "par", 8, 256, WRONLY, False),
                ("seq-rdwr",) + streams(mnt, "rdwr", 1, 1024,
                                        os.O_RDWR | os.O_CREAT | os.O_TRUNC, True),
                ("create4k",) + small(mnt, 2000, os.O_WRONLY | os.O_CREAT | os.O_EXCL),
                ("rewrite4k",) + small(mnt, 2000, os.O_WRONLY | os.O_TRUNC),
            ]
            finish_small(mnt, 2000)
            for workload, rate, unit, lat in results:
                print(json.dumps({"round": rnd, "arm": name, "workload": workload,
                                  "rate": round(rate, 3), "unit": unit,
                                  "position": position,
                                  "latency_us": {k: summary(v) for k, v in lat.items()}}),
                      flush=True)
        finally:
            # A just-closed mount can be briefly busy (release draining,
            # another process statting it); retry the unmount, bounded.
            for attempt in range(40):
                done = subprocess.run(["fusermount3", "-u", mnt], check=False,
                                      stderr=subprocess.DEVNULL).returncode == 0
                if done or not os.path.ismount(mnt):
                    break
                time.sleep(0.25)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log.close()
            if os.path.ismount(mnt):
                raise SystemExit("unmount failed for %s" % mnt)
            os.rmdir(mnt)
        print(json.dumps({"round": rnd, "arm": name, "counters": counters(metrics)}),
              flush=True)
