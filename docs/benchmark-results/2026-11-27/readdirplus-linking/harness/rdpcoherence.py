#!/usr/bin/env python3
"""READDIRPLUS delivery-linking coherence probe (loopback, one mount).

Linked readdirplus records must never leave the kernel with stale
attributes or wrong inode sharing.
argv: tools_dir server client"""
import ctypes
import os
import stat
import struct
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

_libc = ctypes.CDLL(None, use_errno=True)
_SYS_GETDENTS64 = 217  # x86_64


def getdents_names(fd, size):
    """One getdents64 call with a size-byte buffer; returns the names."""
    buf = ctypes.create_string_buffer(size)
    n = _libc.syscall(_SYS_GETDENTS64, fd, buf, size)
    if n < 0:
        raise OSError(ctypes.get_errno(), "getdents64")
    names, pos, raw = [], 0, buf.raw[:n]
    while pos < n:
        reclen = struct.unpack_from("<H", raw, pos + 16)[0]
        names.append(raw[pos + 19:pos + reclen].split(b"\0", 1)[0].decode())
        pos += reclen
    return names


server_bin, client_bin = sys.argv[2], sys.argv[3]
fx = af.Fixture("rdpcoh", server_bin, client_bin,
                client_args=["--attr-timeout", "1", "--entry-timeout", "1"])
fails = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        fails.append(what)


def listing_stats(path):
    out = {}
    with os.scandir(path) as it:
        for e in it:
            out[e.name] = os.lstat(e.path)
    return out


