#!/usr/bin/env python3
"""Focused mounted fixture for negotiated writeback with O_APPEND handles."""

import mmap
import os
import sys
import threading

mnt, mnt2, export = sys.argv[1:4]
record_size = 16 * 1024
per_mount_records = 64
record_count = 2 * per_mount_records


def expected_record(index):
    return index.to_bytes(8, "little") + bytes([index % 251]) * (record_size - 8)


append_path = os.path.join(mnt, "cached-append.bin")
backing_path = os.path.join(export, "cached-append.bin")
fd = os.open(append_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
os.close(fd)
# Pin the empty size in both clients' metadata caches before an out-of-band
# backend writer creates a remote prefix. A stale local EOF must not overwrite it.
if os.stat(os.path.join(mnt, "cached-append.bin")).st_size != 0 or \
        os.stat(os.path.join(mnt2, "cached-append.bin")).st_size != 0:
    raise SystemExit("cross-mount pre-stat did not observe the empty file")
backend_prefix = b"OUT-OF-BAND-PREFIX\n"
with open(backing_path, "r+b") as stream:
    stream.write(backend_prefix)
    stream.flush()
    os.fsync(stream.fileno())

errors = []


def append_worker(mount, first):
    try:
        # One writer is O_RDWR: negotiated writeback must keep that append
        # handle direct too, rather than special-casing only O_WRONLY opens.
        access = os.O_RDWR if first == 0 else os.O_WRONLY
        writer_fd = os.open(os.path.join(mount, "cached-append.bin"),
                            access | os.O_APPEND)
        try:
            for index in range(first, first + per_mount_records):
                data = expected_record(index)
                if os.write(writer_fd, data) != len(data):
                    raise RuntimeError("short cached append at record %d" % index)
            os.fsync(writer_fd)
        finally:
            os.close(writer_fd)
    except BaseException as error:
        errors.append(error)


threads = [threading.Thread(target=append_worker, args=(mount, first))
           for mount, first in ((mnt, 0), (mnt2, per_mount_records))]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
if errors:
    raise SystemExit("cross-mount appends failed: %r" % (errors,))

with open(backing_path, "rb") as stream:
    if stream.read(len(backend_prefix)) != backend_prefix:
        raise SystemExit("an append overwrote the out-of-band prefix at stale local EOF")
    payload = stream.read()
if len(payload) != record_count * record_size:
    raise SystemExit("cached append size %d, expected %d" %
                     (len(payload), record_count * record_size))
seen = set()
last_per_writer = {0: -1, per_mount_records: per_mount_records - 1}
for position in range(record_count):
    actual = payload[position * record_size:(position + 1) * record_size]
    record_id = int.from_bytes(actual[:8], "little")
    if record_id >= record_count or record_id in seen:
        raise SystemExit("duplicate/invalid record id %d at %d" % (record_id, position))
    if actual != expected_record(record_id):
        raise SystemExit("corrupt record id %d at %d" % (record_id, position))
    writer_base = (record_id // per_mount_records) * per_mount_records
    if record_id <= last_per_writer[writer_base]:
        raise SystemExit("out-of-order record id %d at %d" % (record_id, position))
    last_per_writer[writer_base] = record_id
    seen.add(record_id)
if seen != set(range(record_count)):
    raise SystemExit("cross-mount record set is incomplete")

# A create-only permission grant must not be invalidated by an unnecessary
# second open. Ordinary append uses the original descriptor even for mode 000.
mode_path = os.path.join(mnt, "cached-create-mode000.bin")
mode_payload = b"CREATE-THEN-APPEND-MODE-000\n"
fd = os.open(mode_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0)
try:
    if os.write(fd, mode_payload) != len(mode_payload):
        raise SystemExit("short mode-000 create append")
    os.fsync(fd)
    # Reuse the authority held by the original description: reopening the
    # mode-000 backing path for verification would fail for an unprivileged user.
    mode_actual = os.pread(fd, len(mode_payload) + 1, 0)
finally:
    os.close(fd)
if mode_actual != mode_payload:
    raise SystemExit("mode-000 create append bytes or final size differ")

# Opening the append handle last exercises foreign writeback on kernels that
# select that handle. Regardless of the selection, the page must stay at its
# supplied offset, and the explicit append must land at the remote EOF.
page = os.sysconf("SC_PAGESIZE")
mixed_path = os.path.join(mnt, "cached-mixed-mmap.bin")
backing_mixed = os.path.join(export, "cached-mixed-mmap.bin")
fd = os.open(mixed_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
os.ftruncate(fd, 2 * page)
os.close(fd)
map_fd = os.open(mixed_path, os.O_RDWR)
append_fd = os.open(mixed_path, os.O_WRONLY | os.O_APPEND)
# Keep a backend descriptor for verification, then remove every pathname.
# Delayed positional writeback must reopen the leased inode, not a pathname.
inspect_fd = os.open(backing_mixed, os.O_RDONLY)
os.unlink(mixed_path)
patch = b"POSITIONAL-MMAP-WRITE"
tail = b"REAL-APPEND-RECORD".ljust(page, b"\x00")
try:
    mapping = mmap.mmap(map_fd, page, flags=mmap.MAP_SHARED,
                        prot=mmap.PROT_READ | mmap.PROT_WRITE)
    try:
        mapping[128:128 + len(patch)] = patch
        mapping.flush()
    finally:
        mapping.close()
    if os.write(append_fd, tail) != len(tail):
        raise SystemExit("short append after mmap")
    os.fsync(append_fd)
finally:
    os.close(map_fd)
    os.close(append_fd)

expected = bytearray(2 * page)
expected[128:128 + len(patch)] = patch
expected.extend(tail)
try:
    actual = os.pread(inspect_fd, len(expected) + 1, 0)
finally:
    os.close(inspect_fd)
if actual != expected:
    raise SystemExit("unlinked mmap/append mismatch: size=%d expected=%d" %
                     (len(actual), len(expected)))
