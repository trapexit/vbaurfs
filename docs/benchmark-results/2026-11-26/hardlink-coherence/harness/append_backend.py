#!/usr/bin/env python3
"""Preserve backend.py while installing a byte-identical fast P4 generator."""
import binascii
import functools
import json
import struct
import sys

import backend as pinned

P4_MAGIC = pinned.P4_MAGIC
P4_HEADER = pinned.P4_HEADER
RAMP = bytes(range(256))
ORIGINAL_MAKE_P4_RECORD = pinned.make_p4_record


@functools.lru_cache(maxsize=4096)
def fast_body(phase, length):
    repeated = RAMP * ((phase + length + 255) // 256)
    return repeated[phase:phase + length]


def fast_make_p4_record(writer, sequence, count, record_size=pinned.RECORD):
    if record_size < P4_HEADER + 4:
        raise ValueError("record too small")
    header = P4_MAGIC + struct.pack("<IIII", writer, sequence, count, record_size)
    header += bytes(P4_HEADER - len(header))
    phase = (writer * 37 + sequence * 17) & 255
    body = fast_body(phase, record_size - P4_HEADER - 4)
    crc = binascii.crc32(header + body) & 0xffffffff
    return header + body + struct.pack("<I", crc)


def validate_generator():
    body_lengths = (0, 1, 2, 3, 17, 31, 255, 256, 257, 1023,
                    pinned.RECORD - P4_HEADER - 4)
    records_compared = 0
    for phase in range(256):
        for body_length in body_lengths:
            record_size = P4_HEADER + 4 + body_length
            expected = ORIGINAL_MAKE_P4_RECORD(0, phase, 1, record_size)
            actual = fast_make_p4_record(0, phase, 1, record_size)
            if actual != expected:
                raise RuntimeError("fast P4 generator mismatch phase=%d body=%d" %
                                   (phase, body_length))
            records_compared += 1
    for record_size in (P4_HEADER + 4, P4_HEADER + 5, P4_HEADER + 7,
                        pinned.RECORD - 1, pinned.RECORD, pinned.RECORD + 1):
        for writer, sequence, count in ((0, 0, 1), (1, 3, 9), (255, 255, 300)):
            expected = ORIGINAL_MAKE_P4_RECORD(writer, sequence, count, record_size)
            actual = fast_make_p4_record(writer, sequence, count, record_size)
            if actual != expected:
                raise RuntimeError("fast P4 whole-record mismatch size=%d" % record_size)
            records_compared += 1
    phase = ((0 * 37 + 17) & 255)
    for body_length in body_lengths:
        if phase + body_length:
            expected_body = bytes(((phase + index) & 255) for index in range(body_length))
            if fast_body(phase, body_length) != expected_body:
                raise RuntimeError("fast body mismatch at body=%d" % body_length)
    return {
        "ok": True, "records_compared": records_compared,
        "phases_checked": list(range(256)),
        "body_lengths_checked": list(body_lengths),
        "odd_whole_record_boundaries_checked": True,
        "scope": "every whole record, including header, position-varying body and CRC32, equals pinned backend.py",
        "generator": "periodic bytes(range(256)) ramp sliced at (writer*37+sequence*17)&255",
        "cache_max_entries": 4096,
    }


def install():
    pinned.make_p4_record = fast_make_p4_record


install()

if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "validate-generator":
    print(json.dumps(validate_generator(), sort_keys=True))
elif __name__ == "__main__":
    pinned.main()
