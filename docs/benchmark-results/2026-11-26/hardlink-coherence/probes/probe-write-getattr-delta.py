#!/usr/bin/env python3
"""Per-write getattr attribution for a hardlinked O_APPEND writer.

Same setup for plain and linked files, then N appends with nothing else
touching the mount. The client is stopped by SIGTERM-free unmount and its
metrics file holds one final snapshot; a second identical run with N=0
gives the setup-only baseline, so (N-run - 0-run) is the write-path cost."""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, out = sys.argv[2], sys.argv[3], sys.argv[4]
WRITES = 50
base_env = af.clean_child_env


def counts(path):
    result = {}
    for line in open(path):
        parts = line.strip().split(",")
        if len(parts) >= 3 and parts[0] in ("summary", "counter") and parts[1] in (
                "client.fuse.getattr.latency_ns",
                "client.fuse.getxattr.latency_ns",
                "client.xattr.restricted_local",
                "client.fuse.write.latency_ns"):
            result[parts[1]] = int(parts[2] if parts[0] == "summary" else parts[3])
    return result


def run(kind, writes, tag):
    metrics = os.path.join(out, "%s-%s.csv" % (tag, kind))

    def env():
        e = base_env()
        e["VBAURFS_METRICS"] = "1"
        e["VBAURFS_METRICS_FILE"] = metrics
        return e

    af.clean_child_env = env
    fixture = af.Fixture("wg-%s" % tag, server_bin, client_bin,
                         client_args=["--attr-timeout", "30",
                                      "--eof-trust-timeout", "30"])
    try:
        fixture.start_server()
        fixture.start_clients()
        d1 = os.path.join(fixture.mnt, "d1")
        d2 = os.path.join(fixture.mnt, "d2")
        os.mkdir(d1)
        os.mkdir(d2)
        base = af.nonzero_pattern(8192, 131)
        # Identical namespace work for both kinds: two names in two dirs.
        if kind == "linked":
            path, _ = af.make_linked_pair(d1, d2, "f", base)
        else:
            path = os.path.join(d1, "f")
            af.create_file(path, base)
            af.create_file(os.path.join(d2, "f"), base)
            os.lstat(path)
            os.lstat(os.path.join(d2, "f"))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            for index in range(writes):
                af.write_full(fd, af.append_record(index, 4096))
        finally:
            os.close(fd)
    finally:
        fixture.close()
        fixture.remove_root()
        af.clean_child_env = base_env
    return counts(metrics)


for kind in ("plain", "linked"):
    zero = run(kind, 0, "w0")
    many = run(kind, WRITES, "w%d" % WRITES)
    delta = {k: many.get(k, 0) - zero.get(k, 0) for k in sorted(set(zero) | set(many))}
    print("%s: per-%d-writes delta %s" % (kind, WRITES, delta), flush=True)
