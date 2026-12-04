#!/usr/bin/env python3
"""Hardlink read-after-write visibility regression.

Strict and opt-in buffered-append arms, same binaries, one mount per arm.
Every verdict comes from returned bytes, never from syscall success alone:
stale bytes, zero fill, or partial views fail in both arms.

The paused leg stops the SERVER (SIGSTOP, verified via waitpid(WUNTRACED));
buffered append must complete without it, strict must not, and one primed
alias read must either return the exact new bytes or block and return them
after the server resumes.
"""

import argparse
import ctypes
import errno
import mmap
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time

from append_fixture import (
    Call,
    Fixture,
    append_record,
    create_file,
    fail,
    make_linked_pair,
    nonzero_pattern,
    note,
    policy_fresh,
    policy_read_fd,
    prime_fd,
    read_all_fd,
    require,
    require_backend,
    require_exact_bytes,
    require_exact_fd,
    require_fresh,
    require_pair_identity,
    require_stat_size,
    read_exact,
    resume_server,
    stop_server,
    tail,
    write_full,
)

AT_FDCWD = -100
RENAME_EXCHANGE = 2
RENAMEAT2_X86_64 = 316


class GlobalTimeout(Exception):
    pass


# ------------------------------------------------------------------ arms ----

class Arm(object):
    def __init__(self, name, strict, client_args, want_true=None,
                 want_absent_true=None, want_value=None):
        self.name = name
        self.strict = strict
        self.client_args = client_args
        # Rendering-safe --dump-config assertions: explicitly-set values and
        # absent lines are asserted; false-flag rendering is not relied on.
        self.want_true = want_true or []
        self.want_absent_true = want_absent_true or []
        self.want_value = want_value or []
        self.block_window = 4.0


ARM_STRICT = Arm(
    "strict", True,
    ["--attr-timeout", "30", "--eof-trust-timeout", "30"],
    want_true=["direct-read", "direct-write"],
    want_absent_true=["buffered-append"],
    want_value=[("attr-timeout", "30"), ("eof-trust-timeout", "30")])
ARM_BUFFERED = Arm(
    "buffered", False,
    ["--attr-timeout", "30", "--eof-trust-timeout", "30",
     "--buffered-append"],
    want_true=["buffered-append", "direct-read", "direct-write"],
    want_value=[("attr-timeout", "30"), ("eof-trust-timeout", "30")])
ARM_WRITEBACK = Arm(
    "writeback", False,
    ["--no-direct-write", "--no-direct-read", "--kernel-writeback-cache",
     "--metadata-cache-timeout", "30",
     "--attr-timeout", "30", "--eof-trust-timeout", "30", "--buffered-append"],
    want_true=["buffered-append", "kernel-writeback-cache"],
    want_absent_true=["direct-write", "direct-read"],
    want_value=[("metadata-cache-timeout", "30"),
                ("attr-timeout", "30"),
                ("eof-trust-timeout", "30")])


def probe_client_mode(arm, client_bin):
    """Pin each arm to its intended effective mode via --dump-config."""
    args = [client_bin, "--dump-config", "--server", "127.0.0.1:1"]
    args += [value for value in arm.client_args if value != "--foreground"]
    try:
        proc = subprocess.run(args, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=15)
    except subprocess.TimeoutExpired:
        fail("arm %s: --dump-config probe timed out" % arm.name)
    if proc.returncode != 0:
        fail("arm %s: --dump-config probe failed rc=%d: %s"
             % (arm.name, proc.returncode,
                proc.stderr.decode("ascii", "replace").strip()[:300]))
    text = proc.stdout.decode("ascii", "replace")
    for key in arm.want_true:
        if not re.search(r"^%s=(true|1)\s*$" % re.escape(key), text, re.M):
            fail("arm %s: effective config %s=true missing from "
                 "--dump-config output" % (arm.name, key))
    for key in arm.want_absent_true:
        if re.search(r"^%s=(true|1)\s*$" % re.escape(key), text, re.M):
            fail("arm %s: effective config unexpectedly has %s=true"
                 % (arm.name, key))
    for key, value in arm.want_value:
        if not re.search(r"^%s=%s\s*$" % (re.escape(key), re.escape(value)),
                         text, re.M):
            fail("arm %s: effective config %s=%s missing from "
                 "--dump-config output" % (arm.name, key, value))


# ---------------------------------------------------------------- phases ----

def verify_flushed(arm, fixture, st, what):
    expected = st["expected"]
    require_exact_fd(st["b_fd"], expected, what + " via primed alias fd",
                     deadline=20.0)
    require_fresh(arm, st["b_path"], bytes(expected),
                  what + " via fresh alias open", deadline=20.0)
    require_fresh(arm, st["a_path"], bytes(expected),
                  what + " via fresh writer open", deadline=20.0)
    require_stat_size(st["b_path"], expected, what)
    require_stat_size(st["a_path"], expected, what)
    require_backend(fixture, st["a_path"], bytes(expected), what)


