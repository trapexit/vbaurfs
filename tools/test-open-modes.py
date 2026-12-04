#!/usr/bin/env python3
"""Coherent cached-write open modes on kernels without FUSE_DIRECT_IO_ALLOW_MMAP.

Before Linux 6.6 a direct (FOPEN_DIRECT_IO) write never drops cached pages.
The default therefore keeps write-only handles on the page cache too, rather
than mixing a direct writer with cached readers of the same inode. On one
loopback mount with default flags this test checks:

  1. alone: an ordinary write-only open writes data visible to a later open.
  2. reader first: a writer beside an open, primed reader stays coherent and
     the reader retains MAP_SHARED.
  3. writer first: a reader opened after the writer is also page-cached, sees
     each write at once, and accepts MAP_SHARED and MAP_PRIVATE.
  4. handoff: replacing a write-only open with O_RDWR does not make later
     readers direct or break coherence.
  5. other inode: readers remain page-cached while another file is written.
  6. tail -f: a follower sees every record exactly with either open order.

The final metrics assertions prove that the old-kernel conservative mode was
actually selected and no direct write-only handle was used. A separate mount
with --fast-write-only is the negative control: its direct writer really does
leave a primed cached reader stale while a fresh open sees the write, proving
that the default checks exercise the unsafe behavior they exclude.

The stale-reader --fast-write-only control is skipped on kernels with the
capability (6.6+); the default coherence and mmap checks still run there
against the capability-gated direct-write arm.

A run-scoped probe compares native and mounted write-only partial writes,
preflights backend atime behavior, and checks O_NOATIME propagation using
separate cold files. A second mount explicitly disables direct reads and
writes plus metadata caching. Kernel/cache policy may complete a cold
partial write without a backend page-fill read, so those cases do not treat
an unchanged plain-read atime as proof that a fill occurred.

In either arm, the write-only open itself must succeed. An EACCES from pwrite,
fsync, or close is therefore not confused with an open-time rejection.
When a backend page-fill read is required, an unprivileged server's EACCES
is accepted as the documented read-authority limitation. Either successful
writes or that retained error leaves an exact expected backend file.

A separate wire-level control opens visible O_WRONLY handles and issues
ReadFH directly, instead of relying on a particular cold-write kernel policy.
For readable files it checks exact backend bytes and plain-versus-O_NOATIME
atime behavior. For an unprivileged backend, an unreadable file must return
EACCES and leave the original bytes unchanged. This exercises the actual
read-only descriptor reopen used for cached write backfill.

usage: test-open-modes.py SERVER CLIENT
"""
import errno
import mmap
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import append_fixture as af  # noqa: E402

failures = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


def counters(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path) as stream:
        for line in stream:
            fields = line.rstrip("\n").split(",")
            if len(fields) == 6 and fields[0] == "counter":
                out[fields[1]] = int(fields[3])
    return out


def metrics_path(label):
    directory = tempfile.mkdtemp(prefix="vbaurfs-%s-metrics." % label,
                                 dir=os.environ.get("TMPDIR"))
    return os.path.join(directory, "client.csv")


def start_with_metrics(fx, metrics):
    base_env = af.clean_child_env

    def env():
        child = base_env()
        child["VBAURFS_METRICS"] = "1"
        child["VBAURFS_METRICS_FILE"] = metrics
        return child

    fx.start_server()
    af.clean_child_env = env
    try:
        fx.start_clients()
    finally:
        af.clean_child_env = base_env


def map_shared(fd, size):
    try:
        mmap.mmap(fd, size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ).close()
        return "ok"
    except OSError as error:
        return errno.errorcode.get(error.errno, str(error.errno))


def map_private_reads(fd, size, want):
    m = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ)
    try:
        return m[:len(want)] == want
    finally:
        m.close()


def old_kernel():
    match = re.match(r"(\d+)\.(\d+)", platform.release())
    return match is not None and (int(match.group(1)), int(match.group(2))) < (6, 6)


WRITE_PROBE_SIZE = 8192
WRITE_PROBE_OFFSET = 100
WRITE_PROBE_PATCH = bytes(range(100, 200))
OLD_ATIME_NS = 946684800 * 1000000000
SENTINEL_MTIME_NS = OLD_ATIME_NS + 60 * 1000000000


