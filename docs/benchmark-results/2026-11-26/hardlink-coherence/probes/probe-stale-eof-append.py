#!/usr/bin/env python3
"""Probe: mount B holds an O_APPEND writer fd and a primed reader fd open,
with the file size cached. Mount A appends; then B appends through its
already-open fd. The server places B's record after A's. Does B's reader then
see wrong bytes (B's record cached at B's stale local EOF), a short but
correct prefix, or the full file?"""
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
    for flags, tag in ((os.O_WRONLY | os.O_APPEND, "wronly"),
                       (os.O_RDWR | os.O_APPEND, "rdwr")):
        rel = "stale-%s.log" % tag
        path_a = os.path.join(fixture.mnt, rel)
        path_b = os.path.join(fixture.mnt2, rel)
        base = af.nonzero_pattern(8192, 3)
        af.create_file(path_a, base)
        reader = os.open(path_b, os.O_RDONLY)
        writer_b = os.open(path_b, flags)
        try:
            af.prime_fd(reader, base, "B primes")
            os.fstat(writer_b)
            rec_a = af.append_record(1, 16384)
            fd = os.open(path_a, os.O_WRONLY | os.O_APPEND)
            af.write_full(fd, rec_a)
            os.fsync(fd)
            os.close(fd)
            rec_b = af.append_record(2, 4096)
            af.write_full(writer_b, rec_b)
            os.fsync(writer_b)
            backend = af.read_exact(fixture.backend_path(path_a))
            seen = af.read_all_fd(reader)
        finally:
            os.close(writer_b)
            os.close(reader)
        want = base + rec_a + rec_b
        prefix_ok = backend[:len(seen)] == seen
        verdict = ("full" if seen == backend else
                   "short-correct-prefix" if prefix_ok else "WRONG-BYTES")
        print("%s: backend_exact=%s reader_len=%d backend_len=%d verdict=%s"
              " mismatch=%s" % (tag, backend == want, len(seen), len(backend),
                                verdict,
                                af.first_mismatch(backend[:len(seen)], seen)))
        if verdict == "WRONG-BYTES" or backend != want:
            rc = 1
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
