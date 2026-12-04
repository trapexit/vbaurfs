#!/usr/bin/env python3
"""Interleaved loopback A/B: write-only opens direct (default) vs page-cache
write-through (--no-direct-write --no-kernel-writeback-cache). Prints MiB/s
per (arm, workload, round) including fsync+close."""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin = sys.argv[2], sys.argv[3]
rounds = int(sys.argv[4]) if len(sys.argv) > 4 else 3
ARMS = [("direct", []),
        ("cached", ["--no-direct-write", "--no-kernel-writeback-cache"])]
WORKLOADS = [("seq-1MiB", 1 << 20, 1024), ("small-4KiB", 4096, 32768),
             ("append-4KiB", 4096, 32768)]


def run(mnt, name, block, count):
    path = os.path.join(mnt, name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if name.startswith("append"):
        flags |= os.O_APPEND
    payload = af.nonzero_pattern(block, 7)
    start = time.monotonic()
    fd = os.open(path, flags, 0o600)
    try:
        for _ in range(count):
            af.write_full(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    elapsed = time.monotonic() - start
    os.unlink(path)
    return (block * count) / elapsed / (1 << 20)


for rnd in range(rounds):
    for arm, args in (ARMS if rnd % 2 == 0 else list(reversed(ARMS))):
        fixture = af.Fixture("wbench-%s" % arm, server_bin, client_bin,
                             client_args=args)
        try:
            fixture.start_server()
            fixture.start_clients()
            for name, block, count in WORKLOADS:
                rate = run(fixture.mnt, name, block, count)
                print("round=%d arm=%s workload=%s MiBps=%.1f"
                      % (rnd, arm, name, rate), flush=True)
        finally:
            fixture.close()
            fixture.remove_root()
