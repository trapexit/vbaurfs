#!/usr/bin/env python3
"""Probe: with the server SIGSTOPped, does a buffered O_APPEND write on a
write-only handle return, for a plain file and for a hardlinked file?"""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label = sys.argv[2], sys.argv[3], sys.argv[4]
extra = sys.argv[5:]
args = ["--attr-timeout", "30", "--eof-trust-timeout", "30",
        "--buffered-append"] + extra
fixture = af.Fixture(label, server_bin, client_bin, client_args=args)
rc = 0
try:
    fixture.start_server()
    fixture.start_clients()
    d1 = os.path.join(fixture.mnt, "d1")
    d2 = os.path.join(fixture.mnt, "d2")
    os.mkdir(d1)
    os.mkdir(d2)
    base = af.nonzero_pattern(8192, 131)
    plain = os.path.join(d1, "plain")
    af.create_file(plain, base)
    p1, _ = af.make_linked_pair(d1, d2, "linked", base)
    for name, path in (("plain", plain), ("linked", p1)):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            af.stop_server(fixture.server_pid)
            try:
                call = af.Call(af.write_full, fd, af.append_record(1, 16384))
                call.start()
                done = call.done.wait(3.0)
            finally:
                af.resume_server(fixture.server_pid)
            call.finish(30.0, name + " append after resume")
            os.fsync(fd)
            print("%s: returned-while-paused=%s" % (name, done), flush=True)
            if not done:
                rc = 1
        finally:
            os.close(fd)
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
