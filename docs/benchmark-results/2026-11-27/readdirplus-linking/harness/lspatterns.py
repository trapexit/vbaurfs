#!/usr/bin/env python3
"""Listing-pattern cost on a fresh loopback mount per pattern.
Patterns over one directory of N 16-byte files:
  interleaved  scandir, lstat each entry as it arrives (GNU ls -l, rsync)
  readall      read every name first, then lstat each (fts/du on big dirs)
  names        name-only listing (ls, os.listdir)
  names2       name-only listing twice (second served by readdir cache?)
Prints wall ms and client RPC counts per pattern.
argv: tools_dir server client nfiles"""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, nfiles = sys.argv[2], sys.argv[3], int(sys.argv[4])


def run(pattern):
    metrics = os.path.join(os.environ["TMPDIR"], "lspat-%d-%s.csv" % (os.getpid(), pattern))
    fx = af.Fixture("lspat", server_bin, client_bin)
    try:
        fx.start_server()
        d = os.path.join(fx.export, "d")
        os.mkdir(d)
        for i in range(nfiles):
            with open(os.path.join(d, "f%06d" % i), "wb") as f:
                f.write(b"x" * 16)
        base = af.clean_child_env

        def env():
            child = base()
            child["VBAURFS_METRICS"] = "1"
            child["VBAURFS_METRICS_FILE"] = metrics
            return child
        af.clean_child_env = env
        fx.start_clients()
        af.clean_child_env = base
        sub = os.path.join(fx.mnt, "d")
        t0 = time.monotonic()
        if pattern == "interleaved":
            with os.scandir(sub) as it:
                for e in it:
                    os.lstat(e.path)
        elif pattern == "readall":
            names = os.listdir(sub)
            for n in names:
                os.lstat(os.path.join(sub, n))
        elif pattern == "names":
            assert len(os.listdir(sub)) == nfiles
        elif pattern == "names2":
            assert len(os.listdir(sub)) == nfiles
            t0 = time.monotonic()
            assert len(os.listdir(sub)) == nfiles
        wall = (time.monotonic() - t0) * 1e3
    finally:
        fx.close()
        fx.remove_root()
    rows = {}
    for line in open(metrics):
        p = line.strip().split(",")
        if len(p) >= 4 and p[1].startswith("client.rpc.") and p[1].endswith(".requests"):
            rows[p[1][11:-9]] = int(p[3])
    os.unlink(metrics)
    print("%-12s %8.1f ms  %s" % (pattern, wall,
                                  " ".join("%s=%d" % kv for kv in sorted(rows.items())
                                           if kv[0] not in ("Hello",))))


for pattern in ("interleaved", "readall", "names", "names2"):
    run(pattern)
