#!/usr/bin/env python3
"""Probe: mount B caches a file's size and pages, mount A appends, then B
appends through its own O_APPEND handle. The server places B's record after
A's; does B's still-open reader see server bytes (possibly truncated) or B's
record at the stale local EOF (wrong bytes)?"""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label = sys.argv[2], sys.argv[3], sys.argv[4]
extra = sys.argv[5:]
fixture = af.Fixture(label, server_bin, client_bin, mounts=2,
                     client_args=["--attr-timeout", "30",
                                  "--eof-trust-timeout", "30"] + extra)
rc = 0
try:
    fixture.start_server()
    fixture.start_clients()
    rel = "shared.log"
    path_a = os.path.join(fixture.mnt, rel)
    path_b = os.path.join(fixture.mnt2, rel)
    base = af.nonzero_pattern(8192, 3)
    af.create_file(path_a, base)
    for flags, label2 in ((os.O_WRONLY | os.O_APPEND, "wronly"),
                          (os.O_RDWR | os.O_APPEND, "rdwr")):
        os.truncate(path_a, 0)
        fd = os.open(path_a, os.O_WRONLY)
        af.write_full(fd, base)
        os.fsync(fd)
        os.close(fd)
        reader = os.open(path_b, os.O_RDONLY)
        af.prime_fd(reader, base, "B primes")
        os.stat(path_b)
        rec_a = af.append_record(1, 16384)
        fd = os.open(path_a, os.O_WRONLY | os.O_APPEND)
        af.write_full(fd, rec_a)
        os.fsync(fd)
        os.close(fd)
        rec_b = af.append_record(2, 4096)
        fd = os.open(path_b, flags)
        af.write_full(fd, rec_b)
        os.fsync(fd)
        os.close(fd)
        backend = af.read_exact(fixture.backend_path(path_a))
        seen = af.read_all_fd(reader)
        os.close(reader)
        want = base + rec_a + rec_b
        ok_backend = backend == want
        prefix_ok = backend[:len(seen)] == seen
        print("%s: backend_exact=%s reader_len=%d reader_is_backend_prefix=%s"
              " first_mismatch=%s" % (label2, ok_backend, len(seen), prefix_ok,
                                      af.first_mismatch(backend[:len(seen)],
                                                        seen)))
        if not (ok_backend and prefix_ok):
            rc = 1
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
