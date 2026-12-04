#!/usr/bin/env python3
"""Probe: two O_WRONLY|O_APPEND handles on ONE mount append tagged records
concurrently while a primed reader keeps the file open. After fsync of both
writers, compare the primed reader (page cache), a fresh open and the backend.
A difference means local page placement diverged from server EOF placement."""
import os
import random
import sys
import threading

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label = sys.argv[2], sys.argv[3], sys.argv[4]
extra = sys.argv[5:]
RECORDS = 48
SIZE = 4096
fixture = af.Fixture(label, server_bin, client_bin,
                     client_args=["--attr-timeout", "30",
                                  "--eof-trust-timeout", "30"] + extra)
rc = 0
try:
    fixture.start_server()
    fixture.start_clients()
    path = os.path.join(fixture.mnt, "order.bin")
    base = af.nonzero_pattern(8192, 11)
    af.create_file(path, base)
    reader = os.open(path, os.O_RDONLY)
    af.prime_fd(reader, base, "prime")
    errors = []

    def worker(tag):
        rng = random.Random(tag)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            for index in range(RECORDS):
                af.write_full(fd, af.append_record(tag * 1000 + index, SIZE))
                if rng.random() < 0.3:
                    threading.Event().wait(rng.random() * 0.002)
            os.fsync(fd)
        except BaseException as error:
            errors.append(error)
        finally:
            os.close(fd)

    threads = [threading.Thread(target=worker, args=(tag,)) for tag in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise SystemExit("writer errors: %r" % errors)
    backend = af.read_exact(fixture.backend_path(path))
    primed = af.read_all_fd(reader)
    fd = os.open(path, os.O_RDONLY)
    try:
        fresh = af.read_all_fd(fd)
    finally:
        os.close(fd)
    os.close(reader)
    want = len(base) + 2 * RECORDS * SIZE
    print("backend_len=%d expected=%d" % (len(backend), want))
    for name, data in (("primed", primed), ("fresh", fresh)):
        mismatch = af.first_mismatch(backend, data)
        print("%s vs backend: %s" % (name, mismatch or "identical"))
        if mismatch is not None:
            rc = 1
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