def phase_link_and_prime(arm, fixture, st):
    d1 = os.path.join(fixture.mnt, "d1")
    d2 = os.path.join(fixture.mnt, "d2")
    os.mkdir(d1)
    os.mkdir(d2)
    st["d1"] = d1
    st["d2"] = d2
    a_path = os.path.join(d1, "base")
    content0 = nonzero_pattern(65659, 11)
    create_file(a_path, content0)
    require_backend(fixture, a_path, content0, "creation durability")
    b_path = os.path.join(d2, "link")
    os.link(a_path, b_path)
    require_pair_identity(a_path, b_path, "initial hardlink")
    a_fd = os.open(a_path, os.O_RDWR)
    b_fd = os.open(b_path, os.O_RDWR)
    prime_fd(b_fd, content0, "primed alias fd")
    st["a_path"] = a_path
    st["b_path"] = b_path
    st["a_fd"] = a_fd
    st["b_fd"] = b_fd
    st["expected"] = bytearray(content0)
    require_fresh(arm, b_path, content0,
                  "primed hardlink read via ordinary open", deadline=15.0)


def phase_overwrite_at_return(arm, fixture, st):
    expected = st["expected"]
    content1 = nonzero_pattern(len(expected), 29)
    os.pwrite(st["a_fd"], content1, 0)
    expected[:] = content1
    what = "same-size overwrite at write-return"
    require_exact_fd(st["b_fd"], expected, what + " via primed alias fd")
    require_fresh(arm, st["b_path"], expected, what + " via fresh alias open")
    require_fresh(arm, st["a_path"], expected, what + " via fresh writer open")
    require_stat_size(st["b_path"], expected, what)
    require_stat_size(st["a_path"], expected, what)
    os.fsync(st["a_fd"])
    verify_flushed(arm, fixture, st, "same-size overwrite after flush")


def phase_partial_page_positional(arm, fixture, st):
    # 4093 -> +17 crosses the page boundary; 4093 -> +3 stays in the same
    # page. Both tails are nonzero so a size-only update serving cached
    # zero or stale bytes fails the byte compare.
    for name, tail_len, seed in (("part-cross", 17, 103),
                                 ("part-same", 3, 109)):
        base = nonzero_pattern(4093, 101 + (seed % 7))
        tail_bytes = nonzero_pattern(tail_len, seed)
        p1, p2 = make_linked_pair(st["d1"], st["d2"], name, base)
        w_fd = os.open(p1, os.O_RDWR)
        alias_fd = os.open(p2, os.O_RDWR)
        try:
            prime_fd(alias_fd, base, "primed alias fd for %s" % name)
            os.pwrite(w_fd, tail_bytes, len(base))
            whole = base + tail_bytes
            what = "partial-page append (%d -> +%d)" % (len(base), tail_len)
            require_exact_fd(alias_fd, whole,
                             "%s at write-return via primed alias fd" % what)
            require_fresh(arm, p2, whole,
                          "%s at write-return via fresh alias open" % what)
            require_fresh(arm, p1, whole,
                          "%s at write-return via fresh writer open" % what)
            require_stat_size(p2, whole, what)
            require_stat_size(p1, whole, what)
            os.fsync(w_fd)
            require_exact_fd(alias_fd, whole, "%s after flush via primed "
                             "alias fd" % what, deadline=20.0)
            require_fresh(arm, p2, whole, "%s after flush via fresh alias "
                          "open" % what, deadline=20.0)
            require_fresh(arm, p1, whole, "%s after flush via fresh writer "
                          "open" % what, deadline=20.0)
            require_backend(fixture, p1, whole, what + " backend durability")
        finally:
            os.close(w_fd)
            os.close(alias_fd)


def _kernel_invalidates_direct_writes():
    """Linux 6.6 drops cached pages on every FOPEN_DIRECT_IO write (and
    added DIRECT_IO_ALLOW_MMAP with it); older kernels never do. Release
    parsing is a heuristic: a vendor backport would make this conservative
    (the phase then simply asserts full visibility)."""
    match = re.match(r"(\d+)\.(\d+)", platform.release())
    return match is not None and \
        (int(match.group(1)), int(match.group(2))) >= (6, 6)