def effective_dac_override():
    if os.geteuid() == 0:
        return True
    with open("/proc/self/status") as stream:
        cap_eff = next(int(line.split()[1], 16) for line in stream
                       if line.startswith("CapEff:"))
    return bool(cap_eff & (1 << 1))  # CAP_DAC_OVERRIDE


def partial_write(path, noatime):
    """Return (open_error, post_open_error), keeping failure phases distinct."""
    flags = os.O_WRONLY | (os.O_NOATIME if noatime else 0)
    try:
        fd = os.open(path, flags)
    except OSError as caught:
        return caught, None

    error = None
    try:
        written = os.pwrite(fd, WRITE_PROBE_PATCH, WRITE_PROBE_OFFSET)
        if written != len(WRITE_PROBE_PATCH):
            raise OSError(errno.EIO, "short pwrite: %d of %d bytes"
                          % (written, len(WRITE_PROBE_PATCH)))
        os.fsync(fd)
    except OSError as caught:
        error = caught
    finally:
        try:
            os.close(fd)
        except OSError as caught:
            if error is None:
                error = caught
    return None, error


def native_read(path, noatime):
    flags = os.O_RDONLY | (os.O_NOATIME if noatime else 0)
    fd = -1
    data = None
    error = None
    try:
        fd = os.open(path, flags)
        data = os.pread(fd, len(WRITE_PROBE_PATCH), WRITE_PROBE_OFFSET)
    except OSError as caught:
        error = caught
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as caught:
                if error is None:
                    error = caught
    return data, error


def io_error(error):
    if error is None:
        return "none"
    return "%s: %s" % (errno.errorcode.get(error.errno, error.errno), error)


