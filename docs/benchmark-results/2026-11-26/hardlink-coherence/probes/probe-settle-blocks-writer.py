#!/usr/bin/env python3
"""Probe: with buffered appends staged and the server paused, a stat of an
UNRELATED file on the same mount (as a scanner would issue) settles deferred
writes; does that also block the buffered writer's next write?"""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, label = sys.argv[2], sys.argv[3], sys.argv[4]
fixture = af.Fixture(label, server_bin, client_bin,
                     client_args=["--attr-timeout", "0", "--buffered-append"])
rc = 0
try:
    fixture.start_server()
    fixture.start_clients()
    log = os.path.join(fixture.mnt, "app.log")
    other = os.path.join(fixture.mnt, "unrelated")
    af.create_file(log, b"")
    af.create_file(other, b"x")
    fd = os.open(log, os.O_WRONLY | os.O_APPEND)
    try:
        af.stop_server(fixture.server_pid)
        try:
            first = af.Call(af.write_full, fd, af.append_record(1, 16384)).start()
            first_ok = first.done.wait(3.0)
            scanner = af.Call(os.stat, other).start()
            scanner_done = scanner.done.wait(2.0)
            second = af.Call(af.write_full, fd, af.append_record(2, 16384)).start()
            second_ok = second.done.wait(3.0)
        finally:
            af.resume_server(fixture.server_pid)
        for call, what in ((first, "first"), (scanner, "stat"), (second, "second")):
            call.finish(30.0, what + " after resume")
        os.fsync(fd)
        print("first write returned while paused: %s" % first_ok)
        print("unrelated stat returned while paused: %s" % scanner_done)
        print("second write returned while paused: %s" % second_ok)
        want = af.append_record(1, 16384) + af.append_record(2, 16384)
        got = af.read_exact(fixture.backend_path(log))
        print("backend exact after resume+fsync: %s" % (got == want))
        if got != want:
            rc = 1
    finally:
        os.close(fd)
finally:
    fixture.close()
    fixture.remove_root()
sys.exit(rc)