def phase_partial_page_append(arm, fixture, st):
    # Same-page small append through an O_APPEND handle: strict must show
    # exact bytes at write-return; buffered may block but never go stale.
    base = nonzero_pattern(4093, 113)
    tail_bytes = nonzero_pattern(3, 127)
    p1, p2 = make_linked_pair(st["d1"], st["d2"], "part-append", base)
    alias_fd = os.open(p2, os.O_RDWR)
    w_fd = os.open(p1, os.O_WRONLY | os.O_APPEND)
    try:
        prime_fd(alias_fd, base, "primed alias fd for part-append")
        os.write(w_fd, tail_bytes)
        whole = base + tail_bytes
        what = "same-page O_APPEND append"
        if not arm.strict and arm.name == "writeback" and \
                not _kernel_invalidates_direct_writes():
            # Negotiated writeback keeps writable append handles direct for
            # cross-mount EOF safety; before Linux 6.6 the kernel leaves the
            # reader's cached partial page stale. Known gap (docs/posix.md):
            # only the size and the server copy are asserted here.
            note("%s: kernel %s keeps cached pages across direct writes; "
                 "page-cache visibility is a documented known gap in "
                 "writeback mode" % (what, platform.release()))
            os.fsync(w_fd)
            require_stat_size(p2, whole, what)
            require_stat_size(p1, whole, what)
            require_backend(fixture, p1, whole, what + " backend durability")
            return
        outcome = policy_read_fd(arm, alias_fd, whole,
                                 what + " at write-return via primed alias "
                                 "fd")
        if outcome == "exact":
            policy_fresh(arm, p2, whole, what + " at write-return via fresh "
                         "alias open")
            policy_fresh(arm, p1, whole, what + " at write-return via fresh "
                         "writer open")
        os.fsync(w_fd)
        require_exact_fd(alias_fd, whole, what + " after flush via primed "
                         "alias fd", deadline=20.0)
        require_fresh(arm, p2, whole, what + " after flush via fresh alias "
                      "open", deadline=20.0)
        require_fresh(arm, p1, whole, what + " after flush via fresh writer "
                      "open", deadline=20.0)
        require_stat_size(p2, whole, what)
        require_stat_size(p1, whole, what)
        require_backend(fixture, p1, whole, what + " backend durability")
    finally:
        os.close(w_fd)
        os.close(alias_fd)


def phase_hole_growth(arm, fixture, st):
    expected = st["expected"]
    hole_gap = 5000
    payload = nonzero_pattern(3000, 47)
    offset = len(expected) + hole_gap
    os.pwrite(st["a_fd"], payload, offset)
    grown = bytes(expected) + b"\x00" * hole_gap + payload
    expected[:] = grown
    what = "EOF growth through a hole from a partial page"
    require_exact_fd(st["b_fd"], grown,
                     what + " at write-return via primed alias fd")
    require_fresh(arm, st["b_path"], grown,
                  what + " at write-return via fresh alias open")
    require_fresh(arm, st["a_path"], grown,
                  what + " at write-return via fresh writer open")
    require_stat_size(st["b_path"], grown, what)
    require_stat_size(st["a_path"], grown, what)
    os.fsync(st["a_fd"])
    verify_flushed(arm, fixture, st, what + " after flush")


def phase_map_coherence(arm, fixture, st):
    expected = st["expected"]
    map_fd = os.open(st["b_path"], os.O_RDWR)
    mapping = mmap.mmap(map_fd, len(expected), access=mmap.ACCESS_READ)
    try:
        require_exact_bytes(bytes(expected), bytes(mapping),
                            "primed MAP_SHARED before the external write")
        offset = 20000
        change = nonzero_pattern(1000, 53)
        os.pwrite(st["a_fd"], change, offset)
        expected[offset:offset + len(change)] = change
        # A mapping created before the write must observe the positional
        # write through the other name at write-return, both arms: a shared
        # node size alone would expose cached stale bytes without a refill.
        require_exact_bytes(bytes(expected), bytes(mapping),
                            "primed MAP_SHARED at write-return")
        os.fsync(st["a_fd"])
        require_exact_bytes(bytes(expected), bytes(mapping),
                            "primed MAP_SHARED after flush")
        verify_flushed(arm, fixture, st, "map coherence after flush")
    finally:
        mapping.close()
        os.close(map_fd)


def phase_dirty_map_vs_writes(arm, fixture, st):
    base = nonzero_pattern(16384, 137)
    dirty = nonzero_pattern(4096, 139)
    wpat = nonzero_pattern(4096, 149)
    p1, p2 = make_linked_pair(st["d2"], st["d1"], "mapdirty", base)
    w_fd = os.open(p1, os.O_RDWR)
    m_fd = os.open(p2, os.O_RDWR)
    mapping = mmap.mmap(m_fd, len(base), access=mmap.ACCESS_WRITE)
    try:
        mapping[0:4096] = dirty
        os.pwrite(w_fd, wpat, 8192)
        # Disjoint ranges: no ordering between the dirty map and the fd
        # write is asserted; both must persist once flushed.
        mapping.flush()
        os.fsync(w_fd)
        expected = bytearray(base)
        expected[0:4096] = dirty
        expected[8192:12288] = wpat
        require_exact_bytes(bytes(expected), bytes(mapping),
                            "dirty existing MAP_SHARED vs writes after "
                            "msync+fsync")
        require_fresh(arm, p1, bytes(expected),
                      "dirty map leg via fresh writer open", deadline=20.0)
        require_fresh(arm, p2, bytes(expected),
                      "dirty map leg via fresh alias open", deadline=20.0)
        require_stat_size(p1, expected, "dirty map leg")
        require_backend(fixture, p1, bytes(expected),
                        "dirty map leg backend durability")
    finally:
        mapping.close()
        os.close(m_fd)
        os.close(w_fd)