class CachedWriteProbe:
    """Native preflight plus one cold-file probe set per mounted arm."""

    def __init__(self):
        self.native_done = False
        self.serial = 0
        self.backend_read_override = effective_dac_override()
        if self.backend_read_override:
            print("NOTE: euid 0 or effective CAP_DAC_OVERRIDE is active; "
                  "the unprivileged read-proxy permission failure is not reproduced",
                  flush=True)

    def native_atime_preflight(self, directory):
        path = os.path.join(directory, "atime-preflight")
        base = af.nonzero_pattern(WRITE_PROBE_SIZE, 19)
        want = base[WRITE_PROBE_OFFSET:WRITE_PROBE_OFFSET + len(WRITE_PROBE_PATCH)]
        af.create_file(path, base)

        def reset_sentinel(what):
            os.utime(path, ns=(OLD_ATIME_NS, SENTINEL_MTIME_NS))
            info = os.stat(path)
            check((info.st_atime_ns, info.st_mtime_ns)
                  == (OLD_ATIME_NS, SENTINEL_MTIME_NS),
                  "%s: old atime and reset sentinel mtime installed" % what)
            return info.st_atime_ns

        before = reset_sentinel("native plain-read preflight")
        data, error = native_read(path, False)
        after = os.stat(path)
        check(error is None and data == want,
              "native plain-read preflight: real pread returned exact bytes (%s)"
              % io_error(error))
        check(error is None and after.st_atime_ns > before,
              "native plain-read preflight: backend atime advanced from %d to %d "
              "(required for a non-vacuous O_NOATIME test)"
              % (before, after.st_atime_ns))
        check(after.st_mtime_ns == SENTINEL_MTIME_NS,
              "native plain-read preflight: sentinel mtime remained reset")

        before = reset_sentinel("native O_NOATIME read preflight")
        data, error = native_read(path, True)
        after = os.stat(path)
        check(error is None and data == want,
              "native O_NOATIME read preflight: real pread returned exact bytes (%s)"
              % io_error(error))
        check(error is None and after.st_atime_ns == before,
              "native O_NOATIME read preflight: old atime sentinel stayed exactly %d "
              "(observed %d)" % (before, after.st_atime_ns))
        check(after.st_mtime_ns == SENTINEL_MTIME_NS,
              "native O_NOATIME read preflight: sentinel mtime remained reset")

    def write_case(self, backend_dir, io_dir, name, mode, noatime, what,
                   permitted_backend_read_failure=False):
        self.serial += 1
        base = af.nonzero_pattern(WRITE_PROBE_SIZE, 20 + self.serial)
        want = (base[:WRITE_PROBE_OFFSET] + WRITE_PROBE_PATCH
                + base[WRITE_PROBE_OFFSET + len(WRITE_PROBE_PATCH):])
        backend = os.path.join(backend_dir, name)
        io_path = os.path.join(io_dir, name)
        af.create_file(backend, base, mode)
        os.chmod(backend, mode)
        os.utime(backend, ns=(OLD_ATIME_NS, SENTINEL_MTIME_NS))
        before_info = os.stat(backend)
        before = before_info.st_atime_ns
        check((before, before_info.st_mtime_ns)
              == (OLD_ATIME_NS, SENTINEL_MTIME_NS),
              "%s: cold 8192-byte file has old-atime and sentinel-mtime" % what)

        open_error, error = partial_write(io_path, noatime)
        # Record the page-fill result before chmod or the verification read can
        # affect metadata. The file remains cold to the mount until this open.
        after = os.stat(backend).st_atime_ns
        os.chmod(backend, 0o600)
        # These owner-created files must accept a write-only open. Never
        # classify an open-time EACCES as a later page-fill permission error.
        check(open_error is None,
              "%s: owner-authorized O_WRONLY%s open succeeded (%s)"
              % (what, "|O_NOATIME" if noatime else "", io_error(open_error)))
        if permitted_backend_read_failure:
            # Kernel/cache policy can complete a cold partial write without a
            # read-for-write fill. If it does request the fill, an unprivileged
            # server's EACCES is the accepted documented limitation.
            check(error is None or error.errno == errno.EACCES,
                  "%s: O_WRONLY%s wrote successfully, or reached the documented "
                  "EACCES page-fill limitation (observed %s)"
                  % (what, "|O_NOATIME" if noatime else "", io_error(error)))
        else:
            check(error is None,
                  "%s: O_WRONLY%s pwrite/fsync/close wrote 100 bytes at offset 100 (%s)"
                  % (what, "|O_NOATIME" if noatime else "", io_error(error)))
        expected = want if open_error is None and error is None else base
        try:
            got = af.read_exact(backend)
        except OSError as caught:
            check(False, "%s: entire-content backend verification failed to read (%s)"
                  % (what, caught))
        else:
            mismatch = af.first_mismatch(expected, got)
            check(mismatch is None,
                  "%s: entire 8192-byte backend content is exact (%s%s)"
                  % (what, mismatch or "no mismatch",
                     "; all other bytes unchanged" if mismatch is None else ""))
        return before, after, error

    def run(self, fx, label):
        if not self.native_done:
            native_dir = os.path.join(fx.export, "write-only-native-controls")
            os.mkdir(native_dir)
            self.native_atime_preflight(native_dir)
            self.write_case(native_dir, native_dir, "0200-plain", 0o200, False,
                            "native 0200 O_WRONLY")
            self.write_case(native_dir, native_dir, "0200-noatime", 0o200, True,
                            "native 0200 O_WRONLY|O_NOATIME")
            self.native_done = True

        backend_dir = os.path.join(fx.export, "write-only-probe-" + label)
        os.mkdir(backend_dir)
        mount_dir = os.path.join(fx.mnt, os.path.basename(backend_dir))

        permit_permission_error = not self.backend_read_override
        self.write_case(backend_dir, mount_dir, "0200-plain", 0o200, False,
                        label + " mounted 0200 O_WRONLY",
                        permitted_backend_read_failure=permit_permission_error)
        before, after, error = self.write_case(
            backend_dir, mount_dir, "0200-noatime", 0o200, True,
            label + " mounted 0200 O_WRONLY|O_NOATIME",
            permitted_backend_read_failure=permit_permission_error)
        if (error is not None and error.errno == errno.EACCES
                and not self.backend_read_override):
            check(after == before,
                  "%s mounted 0200: retained backend-read-authority limitation "
                  "left metadata unchanged" % label)
        elif after != before:
            print("NOTE: %s 0200 atime moved %d -> %d; the kernel/cache policy "
                  "performed a read. Timestamp behavior is tested directly by "
                  "the wire ReadFH control, not inferred from this cold write."
                  % (label, before, after), flush=True)

        before, after, error = self.write_case(
            backend_dir, mount_dir, "0600-noatime", 0o600, True,
            label + " mounted 0600 O_WRONLY|O_NOATIME")
        check(error is None and after == before,
              "%s mounted readable 0600 O_WRONLY|O_NOATIME partial write: "
              "old atime sentinel stayed exactly %d (observed %d; %s)"
              % (label, before, after, io_error(error)))

        before, after, error = self.write_case(
            backend_dir, mount_dir, "0600-plain", 0o600, False,
            label + " mounted readable 0600 O_WRONLY")
        print("NOTE: %s readable 0600 plain atime moved %d -> %d (%s); this "
              "does not assert whether the kernel requested a backend fill. "
              "The wire ReadFH arm separately checks the actual read path."
              % (label, before, after, io_error(error)), flush=True)


