#!/usr/bin/env python3
"""ls -l probe on a fresh loopback mount: scandir + lstat over N files.
Prints wall time and the client RPC counts from the metrics dump, so the
per-entry LOOKUP (GetAttr) cost of READDIRPLUS delivery is visible.
argv: tools_dir server client nfiles [extra client args...]"""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, nfiles = sys.argv[2], sys.argv[3], int(sys.argv[4])
extra = sys.argv[5:]
metrics = os.path.join(os.environ["TMPDIR"], "lsprobe-%d.csv" % os.getpid())
fx = af.Fixture("lsprobe", server_bin, client_bin, client_args=extra)
try:
    fx.start_server()
    base_env = af.clean_child_env

    def client_env():
        child = base_env()
        child["VBAURFS_METRICS"] = "1"
        child["VBAURFS_METRICS_FILE"] = metrics
        return child
    d = os.path.join(fx.export, "d")
    os.mkdir(d)
    for i in range(nfiles):
        with open(os.path.join(d, "f%05d" % i), "wb") as f:
            f.write(b"x" * 16)
    af.clean_child_env = client_env
    fx.start_clients()
    af.clean_child_env = base_env
    sub = os.path.join(fx.mnt, "d")
    t0 = time.monotonic()
    n = 0
    with os.scandir(sub) as it:
        for e in it:
            st = os.lstat(e.path)
            if st.st_size != 16:
                raise SystemExit("bad size for %s: %d" % (e.name, st.st_size))
            n += 1
    t1 = time.monotonic()
    # second pass: entries are now cached by the kernel
    with os.scandir(sub) as it:
        for e in it:
            os.lstat(e.path)
    t2 = time.monotonic()
    print("entries=%d first=%.1fms second=%.1fms" % (n, (t1 - t0) * 1e3, (t2 - t1) * 1e3))
finally:
    fx.close()
    fx.remove_root()
rows = {}
for line in open(metrics):
    p = line.strip().split(",")
    if len(p) >= 4 and p[1].startswith("client.rpc.") and p[1].endswith(".requests"):
        rows[p[1][11:-9]] = int(p[3])
print("rpcs:", " ".join("%s=%d" % kv for kv in sorted(rows.items())))
os.unlink(metrics)