def phase_paused_append(arm, fixture, st):
    # The base ends on a page boundary so every unread buffered suffix byte
    # is nonzero: a size-only update would expose whole pages of zeros.
    base = nonzero_pattern(8192, 131)
    p1, p2 = make_linked_pair(st["d2"], st["d1"], "paused", base)
    alias_fd = os.open(p2, os.O_RDWR)
    w_fd = os.open(p1, os.O_WRONLY | os.O_APPEND)
    try:
        prime_fd(alias_fd, base, "primed alias fd before paused appends")
        records = [append_record(index, 16384) for index in range(1, 12)]
        expected = bytearray(base)
        for record in records:
            expected.extend(record)

        def _append_all():
            for record in records:
                os.write(w_fd, record)

        # Pause the SERVER, not the writer application: buffered append
        # must complete without it; strict must not acknowledge early.
        stop_server(fixture.server_pid)
        try:
            writer = Call(_append_all)
            writer.start()
            if arm.strict:
                writer.require_blocked(
                    2.0, "strict append while the server is paused")
                resume_server(fixture.server_pid)
                writer.finish(45.0, "strict append across server resume")
                # The alias read starts only after the writes returned:
                # it must then observe the full appended content.
                reader = Call(read_all_fd, alias_fd)
                reader.start()
            else:
                # Buffered appends usually return while the server is
                # paused, but any other access to this mount (a security
                # scanner stat-ing /dev/shm, say) settles deferred writes
                # and legitimately holds the writer until the server
                # answers. Returning is therefore not required. The alias
                # read starts only after every write returned, so it must
                # see all of them (waiting for the server if needed).
                if writer.done.wait(15.0):
                    writer.finish(1.0, "buffered append staged while the "
                                       "server is paused")
                    reader = Call(read_all_fd, alias_fd)
                    reader.start()
                    time.sleep(2.0)
                    resume_server(fixture.server_pid)
                else:
                    note("buffered append held by deferred-write settlement "
                         "while the server is paused (accepted backpressure)")
                    resume_server(fixture.server_pid)
                    writer.finish(45.0, "held buffered append across server "
                                        "resume")
                    reader = Call(read_all_fd, alias_fd)
                    reader.start()
            data = reader.finish(45.0, "primed alias read of the paused "
                                       "appends")
            require_exact_bytes(bytes(expected), data,
                                "alias read after append visibility")
            os.fsync(w_fd)
            what = "SIGSTOP-paused append"
            require_exact_fd(alias_fd, expected,
                             what + " after flush via primed alias fd",
                             deadline=20.0)
            require_fresh(arm, p1, bytes(expected),
                          what + " after flush via fresh writer open",
                          deadline=20.0)
            require_fresh(arm, p2, bytes(expected),
                          what + " after flush via fresh alias open",
                          deadline=20.0)
            require_stat_size(p1, expected, what)
            require_stat_size(p2, expected, what)
            require_backend(fixture, p1, bytes(expected),
                            what + " backend durability")
        finally:
            # Every exit path must resume the server; a phase failure must
            # never leave it stopped for the remaining phases.
            resume_server(fixture.server_pid)
    finally:
        os.close(alias_fd)
        os.close(w_fd)


def phase_same_inode_rename(arm, fixture, st):
    # POSIX: rename(a, b) where both names are hardlinks of one inode is a
    # successful no-op. Both names must survive with correct bytes, and the
    # survivor must keep renaming correctly after the canonical path goes.
    content = nonzero_pattern(5000, 151)
    p1, p2 = make_linked_pair(st["d1"], st["d2"], "same", content)
    os.rename(p1, p2)
    if not os.path.exists(p1) or not os.path.exists(p2):
        fail("same-inode rename(a, b) dropped one of the names")
    require_pair_identity(p1, p2, "same-inode rename no-op")
    require_fresh(arm, p1, content, "same-inode rename: name a after no-op")
    require_fresh(arm, p2, content, "same-inode rename: name b after no-op")
    os.unlink(p1)
    if not os.path.exists(p2):
        fail("removing the canonical path lost the survivor name")
    require_fresh(arm, p2, content,
                  "same-inode rename: survivor after canonical path removed")
    p3 = os.path.join(st["d1"], "same-c")
    os.rename(p2, p3)
    if os.path.exists(p2):
        fail("renaming the survivor left its old name in place")
    require_fresh(arm, p3, content,
                  "same-inode rename: renamed survivor target content")


