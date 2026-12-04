#!/usr/bin/env python3
"""Cold-mount `ls -l` cost and correctness: N files created on the backend,
fresh mount, then one pass of scandir + lstat per entry, then open+read of
every entry. Reports wall time per pass, client getattr callbacks (each a
LOOKUP or GETATTR reaching the daemon), and any errors."""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label, metrics = sys.argv[2:6]
count = int(sys.argv[6])
base_env = af.clean_child_env


def env():
    e = base_env()
    e["VBAURFS_METRICS"] = "1"
    e["VBAURFS_METRICS_FILE"] = metrics
    return e


af.clean_child_env = env
fixture = af.Fixture(label, server_bin, client_bin,
                     client_args=["--attr-timeout", "30",
                                  "--entry-timeout", "30"])
rc = 0
try:
    os.mkdir(os.path.join(fixture.export, "d"))
    for i in range(count):
        with open(os.path.join(fixture.export, "d", "f%05d" % i), "wb") as s:
            s.write(b"%05d" % i)
    fixture.start_server()
    fixture.start_clients()
    d = os.path.join(fixture.mnt, "d")
    start = time.monotonic()
    names = sorted(entry.name for entry in os.scandir(d))
    sizes = [os.lstat(os.path.join(d, n)).st_size for n in names]
    list_s = time.monotonic() - start
    errors = []
    start = time.monotonic()
    for n in names:
        try:
            with open(os.path.join(d, n), "rb") as s:
                if s.read() != n[1:].encode():
                    errors.append((n, "content"))
        except OSError as error:
            errors.append((n, error.errno))
    read_s = time.monotonic() - start
    print("%s: entries=%d sizes_ok=%s list_lstat_s=%.3f open_read_s=%.3f "
          "errors=%d first=%r" % (label, len(names),
                                  all(sz == 5 for sz in sizes), list_s,
                                  read_s, len(errors), errors[:3]))
    if errors or len(names) != count:
        rc = 1
finally:
    fixture.close()
    fixture.remove_root()
af.clean_child_env = base_env
for line in open(metrics):
    if line.startswith("summary,client.fuse.getattr.latency_ns,") or \
            line.startswith("summary,client.fuse.readdir"):
        print("  " + line.strip())
sys.exit(rc)
