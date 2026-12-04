#!/usr/bin/env python3
"""Mounted correctness fixture for the opt-in buffered O_APPEND mode."""

import argparse
import errno
import mmap
import os
import shutil
import signal
import sys
import threading
import time
import traceback

from append_fixture import (
    Call,
    Fixture,
    read_exact,
    require,
    resume_server,
    stop_server,
    wait_path,
)

GROUP = 256 * 1024
EFBIG_LIMIT = 1024 * 1024
CASE_TIMEOUT = 45
CLIENT = None
SERVER = None
FIXTURES = []


def block(tag, size=GROUP):
    if tag > 255 or size < 8:
        raise ValueError("invalid test block")
    return tag.to_bytes(8, "little") + bytes([tag]) * (size - 8)


def wait_remote(path, expected, label, timeout=10):
    deadline = time.monotonic() + timeout
    actual = None
    while time.monotonic() < deadline:
        try:
            actual = read_exact(path)
            if actual == expected:
                return
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    detail = "missing" if actual is None else "%d bytes, expected %d" % (len(actual), len(expected))
    raise AssertionError("%s did not propagate while fd remained open: %s" % (label, detail))


def write_groups(fd, groups):
    for data in groups:
        written = os.write(fd, data)
        require(written == len(data), "short append: %d of %d" % (written, len(data)))


