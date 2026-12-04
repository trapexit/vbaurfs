#!/usr/bin/env python3
"""Paired loopback A/B: READDIRPLUS delivery linking on vs off.

The two clients differ only in the delivery-time link decision
(`link_readdirplus_window(..., link_)`): "off" passes false, which sends
every record with nodeid 0 as before the change. One fresh mount per trial
over one 2000-file directory of 16-byte files. Patterns:
  interleaved  scandir, lstat each entry as it arrives (ls -l, rsync)
  readall      read every name, then lstat each (sorted output, fts)
Each round runs every (arm, pattern) once; arm order alternates by round.
Round 0 is warmup. One JSON line per trial on stdout: wall ms of the
listing+stat pass and the client RPC counts from its metrics dump.
argv: tools_dir server on_client off_client rounds"""
import json
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, on_client, off_client, rounds = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
NFILES = 2000


def trial(arm, client_bin, pattern, rnd):
    metrics = os.path.join(os.environ["TMPDIR"], "rdp-ab-%d.csv" % os.getpid())
    if os.path.exists(metrics):
        os.unlink(metrics)
    fx = af.Fixture("rdpab", server_bin, client_bin)
    try:
        fx.start_server()
        d = os.path.join(fx.export, "d")
        os.mkdir(d)
        for i in range(NFILES):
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
        count = 0
        if pattern == "interleaved":
            with os.scandir(sub) as it:
                for e in it:
                    if os.lstat(e.path).st_size != 16:
                        raise RuntimeError("bad size %s" % e.name)
                    count += 1
        else:
            for name in os.listdir(sub):
                if os.lstat(os.path.join(sub, name)).st_size != 16:
                    raise RuntimeError("bad size %s" % name)
                count += 1
        wall_ms = (time.monotonic() - t0) * 1e3
        if count != NFILES:
            raise RuntimeError("listed %d" % count)
    finally:
        fx.close()
        fx.remove_root()
    rpcs = {}
    for line in open(metrics):
        p = line.strip().split(",")
        if len(p) == 6 and p[0] == "counter" and p[1].startswith("client.rpc.") \
                and p[1].endswith(".requests"):
            rpcs[p[1][len("client.rpc."):-len(".requests")]] = int(p[3])
    os.unlink(metrics)
    return {"round": rnd, "arm": arm, "pattern": pattern, "entries": count,
            "wall_ms": round(wall_ms, 3), "rpcs": rpcs}


arms = [("on", on_client), ("off", off_client)]
for rnd in range(rounds + 1):
    order = arms if rnd % 2 == 0 else list(reversed(arms))
    for pattern in ("interleaved", "readall"):
        for arm, client in order:
            print(json.dumps(trial(arm, client, pattern, rnd), sort_keys=True), flush=True)