def exercise_server_read_handle(server_bin, fx, backend_read_override):
    """Read through visible O_WRONLY handles via the real v18 server RPC.

    A dedicated temporary no-auth server runs against a private export. This
    tests ReadFH itself, independently of whether a cold mounted write needed
    a backfill read. Every case checks a timestamp and all backend bytes.
    """
    export = os.path.join(fx.root, "wire-read-handle-export")
    os.mkdir(export)
    log_path = os.path.join(fx.log_root, "wire-read-handle-server.log")
    port = af.free_port()
    connection = None
    server = None
    errors = []

    def receive_exact(size):
        chunks = []
        while size:
            part = connection.recv(size)
            af.require(part != b"", "socket closed before receiving %d bytes" % size)
            chunks.append(part)
            size -= len(part)
        return b"".join(chunks)

    try:
        with open(log_path, "w") as log:
            server = subprocess.Popen(
                [server_bin, "--listen", "127.0.0.1:%d" % port,
                 "--export", export, "--insecure-no-auth"],
                stdout=log, stderr=subprocess.STDOUT,
                env=af.clean_child_env(), start_new_session=True)
            # Keep the fixture responsible for termination even if this probe
            # raises. Reap before removing this temporary export below.
            fx.case_processes.append(server)
        deadline = time.monotonic() + 10
        while True:
            if server.poll() is not None:
                raise AssertionError("wire server exited with %d; log %s" %
                                     (server.returncode, log_path))
            try:
                connection = socket.create_connection(
                    ("127.0.0.1", port), timeout=0.25)
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise AssertionError("wire server did not become ready: %s; log %s" %
                                         (error, log_path))
                time.sleep(0.05)
        connection.settimeout(10)
        connection.sendall(struct.pack(
            ">IHHQQI", 0x56424148, 18, 0,
            0xA1B2C3D4E5F60718, 0x1122334455667788, 0))
        af.require(len(receive_exact(8)) == 8,
                   "wire server closed during Hello")
        time.sleep(0.2)  # owner registration, as in the existing v18 fixtures

        def request(rid, opcode, payload):
            connection.sendall(struct.pack(
                ">IHHQiIII", 0x56424155, 18, opcode, rid, 0,
                len(payload), 0, 0) + payload)
            header = receive_exact(32)
            magic, version, answer_opcode, answer_rid, status, size, _uid, _gid = \
                struct.unpack(">IHHQiIII", header)
            af.require(magic == 0x56424155 and version == 18 and
                       answer_rid == rid and answer_opcode == opcode,
                       "wire RPC %d returned mismatched response metadata: %s" %
                       (rid, header.hex()))
            return status, receive_exact(size)

        def wire_string(text):
            path = os.fsencode(text)
            return struct.pack(">I", len(path)) + path

        if backend_read_override:
            print("NOTE privileged backend: all three ReadFH controls must succeed",
                  flush=True)
        cases = [
            ("readfh-plain", 0o600, False),
            ("readfh-noatime", 0o600, True),
            ("readfh-unreadable", 0o200, False),
        ]
        for serial, (name, mode, noatime) in enumerate(cases, 1):
            data = af.nonzero_pattern(901, 160 + serial)
            path = os.path.join(export, name)
            af.create_file(path, data, mode)
            os.utime(path, ns=(OLD_ATIME_NS, SENTINEL_MTIME_NS))
            before = os.stat(path)
            flags = os.O_WRONLY | (os.O_NOATIME if noatime else 0)
            status, handle_bytes = request(
                serial * 2 - 1, 12, wire_string("/" + name) +
                struct.pack(">i", flags))
            check(status == 0 and len(handle_bytes) == 8,
                  "wire Open %s succeeded (status=%d, handle-bytes=%d)" %
                  (name, status, len(handle_bytes)))
            af.require(status == 0 and len(handle_bytes) == 8,
                       "cannot issue ReadFH after Open failed for %s" % name)
            handle = struct.unpack(">Q", handle_bytes)[0]
            deny = mode == 0o200 and not backend_read_override
            status, content = request(
                serial * 2, 22, struct.pack(">QqI", handle, 100, 100))
            if deny:
                check(status == errno.EACCES and not content,
                      "wire ReadFH 0200 returned documented EACCES, not an "
                      "ordinary descriptor EBADF (status=%d, bytes=%d)" %
                      (status, len(content)))
            else:
                check(status == 0 and content == data[100:200],
                      "wire ReadFH %s returned the exact 100-byte backend "
                      "range (status=%d, bytes=%d)" %
                      (name, status, len(content)))
            after = os.stat(path)
            if deny or noatime:
                check(after.st_atime_ns == before.st_atime_ns,
                      "wire ReadFH %s left atime unchanged (%d -> %d)" %
                      (name, before.st_atime_ns, after.st_atime_ns))
            else:
                check(after.st_atime_ns > before.st_atime_ns,
                      "wire ReadFH %s performed a natural backend read and "
                      "updated atime (%d -> %d)" %
                      (name, before.st_atime_ns, after.st_atime_ns))
            os.chmod(path, 0o600)  # permit exact-content verification after 0200
            check(af.read_exact(path) == data,
                  "wire ReadFH %s did not alter any of the 901 backend bytes" %
                  name)
    except (AssertionError, OSError, struct.error) as error:
        check(False, "wire ReadFH control aborted: %s (log %s)" %
              (error, log_path))
    finally:
        if connection is not None:
            connection.close()
        fx.reap(server, "wire-read-handle-server", errors)
        check(not errors, "wire ReadFH fixture server reaped cleanly (%s)" %
              "; ".join(errors))
        if server in fx.case_processes and not errors:
            fx.case_processes.remove(server)
        shutil.rmtree(export, ignore_errors=True)


