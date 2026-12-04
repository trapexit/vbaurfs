#!/usr/bin/env python3
"""Private tmpfs backend helpers for the parity harness."""
import argparse
import binascii
import hashlib
import json
import os
import pathlib
import stat
import struct
import sys

MIB = 1024 * 1024
RECORD = 16 * 1024
P4_MAGIC = b"VBP4TAG1"
P4_HEADER = 64


def emit(row):
    print(json.dumps(row, sort_keys=True))


def unlink_if(path, enabled):
    if enabled:
        os.unlink(path)


def hash_file(path, expected_size=None, expected_sha=None, unlink=False):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb", buffering=0) as stream:
        while True:
            block = stream.read(8 * MIB)
            if not block:
                break
            size += len(block)
            digest.update(block)
    actual = digest.hexdigest()
    row = {"path": str(path), "size": size, "sha256": actual, "unlink": unlink}
    actual_stat = os.stat(path)
    row["st_blocks"] = actual_stat.st_blocks
    row["st_mode"] = stat.S_IMODE(actual_stat.st_mode)
    size_ok = expected_size is None or size == expected_size
    sha_ok = expected_sha is None or actual == expected_sha
    row["expected_size"] = expected_size
    row["expected_sha256"] = expected_sha
    row["ok"] = size_ok and sha_ok
    if not size_ok:
        row["error"] = "size mismatch"
    elif not sha_ok:
        row["error"] = "sha256 mismatch"
    unlink_if(path, unlink and row["ok"])
    emit(row)