def case_streams(args):
    name = "streams.bin"
    paths = [os.path.join(args.mnt, name), os.path.join(args.mnt2, name)]
    backing = os.path.join(args.export, name)
    fd = os.open(paths[0], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    os.close(fd)
    require(os.stat(paths[0]).st_size == 0 and os.stat(paths[1]).st_size == 0,
            "cross-mount empty-file stat failed")
    prefix = b"REMOTE-PREFIX-SELECTED-AT-EOF\n"
    with open(backing, "r+b") as stream:
        stream.write(prefix)
        stream.flush()
        os.fsync(stream.fileno())

    per_writer = 128
    record_size = 16 * 1024

    def record(index):
        return index.to_bytes(8, "little") + bytes([index % 251]) * (record_size - 8)

    def writer(path, first):
        writer_fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            for index in range(first, first + per_writer):
                data = record(index)
                require(os.write(writer_fd, data) == len(data), "short tagged append")
            os.fsync(writer_fd)
        finally:
            os.close(writer_fd)

    workers = [Call(writer, paths[0], 0).start(), Call(writer, paths[1], per_writer).start()]
    for worker in workers:
        worker.finish(35, "tagged long stream")
    payload = read_exact(backing)
    require(payload.startswith(prefix), "an append overwrote the remote prefix")
    payload = payload[len(prefix):]
    require(len(payload) == 2 * per_writer * record_size, "tagged stream has wrong length")
    seen = set()
    previous = {0: -1, per_writer: per_writer - 1}
    for position in range(2 * per_writer):
        data = payload[position * record_size:(position + 1) * record_size]
        require(len(data) == record_size, "truncated tagged record")
        index = int.from_bytes(data[:8], "little")
        require(index < 2 * per_writer and index not in seen, "duplicate or invalid record %d" % index)
        require(data == record(index), "corrupt tagged record %d" % index)
        owner = (index // per_writer) * per_writer
        require(index > previous[owner], "per-writer order violation at record %d" % index)
        previous[owner] = index
        seen.add(index)
    require(seen == set(range(2 * per_writer)), "incomplete tagged record set")
    print("PASS: long tagged streams, remote prefix, cross-mount uniqueness and per-writer order")


def case_backpressure(args):
    backing = os.path.join(args.export, "backpressure.bin")
    fd = os.open(os.path.join(args.mnt, "backpressure.bin"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    groups = [block(10), block(11), block(12)]
    accepted = []
    errors = []
    done = threading.Event()
    stopped = True
    stop_server(args.server_pid)

    def writer():
        try:
            for index, data in enumerate(groups):
                require(os.write(fd, data) == len(data), "short backpressure append")
                accepted.append(index)
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()

    worker = threading.Thread(target=writer, daemon=True)
    try:
        worker.start()
        deadline = time.monotonic() + 2
        while len(accepted) < 2 and not done.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        require(len(accepted) == 2 and not done.is_set(),
                "first two whole callbacks were not accepted locally: %r %r" % (accepted, errors))
        require(not done.wait(0.5) and accepted == [0, 1],
                "third callback did not encounter bounded backpressure: %r" % accepted)
        print("PASS: two 256 KiB callbacks returned early; third blocked behind bounded queue")
        resume_server(args.server_pid)
        stopped = False
        require(done.wait(15), "paused writer did not finish after server resume")
        require(not errors, "backpressure writer failed: %r" % errors)
        require(accepted == [0, 1, 2], "writer completion set differs after resume")
        Call(os.fsync, fd).start().finish(10, "backpressure fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(fd)
    require(read_exact(backing) == b"".join(groups), "backpressure readback mismatch")
    print("PASS: resumed queue drained without loss or reordering")


def case_settle(args):
    # Positive control plus the settlement interaction, both deterministic:
    # with nothing else on the mount, one accepted append returns while the
    # server is paused. A metadata op on an unrelated file then settles
    # deferred writes; it may hold that op and the writer's next append until
    # resume, but every call must then complete with exact, ordered bytes.
    backing = os.path.join(args.export, "settle.bin")
    other = os.path.join(args.mnt, "settle-unrelated")
    with open(other, "wb") as stream:
        stream.write(b"x")
    fd = os.open(os.path.join(args.mnt, "settle.bin"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    groups = [block(70, 16384), block(71, 16384)]
    stopped = True
    stop_server(args.server_pid)
    try:
        first = Call(write_groups, fd, groups[:1]).start()
        require(first.done.wait(3.0),
                "buffered append did not return while the server was paused")
        first.finish(0.1, "first settle append")
        print("PASS: one accepted append returned with the server paused")
        scan = Call(os.stat, other).start()
        second = Call(write_groups, fd, groups[1:]).start()
        held = not second.done.wait(1.0)
        resume_server(args.server_pid)
        stopped = False
        scan.finish(15, "unrelated stat across settlement")
        second.finish(15, "second append across settlement")
        Call(os.fsync, fd).start().finish(10, "settle fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(fd)
    require(read_exact(backing) == b"".join(groups), "settle readback mismatch")
    print("PASS: settlement by an unrelated stat kept bytes exact and ordered "
          "(second append %s until resume)" % ("held" if held else "not held"))


def case_isolated_read(args):
    # Per-inode read gating: a pending write window on one file must not hold
    # a read of a different, already-open file. The server is stopped after
    # one buffered append returns, so that append stays pending; a read of an
    # unrelated file must still be answered from the client's read buffer.
    # The reader uses O_DIRECT so the read reaches the daemon instead of the
    # kernel page cache. Before per-inode gating every daemon read on the
    # mount waited for the writer's window to drain.
    other_backing = os.path.join(args.export, "isolated-other.bin")
    payload = block(80, 64 * 1024)
    with open(other_backing, "wb") as stream:
        stream.write(payload)
    reader = os.open(os.path.join(args.mnt, "isolated-other.bin"),
                     os.O_RDONLY | os.O_DIRECT)
    writer = os.open(os.path.join(args.mnt, "isolated-writer.bin"),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    stopped = False
    buf = mmap.mmap(-1, len(payload))
    try:
        # Prime the reader so the client holds its bytes before the stop.
        require(os.preadv(reader, [buf], 0) == len(payload) and bytes(buf) == payload,
                "isolated prime read mismatch")
        stop_server(args.server_pid)
        stopped = True
        first = Call(write_groups, writer, [block(81, 16384)]).start()
        require(first.done.wait(3.0),
                "buffered append did not return while the server was paused")
        first.finish(0.1, "isolated append")
        read = Call(os.preadv, reader, [buf], 0).start()
        isolated = read.done.wait(3.0)
        resume_server(args.server_pid)
        stopped = False
        got = read.finish(15, "isolated read")
        require(got == len(payload) and bytes(buf) == payload,
                "isolated read returned wrong bytes")
        require(isolated, "read of an unrelated open file waited for another "
                          "file's pending write window")
        Call(os.fsync, writer).start().finish(10, "isolated fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(writer)
        os.close(reader)
        buf.close()
    require(read_exact(os.path.join(args.export, "isolated-writer.bin")) == block(81, 16384),
            "isolated writer readback mismatch")
    print("PASS: a pending write window on one file did not hold a read of another")


def case_idle(args):
    backing = os.path.join(args.export, "idle.bin")
    fd = os.open(os.path.join(args.mnt, "idle.bin"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    try:
        initial_groups = [block(20), block(21), block(22)]
        initial = b"".join(initial_groups)
        Call(write_groups, fd, initial_groups).start().finish(10, "idle initial writes")
        wait_remote(backing, initial, "initial idle propagation")
        tail = block(23, 64 * 1024)
        Call(write_groups, fd, [tail]).start().finish(10, "idle tail write")
        wait_remote(backing, initial + tail, "tail idle propagation")
        print("PASS: idle dispatch reached remote EOF twice while writer fd stayed open")
    finally:
        os.close(fd)


def one_drain(args, use_close, tag):
    label = "close" if use_close else "fsync"
    name = "drain-%s.bin" % label
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    groups = [block(tag), block(tag + 1)]
    stopped = True
    stop_server(args.server_pid)
    drain = None
    try:
        Call(write_groups, fd, groups).start().finish(2, "%s early queue" % label)
        drain = Call(os.close if use_close else os.fsync, fd).start()
        drain.require_blocked(0.35, label)
        resume_server(args.server_pid)
        stopped = False
        drain.finish(15, label + " drain")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if not use_close:
            os.close(fd)
    require(read_exact(backing) == b"".join(groups), "%s drain bytes differ" % label)
    print("PASS: %s blocked while paused, then drained exact queued bytes" % label)


def case_drain(args):
    one_drain(args, False, 30)
    one_drain(args, True, 32)


def one_sync(args, sync_flag, label, tag):
    name = label + ".bin"
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | sync_flag, 0o600)
    data = block(tag)
    stopped = True
    stop_server(args.server_pid)
    try:
        writer = Call(write_groups, fd, [data]).start()
        writer.require_blocked(0.5, label + " write")
        resume_server(args.server_pid)
        stopped = False
        writer.finish(15, label + " strict write")
        Call(os.fsync, fd).start().finish(10, label + " fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(fd)
    require(read_exact(backing) == data, label + " payload differs")
    print("PASS: %s did not return before a server response" % label)


def case_sync(args):
    one_sync(args, os.O_SYNC, "O_SYNC", 40)
    one_sync(args, os.O_DSYNC, "O_DSYNC", 41)


def case_disconnect(args):
    name = "disconnect.bin"
    path = os.path.join(args.mnt, name)
    backing = os.path.join(args.export, name)
    prefix = block(50, 64 * 1024)
    abandoned = [block(51), block(52)]
    after = block(53, 64 * 1024)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    Call(write_groups, fd, [prefix]).start().finish(10, "disconnect prefix write")
    Call(os.fsync, fd).start().finish(10, "disconnect prefix fsync")

    stopped = True
    stop_server(args.server_pid)
    fsync = None
    fd_open = True
    try:
        Call(write_groups, fd, abandoned).start().finish(2, "disconnect abandoned writes")
        fsync = Call(os.fsync, fd).start()
        fsync.require_blocked(0.25, "ambiguous fsync")
        os.kill(args.server_pid, signal.SIGKILL)
        stopped = False
        wait_path(args.restart_marker, 15, "replacement server marker")
        sync_error = fsync.outcome(15, "disconnect fsync")
        close_error = Call(os.close, fd).start().outcome(10, "disconnect close")
        fd_open = False
        require(isinstance(sync_error, OSError) or isinstance(close_error, OSError),
                "disconnect ambiguity was not reported by fsync or close")
        print("PASS: disconnected queued writes reported ambiguity at fsync/close")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass

    new_fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        Call(write_groups, new_fd, [after]).start().finish(15, "post-reconnect append")
        Call(os.fsync, new_fd).start().finish(10, "post-reconnect fsync")
    finally:
        os.close(new_fd)
    require(read_exact(backing) == prefix + after,
            "abandoned writes were replayed or committed across disconnect")
    print("PASS: reconnect preserved prefix plus new append, with no abandoned-write replay")


def case_efbig(args):
    name = "efbig.bin"
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    prefix_groups = [block(tag) for tag in range(60, 64)]
    prefix = b"".join(prefix_groups)
    require(len(prefix) == EFBIG_LIMIT, "internal EFBIG prefix size error")
    stopped = False
    fd_open = True
    try:
        Call(write_groups, fd, prefix_groups).start().finish(15, "EFBIG prefix writes")
        Call(os.fsync, fd).start().finish(10, "EFBIG prefix fsync")
        require(read_exact(backing) == prefix, "EFBIG initial prefix differs")

        stop_server(args.server_pid)
        stopped = True
        Call(write_groups, fd, [block(64)]).start().finish(2, "early over-limit append")
        fsync = Call(os.fsync, fd).start()
        fsync.require_blocked(0.35, "deferred EFBIG fsync")
        resume_server(args.server_pid)
        stopped = False
        sync_error = fsync.outcome(15, "EFBIG fsync drain")
        close_error = Call(os.close, fd).start().outcome(10, "EFBIG close drain")
        fd_open = False
        errors = [error for error in (sync_error, close_error) if error is not None]
        require(any(isinstance(error, OSError) and error.errno == errno.EFBIG for error in errors),
                "deferred EFBIG was not reported at fsync/close: %r" % errors)
        actual = read_exact(backing)
        require(actual == prefix,
                "EFBIG left a non-prefix/corrupt payload: %d of %d bytes" % (len(actual), len(prefix)))
        print("PASS: over-limit write returned early; fsync/close reported real EFBIG")
        print("PASS: RLIMIT_FSIZE backend retained the exact contiguous 1 MiB prefix")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass


CASES = {
    "streams": case_streams,
    "backpressure": case_backpressure,
    "idle": case_idle,
    "settle": case_settle,
    "isolated_read": case_isolated_read,
    "drain": case_drain,
    "sync": case_sync,
    "disconnect": case_disconnect,
    "efbig": case_efbig,
}


def run_case(fixture, name, restart_server=False):
    print("CASE: " + name, flush=True)
    argv = [sys.executable, os.path.abspath(__file__), "--run-case", name,
            "--export", fixture.export, "--mnt", fixture.mnt,
            "--server-pid", str(fixture.server_pid),
            "--restart-marker", fixture.restart_marker]
    if fixture.mnt2:
        argv += ["--mnt2", fixture.mnt2]
    fixture.run_case_argv(argv, name, CASE_TIMEOUT, restart_server=restart_server)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-case", choices=sorted(CASES), help=argparse.SUPPRESS)
    parser.add_argument("--export", help=argparse.SUPPRESS)
    parser.add_argument("--mnt", help=argparse.SUPPRESS)
    parser.add_argument("--mnt2", help=argparse.SUPPRESS)
    parser.add_argument("--server-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--restart-marker", default="", help=argparse.SUPPRESS)
    return parser.parse_args()


def preflight():
    global CLIENT, SERVER
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    CLIENT = os.path.realpath(os.environ.get("VBAURFS_CLIENT", os.path.join(root, "build", "vbaurfs-client")))
    SERVER = os.path.realpath(os.environ.get("VBAURFS_SERVER", os.path.join(root, "build", "vbaurfs-server")))
    for label, path in (("client", CLIENT), ("server", SERVER)):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise RuntimeError("%s binary not executable: %s" % (label, path))
    if not (shutil.which("fusermount3") or shutil.which("fusermount")) \
            or not os.path.exists("/dev/fuse"):
        print("SKIP: FUSE device or fusermount unavailable", file=sys.stderr)
        return False
    return True


def main():
    args = parse_args()
    if args.run_case:
        CASES[args.run_case](args)
        return 0
    if not preflight():
        return 77
    result = 0
    try:
        normal = Fixture("normal", SERVER, CLIENT, mounts=2,
                         client_args=["--buffered-append"])
        FIXTURES.append(normal)
        normal.start_server()
        normal.start_clients()
        for name in ("streams", "backpressure", "idle", "settle", "drain", "sync"):
            run_case(normal, name)
        run_case(normal, "disconnect", restart_server=True)
        normal.close()

        # --no-direct-read keeps the reader's bytes in the client read buffer,
        # so its read can complete without the (stopped) server.
        isolated = Fixture("isolated", SERVER, CLIENT, mounts=1,
                           client_args=["--buffered-append", "--no-direct-read"])
        FIXTURES.append(isolated)
        isolated.start_server()
        isolated.start_clients()
        run_case(isolated, "isolated_read")
        isolated.close()

        limited = Fixture("efbig", SERVER, CLIENT, mounts=1,
                          file_limit=EFBIG_LIMIT,
                          client_args=["--buffered-append"])
        FIXTURES.append(limited)
        limited.start_server()
        limited.start_clients()
        run_case(limited, "efbig")
        limited.close()
        print("PASS: buffered append mounted regression")
    except BaseException:
        traceback.print_exc()
        result = 2
    finally:
        for fixture in reversed(FIXTURES):
            try:
                fixture.close()
            except BaseException as error:
                print("FAIL: %s" % error, file=sys.stderr)
                result = 2
        if result == 0:
            for fixture in FIXTURES:
                try:
                    fixture.remove_root()
                except BaseException as error:
                    print("FAIL: fixture residue %s: %s" % (fixture.root, error), file=sys.stderr)
                    result = 2
        else:
            for fixture in FIXTURES:
                print("LOGS: %s" % fixture.log_root, file=sys.stderr)
                print("DATA: %s" % fixture.root, file=sys.stderr)
    return result


if __name__ == "__main__":
    sys.exit(main())
