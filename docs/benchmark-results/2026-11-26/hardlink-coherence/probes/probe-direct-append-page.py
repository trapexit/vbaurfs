#!/usr/bin/env python3
"""Probe: does a direct O_APPEND write leave a stale cached partial page on
another open of the SAME name? Isolates kernel page cache from aliasing."""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label = sys.argv[2], sys.argv[3], sys.argv[4]
client_args = ["--attr-timeout", "30", "--eof-trust-timeout", "30"] + sys.argv[5:]
fixture = af.Fixture(label, server_bin, client_bin, client_args=client_args)
rc = 0
try:
    fixture.start_server()
    fixture.start_clients()
    for name, writer_flags in (("wronly-append", os.O_WRONLY | os.O_APPEND),
                               ("rdwr-append", os.O_RDWR | os.O_APPEND),
                               ("wronly-pos", os.O_WRONLY)):
        path = os.path.join(fixture.mnt, name)
        base = af.nonzero_pattern(4093, 113)
        tail = af.nonzero_pattern(3, 127)
        af.create_file(path, base)
        reader = os.open(path, os.O_RDWR)
        writer = os.open(path, writer_flags)
        try:
            af.prime_fd(reader, base, name + " prime")
            if writer_flags & os.O_APPEND:
                os.write(writer, tail)
            else:
                os.pwrite(writer, tail, len(base))
            got = af.read_all_fd(reader)
            want = base + tail
            mism = af.first_mismatch(want, got)
            print("%s: len=%d mismatch=%s" % (name, len(got), mism))
            if mism is not None:
                rc = 1
        finally:
            os.close(writer)
            os.close(reader)
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
