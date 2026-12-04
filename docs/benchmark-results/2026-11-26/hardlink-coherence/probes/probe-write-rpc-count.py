#!/usr/bin/env python3
"""Probe: count client getxattr/getattr callbacks caused by N small O_APPEND
writes to a plain file versus a hardlinked file (metrics at client exit)."""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label, kind, metrics = sys.argv[2:7]
extra = sys.argv[7:]
WRITES = 20
_base_env = af.clean_child_env


def _metrics_env():
    env = _base_env()
    env["VBAURFS_METRICS"] = "1"
    env["VBAURFS_METRICS_FILE"] = metrics
    return env


af.clean_child_env = _metrics_env
fixture = af.Fixture(label, server_bin, client_bin,
                     client_args=["--attr-timeout", "30",
                                  "--eof-trust-timeout", "30"] + extra)
try:
    fixture.start_server()
    fixture.start_clients()
    d1 = os.path.join(fixture.mnt, "d1")
    d2 = os.path.join(fixture.mnt, "d2")
    os.mkdir(d1)
    os.mkdir(d2)
    base = af.nonzero_pattern(8192, 131)
    if kind == "linked":
        path, _ = af.make_linked_pair(d1, d2, "f", base)
    else:
        path = os.path.join(d1, "f")
        af.create_file(path, base)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        for index in range(WRITES):
            af.write_full(fd, af.append_record(index, 4096))
    finally:
        os.close(fd)
finally:
    fixture.close()
    fixture.remove_root()
