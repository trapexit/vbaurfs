#!/usr/bin/env python3
"""Cross-host write-only A/B, run on the client host against a running server.

usage: xh-writes.py CLIENT_BIN HOST:PORT TOKEN_FILE WORKDIR ROUNDS
Arms (same client binary): coherent (default) and direct (--direct-read keeps
FOPEN_DIRECT_IO write-only handles). Workloads time first open to last close
including fsync: par8 = 8 threads x 256 MiB files, seq = 1 thread x 4 GiB,
1 MiB writes. Arm order alternates by round. Prints one line per result plus
the client's data-path counters per mount."""
import os
import subprocess
import sys
import threading
import time

client, endpoint, token, work, rounds = sys.argv[1:6]
rounds = int(rounds)
MIB = 1 << 20
BLOCK = bytes(((i * 7) % 253) + 1 for i in range(MIB))
ARMS = [("coherent", []), ("direct", ["--direct-read"])]
WORKLOADS = [("par8", 8, 256), ("seq", 1, 4096)]


def write_file(path, mib, errors):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            for _ in range(mib):
                view = memoryview(BLOCK)
                while view:
                    view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException as error:
        errors.append(error)


def run(mnt, name, threads, mib):
    paths = [os.path.join(mnt, "%s-%d" % (name, i)) for i in range(threads)]
    errors = []
    workers = [threading.Thread(target=write_file, args=(p, mib, errors))
               for p in paths]
    start = time.monotonic()
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    elapsed = time.monotonic() - start
    if errors:
        raise SystemExit("write errors: %r" % errors)
    for p in paths:
        if os.stat(p).st_size != mib * MIB:
            raise SystemExit("short file " + p)
        os.unlink(p)
    return threads * mib / elapsed


def counters(path):
    out = {}
    for line in open(path):
        parts = line.split(",")
        if len(parts) > 3 and parts[0] == "counter" and parts[1] in (
                "client.fuse.direct_write_handles",
                "client.fuse.direct_write_disabled_for_coherence",
                "client.fuse.direct_io_disabled_for_mmap"):
            out[parts[1].rsplit(".", 1)[1]] = parts[3]
    return out


env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
for rnd in range(rounds):
    for arm, extra in (ARMS if rnd % 2 == 0 else list(reversed(ARMS))):
        mnt = os.path.join(work, "mnt-%d-%s" % (rnd, arm))
        metrics = os.path.join(work, "metrics-%d-%s.csv" % (rnd, arm))
        os.mkdir(mnt)
        e = dict(env, VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=metrics)
        log = open(os.path.join(work, "client-%d-%s.log" % (rnd, arm)), "w")
        proc = subprocess.Popen([client, "--server", endpoint, "--mount", mnt,
                                 "--auth-token-file", token, "--foreground"]
                                + extra, stdout=log, stderr=subprocess.STDOUT,
                                env=e, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while not os.path.ismount(mnt):
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise SystemExit("mount failed for %s" % arm)
                time.sleep(0.05)
            for name, threads, mib in WORKLOADS:
                rate = run(mnt, name, threads, mib)
                print("round=%d arm=%s workload=%s MiBps=%.1f"
                      % (rnd, arm, name, rate), flush=True)
        finally:
            subprocess.run(["fusermount3", "-u", mnt], check=False)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log.close()
            os.rmdir(mnt)
        print("round=%d arm=%s counters=%s" % (rnd, arm, counters(metrics)),
              flush=True)