def phase_lifecycle_rename_unlink(arm, fixture, st):
    expected = st["expected"]
    d1r = st["d1"] + "r"
    os.rename(st["d1"], d1r)
    st["d1"] = d1r
    st["a_path"] = os.path.join(d1r, "base")
    what = "directory rename"
    require_exact_fd(st["a_fd"], expected, what + " kept the writer fd exact")
    require_exact_fd(st["b_fd"], expected, what + " kept the alias fd exact")
    require_fresh(arm, st["b_path"], expected, what + ": alias name readback")
    os.rename(st["a_path"], os.path.join(d1r, "base2"))
    st["a_path"] = os.path.join(d1r, "base2")
    require_pair_identity(st["a_path"], st["b_path"], "after file rename")
    require_fresh(arm, st["b_path"], expected,
                  "file rename: alias name readback")
    # Unlink the alias name: survivor name and both open fds stay intact.
    os.unlink(st["b_path"])
    st["b_path"] = None
    nlink = os.lstat(st["a_path"]).st_nlink
    if nlink != 1:
        fail("unlink left nlink %d on the survivor" % nlink)
    require_exact_fd(st["b_fd"], expected,
                     "fd whose name was unlinked stays exact")
    require_fresh(arm, st["a_path"], expected,
                  "survivor name readback after unlink")
    # Write through the fd whose name was removed; the survivor name and
    # the other fd must observe it at write-return.
    late = nonzero_pattern(512, 61)
    os.pwrite(st["b_fd"], late, 1000)
    expected[1000:1000 + len(late)] = late
    require_exact_fd(st["a_fd"], expected,
                     "fd-only write at write-return via survivor inode fd")
    require_fresh(arm, st["a_path"], bytes(expected),
                  "fd-only write at write-return via survivor name")
    os.fsync(st["b_fd"])
    survivor_only = dict(st)
    survivor_only["b_path"] = st["a_path"]
    survivor_only["b_fd"] = st["a_fd"]
    verify_flushed(arm, fixture, survivor_only, "fd-only write after flush")


def phase_unrelated_inode(arm, fixture, st):
    expected = bytes(st["expected"])
    os.unlink(st["a_path"])
    new_a = nonzero_pattern(1000, 179)
    fd = os.open(st["a_path"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        write_full(fd, new_a)
        os.fsync(fd)
    finally:
        os.close(fd)
    what = "unrelated inode over removed name"
    require_fresh(arm, st["a_path"], new_a,
                  what + ": recreated writer name shows only new bytes")
    # Open descriptors keep their own inode: per-handle affinity preserved.
    require_exact_fd(st["a_fd"], expected,
                     what + ": old writer fd kept its own bytes")
    require_exact_fd(st["b_fd"], expected,
                     what + ": old alias fd kept its own bytes")
    # The alias name was removed earlier too; recreate it as an unrelated
    # object. Inode-number reuse is permitted; content and fd affinity are
    # the consumer-visible separation checked here.
    b_new = os.path.join(st["d2"], "link")
    new_b = nonzero_pattern(700, 181)
    fd = os.open(b_new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, new_b)
        os.fsync(fd)
    finally:
        os.close(fd)
    require_fresh(arm, b_new, new_b,
                  what + ": recreated alias name shows only new bytes")
    require_exact_fd(st["a_fd"], expected,
                     what + ": old writer fd unaffected by the alias name")
    os.close(st["a_fd"])
    os.close(st["b_fd"])
    st["a_fd"] = None
    st["b_fd"] = None


def _renameat2_exchange(first, second):
    """RENAME_EXCHANGE; returns False when the platform or FUSE refuses."""
    libc = ctypes.CDLL(None, use_errno=True)
    encoded_first = first.encode("ascii")
    encoded_second = second.encode("ascii")
    entry = getattr(libc, "renameat2", None)
    if entry is not None:
        entry.restype = ctypes.c_int
        entry.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                          ctypes.c_char_p, ctypes.c_uint]
        result = entry(AT_FDCWD, encoded_first, AT_FDCWD, encoded_second,
                       RENAME_EXCHANGE)
    elif platform.machine() == "x86_64":
        libc.syscall.restype = ctypes.c_long
        result = libc.syscall(RENAMEAT2_X86_64, AT_FDCWD, encoded_first,
                              AT_FDCWD, encoded_second, RENAME_EXCHANGE)
    else:
        return False
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP,
                errno.EOPNOTSUPP, errno.EPERM):
        return False
    fail("renameat2 RENAME_EXCHANGE failed: %s" % os.strerror(code))


