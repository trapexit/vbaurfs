#!/usr/bin/env python3
"""Write or verify a deterministic, nonrepeating payload through real files."""
import argparse
import hashlib
import os
import stat

SEED_ID = "vbaurfs-c01-vary-offset-v1"
ALGORITHM = "SHAKE-256(SEED || uint64le(chunk index) || uint32le(chunk bytes))"
SEED = SEED_ID.encode("ascii")


def payload_chunk(index, size):
    return hashlib.shake_256(SEED + index.to_bytes(8, "little") + size.to_bytes(4, "little")).digest(size)


def metadata(operation, path, chunks, chunk_bytes, digest):
    return {
        "operation": operation, "path": os.path.basename(path),
        "algorithm": ALGORITHM, "seed_id": SEED_ID,
        "chunks": chunks, "chunk_bytes": chunk_bytes,
        "bytes": chunks * chunk_bytes, "sha256": digest,
    }


def write_payload(path, chunks, chunk_bytes):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    import json
    digest = hashlib.sha256()
    try:
        for index in range(chunks):
            block = payload_chunk(index, chunk_bytes)
            digest.update(block)
            position = 0
            while position < chunk_bytes:
                written = os.write(fd, block[position:])
                if written <= 0:
                    raise OSError("short write without an errno")
                position += written
        if os.fstat(fd).st_size != chunks * chunk_bytes:
            raise ValueError("wrong destination size after all write calls")
    finally:
        os.close(fd)
    print(json.dumps(metadata("write", path, chunks, chunk_bytes, digest.hexdigest()), sort_keys=True))


def verify_payload(path, chunks, chunk_bytes, delete_after_pass):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("payload is not a regular file")
        if os.fstat(stream.fileno()).st_size != chunks * chunk_bytes:
            raise ValueError("wrong payload size")
        for index in range(chunks):
            actual = stream.read(chunk_bytes)
            if len(actual) != chunk_bytes:
                raise ValueError(f"short payload chunk {index}: {len(actual)}")
            expected = payload_chunk(index, chunk_bytes)
            if actual != expected:
                offset = next(offset for offset, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1])
                raise ValueError(f"payload mismatch at chunk {index}, byte {offset}; absolute offset {index * chunk_bytes + offset}")
            digest.update(expected)
        if stream.read(1):
            raise ValueError("payload has trailing bytes")
    import json
    print(json.dumps(metadata("verify", path, chunks, chunk_bytes, digest.hexdigest()), sort_keys=True))
    if delete_after_pass:
        os.unlink(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("write", "verify"))
    parser.add_argument("--path", type=os.path.abspath, required=True)
    parser.add_argument("--chunks", type=int, default=2048)
    parser.add_argument("--chunk-bytes", type=int, default=1024**2)
    parser.add_argument("--delete-after-pass", action="store_true")
    args = parser.parse_args()
    if args.chunks <= 0 or args.chunk_bytes <= 0:
        parser.error("chunk count and chunk size must be positive")
    if args.operation == "write":
        if args.delete_after_pass:
            parser.error("delete-after-pass is only meaningful for verification")
        write_payload(args.path, args.chunks, args.chunk_bytes)
    else:
        verify_payload(args.path, args.chunks, args.chunk_bytes, args.delete_after_pass)


if __name__ == "__main__":
    main()