def make_source(path, size, pattern):
    if path.exists():
        raise RuntimeError("source already exists: %s" % path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    digest = hashlib.sha256()
    base = bytes(range(256)) * 512
    try:
        for index in range(size // pattern):
            block = index.to_bytes(8, "little") + b"VBPREAD1" + base[16:pattern]
            view = memoryview(block)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise OSError("short source write")
                view = view[count:]
            digest.update(block)
        os.fsync(fd)
    finally:
        os.close(fd)
    emit({"path": str(path), "size": size, "block_size": pattern,
          "sha256": digest.hexdigest(), "st_blocks": os.stat(path).st_blocks})


def make_empty(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    emit({"path": str(path), "size": 0})


def verify_pattern(path, size, byte, unlink):
    expected = bytes([byte])
    digest = hashlib.sha256()
    consumed = 0
    with open(path, "rb", buffering=0) as stream:
        while True:
            block = stream.read(8 * MIB)
            if not block:
                break
            consumed += len(block)
            if block != expected * len(block):
                raise RuntimeError("payload pattern mismatch in %s at byte %d" % (path, consumed))
            digest.update(block)
    st = os.stat(path)
    if consumed != size or st.st_size != size:
        raise RuntimeError("size mismatch in %s: %d/%d expected %d" %
                           (path, consumed, st.st_size, size))
    row = {"path": str(path), "size": size, "sha256": digest.hexdigest(),
           "pattern": byte, "st_blocks": st.st_blocks}
    unlink_if(path, unlink)
    emit(row)


def hash_random(path, size, writes, unlink):
    # Nonauthoritative layout diagnostic. The packed-44 interpretation is not
    # a correctness gate. FIO's completed crc32c readback and this direct
    # backend size/whole-file hash are the retained authoritative evidence.
    payload_digest = hashlib.sha256()
    whole_digest = hashlib.sha256()
    written = 0
    magics = set()
    offset_matches = 0
    offset_errors = []
    first_header_hex = None
    short_blocks = []
    with open(path, "rb", buffering=0) as stream:
        for index in range(size // 4096):
            block = stream.read(4096)
            if len(block) != 4096:
                short_blocks.append({"block": index, "length": len(block)})
                break
            whole_digest.update(block)
            payload_digest.update(block[44:])
            if block == bytes(4096):
                continue
            written += 1
            if first_header_hex is None:
                first_header_hex = block[:64].hex()
            magic = struct.unpack("<I", block[:4])[0]
            magics.add(magic)
            stored_offset = struct.unpack("<Q", block[20:28])[0]
            if stored_offset == index * 4096:
                offset_matches += 1
            else:
                offset_errors.append({"block": index, "stored_offset": stored_offset})
    st = os.stat(path)
    row = {"path": str(path), "size": st.st_size, "expected_size": size,
           "whole_sha256": whole_digest.hexdigest(), "payload_sha256": payload_digest.hexdigest(),
           "nonzero_blocks": written, "expected_nonzero_blocks": writes,
           "magic_set": sorted(magics), "offset_match_count": offset_matches,
           "offset_mismatch_examples": offset_errors[:4], "first_header_64_hex": first_header_hex,
           "short_blocks": short_blocks,
           "diagnostic_only": True, "validated_layout": False,
           "usage": "observation only; not a correctness gate or validated header decode",
           "verify_header_bytes_excluded_from_observational_hash": 44,
           "whole_sha_cross_run_comparison_allowed": False,
           "payload_scope": "observational bytes 44..4095 of every 4 KiB block"}
    unlink_if(path, unlink)
    emit(row)


def classify_append(path, total, unlink):
    block = bytes(range(256)) * (RECORD // 256)

    def expected_record(index):
        return index.to_bytes(8, "little") + b"VBPAPPND" * 2 + block[24:]

    count = total // RECORD
    expected_hashes = {hashlib.sha256(expected_record(index)).digest(): index
                       for index in range(count)}
    order = []
    bad_examples = []
    with open(path, "rb", buffering=0) as stream:
        whole = hashlib.sha256()
        for position in range(count):
            actual = stream.read(RECORD)
            if len(actual) != RECORD:
                raise RuntimeError("short classification record")
            whole.update(actual)
            found = expected_hashes.get(actual and hashlib.sha256(actual).digest())
            order.append(found)
            if found is None and len(bad_examples) < 12:
                expected = expected_record(position)
                first = next((index for index, pair in enumerate(zip(actual, expected))
                              if pair[0] != pair[1]), None)
                bad_examples.append({"position": position,
                                     "first_difference": first,
                                     "actual_prefix_hex": actual[:32].hex(),
                                     "expected_prefix_hex": expected[:32].hex()})
        extra = stream.read(1)
    missing = sorted(set(range(count)) - set(index for index in order if index is not None))
    changed_positions = sum(index != position for position, index in enumerate(order))
    duplicates = len([index for index in set(order) if index is not None]) != len(
        [index for index in order if index is not None]) if order else 0
    adjacent_descents = sum(1 for left, right in zip(order, order[1:])
                            if left is not None and right is not None and right < left)
    result = {"path": str(path), "size": os.stat(path).st_size, "expected_size": total,
              "whole_sha256": whole.hexdigest(), "records": count,
              "whole_records_recognized": sum(index is not None for index in order),
              "records_in_expected_position": count - changed_positions,
              "changed_position_count": changed_positions,
              "unrecognized_record_count": sum(index is None for index in order),
              "duplicate_records_present": bool(duplicates), "adjacent_descents": adjacent_descents,
              "missing_record_count": len(missing), "missing_examples": missing[:12],
              "bad_examples": bad_examples, "extra_byte_present": bool(extra),
              "record_order": order,
              "classification_scope": "16 KiB whole-record hashes against the exact append generator"}
    unlink_if(path, unlink)
    emit(result)


def make_p4_record(writer, sequence, count, record_size=RECORD):
    if record_size < P4_HEADER + 4:
        raise ValueError("record too small")
    header = P4_MAGIC + struct.pack("<IIII", writer, sequence, count, record_size)
    header += bytes(P4_HEADER - len(header))
    body = bytes(((writer * 37 + sequence * 17 + index) & 255)
                 for index in range(record_size - P4_HEADER - 4))
    crc = binascii.crc32(header + body) & 0xffffffff
    return header + body + struct.pack("<I", crc)


def verify_p4(path, writers, count, record_size, unlink):
    expected = {(writer, sequence): make_p4_record(writer, sequence, count, record_size)
                for writer in range(writers) for sequence in range(count)}
    seen = {}
    order = []
    bad = []
    with open(path, "rb", buffering=0) as stream:
        offset = 0
        while True:
            record = stream.read(record_size)
            if not record:
                break
            if len(record) != record_size:
                bad.append({"offset": offset, "error": "partial_record", "length": len(record)})
                break
            magic = record[:8]
            writer, sequence, stored_count, stored_size = struct.unpack("<IIII", record[8:24])
            key = (writer, sequence)
            if magic != P4_MAGIC or stored_count != count or stored_size != record_size:
                bad.append({"offset": offset, "error": "tag_header"})
            elif key not in expected:
                bad.append({"offset": offset, "error": "unexpected_writer_or_sequence",
                            "writer": writer, "sequence": sequence})
            elif record != expected[key]:
                bad.append({"offset": offset, "error": "payload_or_crc", "writer": writer,
                            "sequence": sequence})
            if key in seen:
                bad.append({"offset": offset, "error": "duplicate", "writer": writer,
                            "sequence": sequence})
            seen[key] = offset
            order.append(key)
            offset += len(record)
    missing = sorted(set(expected) - set(seen))
    order_ok = all([key for key in order if key[0] == writer] ==
                   [(writer, sequence) for sequence in range(count)]
                   for writer in range(writers))
    st = os.stat(path)
    result = {"path": str(path), "size": st.st_size, "expected_size": writers * count * record_size,
              "records": len(order), "expected_records": writers * count,
              "unique_records": len(seen), "missing_count": len(missing),
              "bad_count": len(bad), "per_writer_order_ok": order_ok}
    result["ok"] = (st.st_size == result["expected_size"] and not missing and not bad and
                    len(seen) == len(order) == result["expected_records"] and order_ok)
    if bad:
        result["bad_examples"] = bad[:8]
    if missing:
        result["missing_examples"] = missing[:8]
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as stream:
        for block in iter(lambda: stream.read(8 * MIB), b""):
            digest.update(block)
    result["sha256"] = digest.hexdigest()
    unlink_if(path, unlink)
    emit(result)


def read_mounted(path, size, expected_sha, direct):
    flags = os.O_RDONLY
    if direct and hasattr(os, "O_DIRECT"):
        flags |= os.O_DIRECT
    fd = os.open(path, flags)
    try:
        if direct:
            data = os.pread(fd, size, 0)
        else:
            chunks = []
            left = size
            while left:
                block = os.pread(fd, min(left, MIB), size - left)
                if not block:
                    break
                chunks.append(block)
                left -= len(block)
            data = b"".join(chunks)
    finally:
        os.close(fd)
    actual = hashlib.sha256(data).hexdigest()
    emit({"size": len(data), "expected_size": size, "sha256": actual,
          "ok": len(data) == size and actual == expected_sha, "direct": bool(direct)})


def stat_row(path, unlink):
    st = os.stat(path)
    emit({"path": str(path), "size": st.st_size, "st_blocks": st.st_blocks,
          "st_dev": st.st_dev, "st_ino": st.st_ino, "unlink": unlink})
    unlink_if(path, unlink)


def find_pid(executable):
    found = []
    executable = os.path.realpath(executable)
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if os.path.realpath(str(entry / "exe")) == executable:
                found.append(int(entry.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            pass
    emit({"executable": executable, "pids": sorted(found)})


def pid_exe(pid):
    try:
        actual = os.path.realpath("/proc/%d/exe" % pid)
    except FileNotFoundError:
        actual = None
    emit({"pid": pid, "exe": actual})


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("hash")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int)
    p.add_argument("--sha256")
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("make-source")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int, required=True)
    p.add_argument("--block-size", type=int, default=128 * 1024)
    p = sub.add_parser("empty")
    p.add_argument("path", type=pathlib.Path)
    p = sub.add_parser("verify-pattern")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int, required=True)
    p.add_argument("--byte", type=lambda x: int(x, 0), required=True)
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("classify-append")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int, required=True)
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("hash-random")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int, required=True)
    p.add_argument("--writes", type=int, required=True)
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("verify-p4")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--writers", type=int, default=2)
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--record-size", type=int, default=RECORD)
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("read-mounted")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--size", type=int, required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--direct", action="store_true")
    p = sub.add_parser("stat")
    p.add_argument("path", type=pathlib.Path)
    p.add_argument("--unlink", action="store_true")
    p = sub.add_parser("find-pid")
    p.add_argument("executable", type=pathlib.Path)
    p = sub.add_parser("pid-exe")
    p.add_argument("pid", type=int)
    args = parser.parse_args()
    if args.command == "hash":
        hash_file(args.path, args.size, args.sha256, args.unlink)
    elif args.command == "make-source":
        make_source(args.path, args.size, args.block_size)
    elif args.command == "empty":
        make_empty(args.path)
    elif args.command == "verify-pattern":
        verify_pattern(args.path, args.size, args.byte, args.unlink)
    elif args.command == "classify-append":
        classify_append(args.path, args.size, args.unlink)
    elif args.command == "hash-random":
        hash_random(args.path, args.size, args.writes, args.unlink)
    elif args.command == "verify-p4":
        verify_p4(args.path, args.writers, args.count, args.record_size, args.unlink)
    elif args.command == "read-mounted":
        read_mounted(args.path, args.size, args.sha256, args.direct)
    elif args.command == "stat":
        stat_row(args.path, args.unlink)
    elif args.command == "find-pid":
        find_pid(args.executable)
    elif args.command == "pid-exe":
        pid_exe(args.pid)


if __name__ == "__main__":
    main()