def exercise_default(server_bin, client_bin, probe):
    metrics = metrics_path("open-modes")
    fx = af.Fixture("open-modes", server_bin, client_bin)
    c = {}
    try:
        start_with_metrics(fx, metrics)
        mnt = fx.mnt
        page = 4096
        base = af.nonzero_pattern(page - 3, 11)

        # 1. alone
        p1 = os.path.join(mnt, "alone")
        af.create_file(p1, base)
        w = os.open(p1, os.O_WRONLY)
        os.pwrite(w, b"\x55" * 3, len(base))
        os.close(w)
        check(af.read_exact(p1) == base + b"\x55" * 3,
              "alone: write visible to a later open")

        if not old_kernel():
            print("NOTE: kernel %s invalidates direct writes; testing the direct-write arm"
                  % platform.release())

        # 2. reader first. Prime only after the writer opened: every open of
        # the inode drops its cached pages, so priming before that open would
        # let a direct writer pass vacuously (see --fast-write-only below).
        p2 = os.path.join(mnt, "reader-first")
        af.create_file(p2, base)
        r = os.open(p2, os.O_RDONLY)
        try:
            w = os.open(p2, os.O_WRONLY)
            try:
                af.prime_fd(r, base, "reader-first prime")
                os.pwrite(w, b"\x66" * 3, len(base))
            finally:
                os.close(w)
            got = af.read_all_fd(r)
            check(got == base + b"\x66" * 3,
                  "reader-first: primed reader sees the partial-page write "
                  "(mismatch %s)" % af.first_mismatch(base + b"\x66" * 3, got))
            check(map_shared(r, len(base)) == "ok",
                  "reader-first: reader stays page-cached (MAP_SHARED ok)")
        finally:
            os.close(r)

        # 3. writer first. MAP_SHARED on this same fd is the non-vacuous
        # discriminator against per-inode direct readers.
        p3 = os.path.join(mnt, "writer-first")
        af.create_file(p3, base)
        w = os.open(p3, os.O_WRONLY)
        r = os.open(p3, os.O_RDONLY)
        try:
            af.prime_fd(r, base, "writer-first prime")
            os.pwrite(w, b"\x77" * 3, len(base))
            got = af.read_all_fd(r)
            check(got == base + b"\x77" * 3,
                  "writer-first: reader sees each write at once")
            check(map_shared(r, len(got)) == "ok",
                  "writer-first: reader stays page-cached (MAP_SHARED ok)")
            check(map_private_reads(r, len(got), got[:64]),
                  "writer-first: MAP_PRIVATE reads the written data")
            os.close(w)
            w = -1
            check(map_shared(r, len(got)) == "ok",
                  "writer-first: same reader fd remains mmap-compatible after close")
        finally:
            if w >= 0:
                os.close(w)
            os.close(r)
        r = os.open(p3, os.O_RDONLY)
        try:
            check(map_shared(r, page) == "ok", "writer-first: a reopen maps MAP_SHARED")
        finally:
            os.close(r)

        # 4. O_WRONLY -> O_RDWR -> close the first fd -> O_RDONLY.
        p4 = os.path.join(mnt, "handoff")
        af.create_file(p4, base)
        a = os.open(p4, os.O_WRONLY)
        b = os.open(p4, os.O_RDWR)
        os.close(a)
        c_fd = os.open(p4, os.O_RDONLY)
        try:
            af.prime_fd(c_fd, base, "handoff prime")
            os.pwrite(b, b"\x88" * 3, len(base))
            got = af.read_all_fd(c_fd)
            check(got == base + b"\x88" * 3,
                  "handoff: reader sees the O_RDWR write "
                  "(mismatch %s)" % af.first_mismatch(base + b"\x88" * 3, got))
            check(map_shared(c_fd, len(got)) == "ok",
                  "handoff: readable opens remain page-cached")
        finally:
            os.close(b)
            os.close(c_fd)

        # 5. other inode
        p5a = os.path.join(mnt, "other-a")
        p5b = os.path.join(mnt, "other-b")
        af.create_file(p5a, base)
        af.create_file(p5b, base)
        w = os.open(p5a, os.O_WRONLY)
        r = os.open(p5b, os.O_RDONLY)
        try:
            af.prime_fd(r, base, "other-inode prime")
            os.pwrite(w, b"\x99" * 3, len(base))
            check(af.read_all_fd(r) == base,
                  "other inode: writer does not change another reader's data")
            check(map_shared(r, len(base)) == "ok",
                  "other inode: reader stays page-cached")
        finally:
            os.close(w)
            os.close(r)

        # 6. tail -f, both open orders; the follower is primed after both
        # opens for the same reason as case 2.
        for order in ("follower-first", "writer-first"):
            p6 = os.path.join(mnt, "tail-" + order)
            af.create_file(p6, base)
            if order == "follower-first":
                f = os.open(p6, os.O_RDONLY)
                w = os.open(p6, os.O_WRONLY | os.O_APPEND)
            else:
                w = os.open(p6, os.O_WRONLY | os.O_APPEND)
                f = os.open(p6, os.O_RDONLY)
            af.prime_fd(f, base, "tail prime")
            try:
                # Each poll's bytes are checked as delivered, like tail -f
                # prints them; a later refresh cannot mask a stale read.
                want = bytearray(base)
                seen = len(base)
                problem = None
                for i in range(64):
                    record = bytes([(i % 250) + 1]) * 97
                    af.write_full(w, record)
                    want += record
                    while seen < len(want):
                        piece = os.pread(f, 65536, seen)
                        if not piece:
                            break
                        expected = bytes(want[seen:seen + len(piece)])
                        if piece != expected:
                            problem = ("append %d: bytes at %d mismatch %s"
                                       % (i, seen, af.first_mismatch(expected, piece)))
                            break
                        seen += len(piece)
                    if problem is None and seen != len(want):
                        problem = "append %d: saw %d of %d bytes" % (i, seen, len(want))
                    if problem is not None:
                        break
                check(problem is None,
                      "tail -f (%s): follower read every append exactly as written (%s)"
                      % (order, problem or "64 appends"))
                check(map_shared(f, len(base)) == "ok",
                      "tail -f (%s): follower remains mmap-compatible" % order)
            finally:
                os.close(w)
                os.close(f)

        probe.run(fx, "default")
        exercise_server_read_handle(server_bin, fx, probe.backend_read_override)
    finally:
        fx.close()
        c = counters(metrics)
        fx.remove_root()
        if os.path.exists(metrics):
            os.unlink(metrics)
        os.rmdir(os.path.dirname(metrics))

    if old_kernel():
        check(c.get("client.fuse.direct_write_disabled_for_coherence", 0) == 1,
              "metrics: conservative cached-write mode selected at init")
        check(c.get("client.fuse.direct_write_per_inode", 0) == 0,
              "metrics: per-inode direct-write mode is not selected")
        check(c.get("client.fuse.direct_write_handles", 0) == 0,
              "metrics: default opened no direct write-only handles (%d)"
              % c.get("client.fuse.direct_write_handles", 0))
    else:
        check(c.get("client.fuse.direct_write_disabled_for_coherence", 0) == 0,
              "metrics: capable kernel does not select cached-write fallback")
        check(c.get("client.fuse.direct_write_per_inode", 0) == 0,
              "metrics: capable kernel does not select per-inode mode")
        check(c.get("client.fuse.direct_write_handles", 0) >= 1,
              "metrics: capable kernel retains direct write-only handles (%d)"
              % c.get("client.fuse.direct_write_handles", 0))