def stale_window(exp, mnt, name, nfiles, mutate, verify, label, relisted=True):
    """Fill the lib buffer at offset 0 with a small getdents (the kernel
    still receives, and links, a whole first READDIRPLUS window), then
    change the first name that getdents did not return. The change's path
    walk advises READDIRPLUS for the next request, so the next getdents
    re-delivers that name from the buffer filled before the change. The
    changed attributes must survive the listing."""
    sdir = os.path.join(exp, name)
    os.mkdir(sdir)
    for i in range(nfiles):
        with open(os.path.join(sdir, "s%03d" % i), "wb") as f:
            f.write(b"s" * 10)
    msdir = os.path.join(mnt, name)
    order = [e.name for e in os.scandir(msdir)]
    time.sleep(1.2)  # let the kernel's dentries/attrs from the scan expire
    fd = os.open(msdir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        first = getdents_names(fd, 256)
        target = next(n for n in order if n not in first)
        tpath = os.path.join(msdir, target)
        mutate(tpath)
        rest = []
        while True:
            got = getdents_names(fd, 256)
            if not got:
                break
            rest.extend(got)
    finally:
        os.close(fd)
    if relisted:
        check(target in rest, "%s: target listed after the change" % label)
    verify(tpath, os.lstat(tpath), label)


try:
    fx.start_server()
    exp = fx.export
    os.mkdir(os.path.join(exp, "d"))
    for i in range(50):
        with open(os.path.join(exp, "d", "f%02d" % i), "wb") as f:
            f.write(b"a" * 10)
    os.link(os.path.join(exp, "d", "f00"), os.path.join(exp, "d", "h00"))
    fx.start_clients()
    d = os.path.join(fx.mnt, "d")

    # 1. local growth, truncate, chmod after a listing, then re-list
    st = listing_stats(d)
    check(st["f01"].st_size == 10, "initial size via listing")
    with open(os.path.join(d, "f01"), "ab") as f:
        f.write(b"b" * 90)
    st = listing_stats(d)
    check(st["f01"].st_size == 100, "local growth seen by re-listing (got %d)" % st["f01"].st_size)
    os.truncate(os.path.join(d, "f02"), 3)
    st = listing_stats(d)
    check(st["f02"].st_size == 3, "local truncate seen by re-listing (got %d)" % st["f02"].st_size)
    os.chmod(os.path.join(d, "f03"), 0o600)
    st = listing_stats(d)
    check(stat.S_IMODE(st["f03"].st_mode) == 0o600,
          "local chmod seen by re-listing (got %o)" % stat.S_IMODE(st["f03"].st_mode))

    # 2. hardlinks share an inode and observe each other's writes
    st = listing_stats(d)
    check(st["f00"].st_ino == st["h00"].st_ino, "hardlinked names share st_ino in one listing")
    with open(os.path.join(d, "h00"), "r+b") as f:
        f.seek(0, 2)
        f.write(b"c" * 5)
    check(os.stat(os.path.join(d, "f00")).st_size == 15, "write via h00 seen via f00 stat")
    with open(os.path.join(d, "f00"), "rb") as f:
        check(f.read() == b"a" * 10 + b"c" * 5, "read via f00 sees h00 write")

    # 3. out-of-band growth visible after attr timeout
    listing_stats(d)
    with open(os.path.join(exp, "d", "f04"), "ab") as f:
        f.write(b"x" * 1000)
    time.sleep(1.3)
    check(os.stat(os.path.join(d, "f04")).st_size == 1010, "backend growth visible after attr timeout")
    st = listing_stats(d)
    check(st["f04"].st_size == 1010, "backend growth visible via listing after attr timeout")

    # 4. backend replace of a listed name
    listing_stats(d)
    old_ino = os.lstat(os.path.join(d, "f05")).st_ino
    tmp = os.path.join(exp, "d", ".tmp-f05")
    with open(tmp, "wb") as f:
        f.write(b"new" * 7)
    os.rename(tmp, os.path.join(exp, "d", "f05"))
    new_ino = os.lstat(os.path.join(exp, "d", "f05")).st_ino
    time.sleep(1.3)
    got = os.lstat(os.path.join(d, "f05"))
    check(got.st_ino == new_ino and got.st_ino != old_ino and got.st_size == 21,
          "backend replace visible after entry timeout")
    with open(os.path.join(d, "f05"), "rb") as f:
        check(f.read() == b"new" * 7, "replaced content readable")

    # 5. local rename/unlink after listing
    listing_stats(d)
    ino6 = os.lstat(os.path.join(d, "f06")).st_ino
    os.rename(os.path.join(d, "f06"), os.path.join(d, "g06"))
    try:
        os.lstat(os.path.join(d, "f06"))
        check(False, "old name gone after local rename")
    except FileNotFoundError:
        check(True, "old name gone after local rename")
    check(os.lstat(os.path.join(d, "g06")).st_ino == ino6, "renamed name keeps inode")
    os.unlink(os.path.join(d, "f07"))
    st = listing_stats(d)
    check("f07" not in st and "g06" in st and "f06" not in st, "listing reflects rename/unlink")

    # 6. 2000-entry listing exact, then a write and a re-listing
    big = os.path.join(exp, "big")
    os.mkdir(big)
    for i in range(2000):
        with open(os.path.join(big, "b%05d" % i), "wb") as f:
            f.write(b"z")
    st = listing_stats(os.path.join(fx.mnt, "big"))
    check(len(st) == 2000 and all(s.st_size == 1 for s in st.values()), "2000-entry listing sizes exact")
    with open(os.path.join(fx.mnt, "big", "b00000"), "ab") as f:
        f.write(b"y")
    st = listing_stats(os.path.join(fx.mnt, "big"))
    check(st["b00000"].st_size == 2, "write after big listing seen by re-listing")

    # 7. stale windows: a change through the mount between windows of one
    # filled buffer must not be undone by the later windows.
    def mutate_chmod_append(path):
        os.chmod(path, 0o604)
        with open(path, "ab") as f:
            f.write(b"t" * 30)

    def verify_chmod_append(path, after, label):
        check(stat.S_IMODE(after.st_mode) == 0o604,
              "%s: mode kept (got %o)" % (label, stat.S_IMODE(after.st_mode)))
        check(after.st_size == 40, "%s: size kept (got %d)" % (label, after.st_size))

    stale_window(exp, fx.mnt, "s1", 80, mutate_chmod_append, verify_chmod_append,
                 "stale window chmod+append")

    def mutate_truncate(path):
        os.truncate(path, 4)

    def verify_truncate(path, after, label):
        check(after.st_size == 4, "%s: size kept (got %d)" % (label, after.st_size))

    stale_window(exp, fx.mnt, "s2", 80, mutate_truncate, verify_truncate,
                 "stale window truncate")

    def mutate_replace(path):
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(b"R" * 7)
        os.rename(tmp, path)

    # POSIX leaves unspecified whether readdir returns a name removed and
    # re-added during the iteration; only the attributes count here.
    def verify_replace(path, after, label):
        check(after.st_size == 7, "%s: replacement size (got %d)" % (label, after.st_size))
        with open(path, "rb") as f:
            check(f.read() == b"R" * 7, "%s: replacement content" % label)

    stale_window(exp, fx.mnt, "s3", 80, mutate_replace, verify_replace,
                 "stale window rename-over", relisted=False)
finally:
    fx.close()
    fx.remove_root()
cli = fx.clients[0]
check(cli.returncode == 0, "client exit status %s" % cli.returncode)
if fails:
    print("FAILED: %d" % len(fails))
    sys.exit(1)
print("ALL PASS")
