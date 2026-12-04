#!/usr/bin/env python3
"""Verify exact size, every deterministic byte, and a digest for one FIO file."""
import argparse
import hashlib
import json
import os
import stat


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=os.path.abspath, required=True)
    parser.add_argument("--expected-bytes", type=int, required=True)
    parser.add_argument("--expected-value", type=lambda value: int(value, 0), required=True)
    parser.add_argument("--delete-after-pass", action="store_true")
    args = parser.parse_args()
    if args.expected_bytes <= 0:
        parser.error("expected byte count must be positive")
    if not 0 <= args.expected_value <= 0xFF:
        parser.error("expected value must fit one byte")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(args.path, flags)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"not a regular file: {args.path}")
        if metadata.st_size != args.expected_bytes:
            raise ValueError(f"wrong size: {metadata.st_size} != {args.expected_bytes}")

        chunk_bytes = min(16 * 1024 * 1024, args.expected_bytes)
        expected_chunk = bytes([args.expected_value]) * chunk_bytes
        digest = hashlib.sha256()
        offset = 0
        while True:
            chunk = stream.read(chunk_bytes)
            if not chunk:
                break
            if chunk != expected_chunk[:len(chunk)]:
                raise ValueError(f"content mismatch at offset {offset}")
            digest.update(chunk)
            offset += len(chunk)

        if offset != args.expected_bytes or stream.read(1):
            raise ValueError("file length changed during verification")

    print(json.dumps({"path": os.path.basename(args.path),
                      "bytes": args.expected_bytes,
                      "expected_value": args.expected_value,
                      "sha256": digest.hexdigest()}, sort_keys=True))
    if args.delete_after_pass:
        os.unlink(args.path)


if __name__ == "__main__":
    main()