def phase_replacement_and_exchange(arm, fixture, st):
    d1 = st["d1"]
    cx = nonzero_pattern(3000, 157)
    cy = nonzero_pattern(3000, 163)
    x_path = os.path.join(d1, "x")
    y_path = os.path.join(d1, "y")
    create_file(x_path, cx)
    create_file(y_path, cy)
    fd_y = os.open(y_path, os.O_RDWR)
    try:
        prime_fd(fd_y, cy, "primed fd on the rename target")
        os.rename(x_path, y_path)
        if os.path.exists(x_path):
            fail("replacement rename left the source name present")
        what = "replacement rename"
        require_fresh(arm, y_path, cx,
                      what + ": target name shows the source bytes")
        require_exact_fd(fd_y, cy,
                         what + ": fd opened before the rename kept its "
                         "inode")
    finally:
        os.close(fd_y)
    ce = nonzero_pattern(2048, 167)
    cf = nonzero_pattern(2048, 173)
    e_path = os.path.join(d1, "e")
    f_path = os.path.join(d1, "f")
    create_file(e_path, ce)
    create_file(f_path, cf)
    fd_e = os.open(e_path, os.O_RDWR)
    fd_f = os.open(f_path, os.O_RDWR)
    try:
        if not _renameat2_exchange(e_path, f_path):
            note("renameat2 RENAME_EXCHANGE unavailable on this kernel or "
                 "FUSE; the exchange leg is skipped")
            return
        what = "rename exchange"
        require_fresh(arm, e_path, cf,
                      what + ": name e shows the former f bytes")
        require_fresh(arm, f_path, ce,
                      what + ": name f shows the former e bytes")
        require_exact_fd(fd_e, ce,
                         what + ": fd on e kept its inode across the exchange")
        require_exact_fd(fd_f, cf,
                         what + ": fd on f kept its inode across the exchange")
    finally:
        os.close(fd_e)
        os.close(fd_f)


def _small_timeout_args(arm):
    """Arm flags with every cache-timeout pair replaced by 1s attr/entry."""
    args = []
    skip = False
    for flag in arm.client_args:
        if skip:
            skip = False
            continue
        if flag in ("--attr-timeout", "--eof-trust-timeout",
                    "--entry-timeout", "--metadata-cache-timeout"):
            skip = True
            continue
        args.append(flag)
    return args + ["--attr-timeout", "1", "--entry-timeout", "1"]


def _backend_user_xattr_supported(export):
    probe = os.path.join(export, ".xattr-support-probe")
    fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        os.setxattr(probe, "user.support", b"1")
        return True
    except OSError as error:
        require(error.errno == errno.EOPNOTSUPP,
                "backend user-xattr probe: unexpected errno %r" % (error,))
        return False
    finally:
        os.unlink(probe)