def exercise_explicit_cached(server_bin, client_bin, probe):
    fx = af.Fixture(
        "open-modes-explicit-cached", server_bin, client_bin,
        client_args=["--no-direct-write", "--no-direct-read",
                     "--metadata-cache-timeout", "0",
                     "--attr-timeout", "0", "--entry-timeout", "0"])
    try:
        fx.start_server()
        fx.start_clients()
        probe.run(fx, "explicit-cached")
    finally:
        fx.close()
        fx.remove_root()


def exercise_fast_write_only(server_bin, client_bin):
    metrics = metrics_path("open-modes-fast-write-only")
    fx = af.Fixture("open-modes-fast-write-only", server_bin, client_bin,
                    client_args=["--fast-write-only"])
    c = {}
    try:
        start_with_metrics(fx, metrics)
        p = os.path.join(fx.mnt, "unsafe")
        base = af.nonzero_pattern(4093, 11)
        tail = b"\x55" * 3
        af.create_file(p, base)
        r = os.open(p, os.O_RDONLY)
        w = os.open(p, os.O_WRONLY)
        try:
            af.prime_fd(r, base, "fast-write-only prime")
            check(map_shared(r, len(base)) == "ok",
                  "fast-write-only: control reader begins page-cached")
            os.pwrite(w, tail, len(base))
            got = af.read_all_fd(r)
            check(got != base + tail,
                  "fast-write-only: direct writer leaves the primed cached reader stale")
            check(af.read_exact(p) == base + tail,
                  "fast-write-only: fresh open proves the direct write reached the server")
        finally:
            os.close(w)
            os.close(r)
    finally:
        fx.close()
        c = counters(metrics)
        fx.remove_root()
        if os.path.exists(metrics):
            os.unlink(metrics)
        os.rmdir(os.path.dirname(metrics))

    check(c.get("client.fuse.direct_write_mixed_by_request", 0) == 1,
          "fast-write-only metrics: unsafe mixed mode selected at init")
    check(c.get("client.fuse.direct_write_disabled_for_coherence", 0) == 0,
          "fast-write-only metrics: conservative fallback is overridden")
    check(c.get("client.fuse.direct_write_handles", 0) >= 1,
          "fast-write-only metrics: direct write-only handles counted (%d)"
          % c.get("client.fuse.direct_write_handles", 0))


def main():
    server_bin, client_bin = sys.argv[1], sys.argv[2]
    probe = CachedWriteProbe()
    exercise_default(server_bin, client_bin, probe)
    exercise_explicit_cached(server_bin, client_bin, probe)
    if old_kernel():
        exercise_fast_write_only(server_bin, client_bin)
    else:
        print("SKIP: --fast-write-only stale-reader control requires a pre-6.6 kernel")

    if failures:
        print("FAIL: %d open-mode check(s)" % len(failures))
        return 1
    print("PASS: coherent cached-write open modes")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    if not os.path.exists("/dev/fuse"):
        print("SKIP: /dev/fuse unavailable", file=sys.stderr)
        sys.exit(77)
    sys.exit(main())