def phase_out_of_band_canonical_loss(arm, fixture, st):
    # Out-of-band canonical loss: the backend export is renamed under the
    # mount while a primed alias reader holds the old object. The mount
    # must keep serving the surviving object through its remaining name
    # and expose a new object created at the lost name; per-handle and
    # per-object affinity must never leak between the two.
    inner = Fixture("oob-" + arm.name, st["server_bin"], st["client_bin"],
                    mounts=1, client_args=_small_timeout_args(arm))
    ACTIVE_FIXTURES.append(inner)
    try:
        inner.start_server()
        inner.start_clients()
        a_path = os.path.join(inner.mnt, "a")
        b_path = os.path.join(inner.mnt, "b")
        content = nonzero_pattern(3000, 191)
        create_file(a_path, content)
        os.link(a_path, b_path)
        old_ino = os.lstat(a_path).st_ino
        b_fd = os.open(b_path, os.O_RDWR)
        try:
            prime_fd(b_fd, content, "primed alias reader on B")
            export_a = inner.backend_path(a_path)
            export_c = os.path.join(inner.export, "c")
            os.rename(export_a, export_c)
            time.sleep(1.5)
            stat_b = os.stat(b_path)
            require(stat_b.st_size == len(content),
                    "stat(B) after out-of-band rename: size %d, expected %d"
                    % (stat_b.st_size, len(content)))
            require(stat_b.st_ino == old_ino,
                    "stat(B) after out-of-band rename: ino %d, expected %d"
                    % (stat_b.st_ino, old_ino))
            require_exact_bytes(content, read_exact(b_path),
                                "open(B) read after out-of-band rename")
            patch = nonzero_pattern(512, 193)
            os.pwrite(b_fd, patch, 100)
            expected = bytearray(content)
            expected[100:100 + len(patch)] = patch
            require_exact_fd(b_fd, expected,
                             "write via B read back via B", deadline=20.0)
            # Positional writes are writeback-cached on the writeback arm;
            # drain before asserting backend durability.
            os.fsync(b_fd)
            require_exact_bytes(bytes(expected), read_exact(export_c),
                                "backend C bytes after write via B")
            # A different object appears at the lost name.
            fresh = nonzero_pattern(700, 197)
            fd = os.open(export_a, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
            try:
                write_full(fd, fresh)
                os.fsync(fd)
            finally:
                os.close(fd)
            time.sleep(1.5)
            stat_a = os.stat(a_path)
            require(stat_a.st_size == len(fresh),
                    "stat(A) after backend recreate: size %d, expected %d"
                    % (stat_a.st_size, len(fresh)))
            # Operations via B must touch only the surviving object. The
            # xattr leg needs backend user-xattr support (tmpfs gained it in
            # Linux 6.6); probe a separate backend file so the probe never
            # pre-populates the objects under test.
            xattr_supported = _backend_user_xattr_supported(inner.export)
            os.chmod(b_path, 0o640)
            if xattr_supported:
                os.setxattr(b_path, "user.oobprobe", b"1")
            else:
                try:
                    os.setxattr(b_path, "user.oobprobe", b"1")
                    fail("setxattr via B succeeded although the backend "
                         "rejects user xattrs")
                except OSError as error:
                    require(error.errno == errno.EOPNOTSUPP,
                            "setxattr via B on a backend without user "
                            "xattrs: unexpected errno %r" % (error,))
                note("backend export has no user-xattr support; xattr "
                     "routing via B verified only as EOPNOTSUPP")
            tail = nonzero_pattern(256, 199)
            w_fd = os.open(b_path, os.O_WRONLY | os.O_APPEND)
            try:
                write_full(w_fd, tail)
                os.fsync(w_fd)
            finally:
                os.close(w_fd)
            expected_c = bytes(expected) + tail
            require_exact_bytes(expected_c, read_exact(export_c),
                                "backend C after chmod/setxattr/append via B")
            require_exact_bytes(fresh, read_exact(export_a),
                                "backend A untouched by operations via B")
            mode_a = os.stat(export_a).st_mode & 0o777
            require(mode_a == 0o600,
                    "backend A mode changed by chmod via B: 0o%03o" % mode_a)
            mode_c = os.stat(export_c).st_mode & 0o777
            require(mode_c == 0o640,
                    "backend C mode after chmod via B: 0o%03o" % mode_c)
            if xattr_supported:
                require(os.getxattr(export_c, "user.oobprobe") == b"1",
                        "backend C missing the xattr set via B")
                try:
                    os.getxattr(export_a, "user.oobprobe")
                    fail("backend A gained the xattr set via B")
                except OSError as error:
                    require(error.errno == errno.ENODATA,
                            "backend A xattr probe: unexpected errno %r"
                            % (error,))
        finally:
            os.close(b_fd)
    finally:
        try:
            inner.close()
        except RuntimeError as error:
            fail("out-of-band fixture cleanup failed: %s" % error)
    inner.remove_root()
    ACTIVE_FIXTURES.remove(inner)


def phase_fresh_mount_unstated_alias(arm, fixture, st):
    # Two names created on the backend before the mount, then opened by
    # path with no stat in between: one name read-only (primes its page
    # cache), the other write-only. The first LOOKUP of each name must bind
    # both to one node, so a positioned write through one name is visible
    # through a primed fd of the other. Before lookups armed fresh nodes'
    # identity, the second name got its own kernel inode and returned stale
    # bytes here.
    inner = Fixture("unstated-" + arm.name, st["server_bin"], st["client_bin"],
                    mounts=1, client_args=arm.client_args)
    ACTIVE_FIXTURES.append(inner)
    try:
        content = nonzero_pattern(8192, 197)
        with open(os.path.join(inner.export, "a"), "wb") as stream:
            stream.write(content)
        os.link(os.path.join(inner.export, "a"), os.path.join(inner.export, "b"))
        inner.start_server()
        inner.start_clients()
        reader = os.open(os.path.join(inner.mnt, "b"), os.O_RDONLY)
        try:
            prime_fd(reader, content, "primed unstated alias reader on B")
            patch = nonzero_pattern(100, 199)
            writer = os.open(os.path.join(inner.mnt, "a"), os.O_WRONLY)
            try:
                os.pwrite(writer, patch, 100)
            finally:
                os.close(writer)
            expected = bytearray(content)
            expected[100:200] = patch
            require_exact_fd(reader, expected,
                             "positioned write via A seen by primed fd on B")
        finally:
            os.close(reader)
    finally:
        try:
            inner.close()
        except RuntimeError as error:
            fail("unstated-alias fixture cleanup failed: %s" % error)
    inner.remove_root()
    ACTIVE_FIXTURES.remove(inner)


PHASES = [
    (phase_link_and_prime,
     "primed hardlink read via ordinary open"),
    (phase_overwrite_at_return,
     "same-size overwrite exact at write-return and after flush"),
    (phase_partial_page_positional,
     "partial-page EOF appends (crossing and same-page, positional)"),
    (phase_partial_page_append,
     "same-page O_APPEND append"),
    (phase_hole_growth,
     "EOF growth through a hole from a partial page"),
    (phase_map_coherence,
     "primed MAP_SHARED observes writes through the other name"),
    (phase_dirty_map_vs_writes,
     "dirty existing MAP_SHARED vs writes over disjoint ranges"),
    (phase_paused_append,
     "server-paused appends and the primed alias visibility barrier"),
    (phase_same_inode_rename,
     "same-inode rename(a, b) no-op and survivor rename"),
    (phase_lifecycle_rename_unlink,
     "directory/file rename, unlink survivor, fd-only write"),
    (phase_unrelated_inode,
     "unrelated inode over removed names"),
    (phase_replacement_and_exchange,
     "replacement rename and renameat2 exchange"),
    (phase_out_of_band_canonical_loss,
     "out-of-band canonical loss (backend rename under the mount)"),
    (phase_fresh_mount_unstated_alias,
     "fresh-mount alias opened by path with no stat"),
]


# --------------------------------------------------------------- fixture ----

ACTIVE_FIXTURES = []


def _close_st_fds(st):
    for key in ("a_fd", "b_fd", "m_fd", "map_fd"):
        fd = st.get(key)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            st[key] = None


def run_arm(arm, server_bin, client_bin):
    probe_client_mode(arm, client_bin)
    print("arm %s: client args %s" % (arm.name, " ".join(arm.client_args)),
          flush=True)
    fixture = Fixture(arm.name, server_bin, client_bin, mounts=1,
                      client_args=arm.client_args)
    ACTIVE_FIXTURES.append(fixture)
    st = {"server_bin": server_bin, "client_bin": client_bin}
    phases_ok = False
    try:
        fixture.start_server()
        fixture.start_clients()
        for phase, title in PHASES:
            try:
                phase(arm, fixture, st)
            except (AssertionError, OSError) as error:
                raise AssertionError("[%s] %s: %s" % (arm.name, title, error))
            print("PASS [%s] %s" % (arm.name, title), flush=True)
        phases_ok = True
    finally:
        _close_st_fds(st)
        try:
            fixture.close()
        except RuntimeError as error:
            print("ERROR arm %s: %s" % (arm.name, error), flush=True)
            if phases_ok:
                raise AssertionError("arm %s: fixture cleanup failed: %s"
                                     % (arm.name, error))
    client = fixture.clients[0]
    if client.returncode != 0:
        fail("arm %s: client exited with status %s\nlast log lines:\n%s"
             % (arm.name, client.returncode,
                tail(os.path.join(fixture.log_root, "client-0.log"))))


# ------------------------------------------------------------------ main ----

def _default_bin(name):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "build", name)


def _global_alarm(signum, frame):
    raise GlobalTimeout("global watchdog elapsed")


def _terminate(signum, frame):
    raise SystemExit(128 + signum)


def _preflight(server_bin, client_bin):
    problems = []
    if not os.path.exists("/dev/fuse"):
        problems.append("/dev/fuse is unavailable")
    if not (shutil.which("fusermount3") or shutil.which("fusermount")):
        problems.append("neither fusermount3 nor fusermount is available")
    if not (os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)):
        problems.append("/dev/shm is not present or not writable")
    for role, path in (("server", server_bin), ("client", client_bin)):
        if not os.access(path, os.X_OK):
            problems.append("%s binary %s is missing or not executable"
                            % (role, path))
    if problems:
        for problem in problems:
            print("SKIP: %s" % problem, flush=True)
        sys.exit(77)


def main():
    parser = argparse.ArgumentParser(
        description="Hardlink read-after-write visibility regression "
                    "(strict and buffered arms, one mount each).")
    parser.add_argument("--server", default=os.environ.get("VBAURFS_SERVER")
                        or _default_bin("vbaurfs-server"))
    parser.add_argument("--client", default=os.environ.get("VBAURFS_CLIENT")
                        or _default_bin("vbaurfs-client"))
    parser.add_argument("--only", choices=("strict", "buffered", "writeback"),
                        default=None, help="run a single arm")
    parser.add_argument("--timeout", type=int,
                        default=int(os.environ.get("VBAURFS_HLVIS_TIMEOUT",
                                                   "300")),
                        help="global watchdog seconds (default 300)")
    parser.add_argument("--keep", action="store_true",
                        help="keep logs and the /dev/shm fixture on pass")
    args = parser.parse_args()
    _preflight(args.server, args.client)

    # writeback is opt-in: it needs negotiated kernel writeback and is not
    # part of the default gate, but --only writeback must really run it.
    arms = [ARM_STRICT, ARM_BUFFERED]
    if args.only:
        arms = [arm for arm in (ARM_STRICT, ARM_BUFFERED, ARM_WRITEBACK)
                if arm.name == args.only]
    if not arms:
        print("FAIL: no arm selected", flush=True)
        sys.exit(1)

    signal.signal(signal.SIGALRM, _global_alarm)
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    signal.alarm(max(60, args.timeout))

    rc = 0
    try:
        for arm in arms:
            run_arm(arm, args.server, args.client)
        print("PASS: hardlink visibility regression (%s)"
              % "+".join(arm.name for arm in arms), flush=True)
    except GlobalTimeout as error:
        print("FAIL: %s" % error, flush=True)
        rc = 1
    except AssertionError as error:
        print("FAIL: %s" % error, flush=True)
        rc = 1
    except SystemExit:
        rc = 1
    finally:
        signal.alarm(0)
        for fixture in list(ACTIVE_FIXTURES):
            try:
                fixture.close()
            except Exception as error:  # cleanup must not mask the verdict
                print("cleanup error: %s" % error, flush=True)
        if rc == 0 and not args.keep:
            for fixture in ACTIVE_FIXTURES:
                fixture.remove_root()
        else:
            for fixture in ACTIVE_FIXTURES:
                print("artifacts kept: logs %s fixture %s"
                      % (fixture.log_root, fixture.root), flush=True)
    sys.exit(rc)


if __name__ == "__main__":
    main()
