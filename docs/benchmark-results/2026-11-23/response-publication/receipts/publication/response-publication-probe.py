#!/usr/bin/env python3
"""Probe bounded response publication over the vbaurfs v15 raw TCP wire.

This requires a dedicated server built with
VBAURFS_EARLY_PUBLISH_TEST_DELAY_NS=150000000 and run with one worker per
shard. Ordinary production servers without that artificial delay are not
valid fixtures. The early and late modes select the server's matching
VBAURFS_EARLY_PUBLISH build and assert opposite sides of the delay boundary.

Handshake fields follow connection_pool.cpp::_send_client_handshake. Message
fields follow common.cpp::_encode_message_header. This is a mechanism check,
not a throughput benchmark or a general response-ordering assertion.
"""

import os
import socket
import struct
import sys
import time

PROTOCOL_MAGIC = 0x56424155
HANDSHAKE_MAGIC = 0x56424148
PROTOCOL_VERSION = 15
BENCHMARK_SINK = 44
MAX_PAYLOAD_SIZE = 16 * 1024 * 1024
MAX_TOKEN_SIZE = 64 * 1024
EXCHANGE_TIMEOUT_NS = 5_000_000_000
DISCRIMINATOR_NS = 75_000_000
REQUEST_IDS = tuple(range(1, 17))
FIRST_EIGHT_IDS = REQUEST_IDS[:8]

HANDSHAKE_HEADER = struct.Struct(">IHHQQI")
HANDSHAKE_ACK = struct.Struct(">IHH")
MESSAGE_HEADER = struct.Struct(">IHHQiIII")

# benchmark_upload uses an empty BufferWriter prefix and appends opaque bytes
# directly. handle_benchmark_sink ignores them and returns an empty body.
# This fixed 256-byte sequence needs no files or changing host metadata.
REQUEST_PAYLOAD = bytes(range(256))
EXPECTED_RESPONSE_PAYLOAD = b""


class ProbeError(Exception):
    pass


def remaining_seconds(deadline_ns):
    remaining_ns = deadline_ns - time.monotonic_ns()
    if remaining_ns <= 0:
        raise ProbeError("exchange exceeded 5 s deadline")
    return max(remaining_ns / 1_000_000_000, 0.000001)


def arm_timeout(sock, deadline_ns):
    sock.settimeout(remaining_seconds(deadline_ns))


def send_all(sock, data, deadline_ns, description):
    arm_timeout(sock, deadline_ns)
    try:
        sock.sendall(data)
    except socket.timeout as exc:
        raise ProbeError("timed out sending " + description) from exc
    if time.monotonic_ns() >= deadline_ns:
        raise ProbeError("exchange exceeded 5 s deadline")


def recv_exact(sock, size, deadline_ns, description):
    chunks = []
    remaining = size
    while remaining:
        arm_timeout(sock, deadline_ns)
        try:
            chunk = sock.recv(remaining)
        except socket.timeout as exc:
            raise ProbeError("timed out receiving " + description) from exc
        if not chunk:
            raise ProbeError("connection closed during " + description)
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def load_token(path):
    with open(path, "rb") as token_file:
        token = token_file.read(MAX_TOKEN_SIZE + 1)
    if len(token) > MAX_TOKEN_SIZE:
        raise ProbeError("auth token file is too large")
    # Match read_auth_token_file in common.cpp exactly.
    token = token.rstrip(b"\n\r \t")
    if not token:
        raise ProbeError("auth token file is empty")
    return token


def perform_handshake(sock, token, deadline_ns):
    instance_high, instance_low = struct.unpack(">QQ", os.urandom(16))
    if instance_high == 0 and instance_low == 0:
        instance_low = 1
    handshake = HANDSHAKE_HEADER.pack(
        HANDSHAKE_MAGIC,
        PROTOCOL_VERSION,
        0,
        instance_high,
        instance_low,
        len(token),
    ) + token
    send_all(sock, handshake, deadline_ns, "authenticated handshake")

    ack = recv_exact(sock, HANDSHAKE_ACK.size, deadline_ns,
                     "handshake acknowledgement")
    magic, server_version, status = HANDSHAKE_ACK.unpack(ack)
    if magic != HANDSHAKE_MAGIC:
        raise ProbeError("invalid handshake acknowledgement magic")
    if status == 2:
        raise ProbeError("server rejected authentication")
    if status == 1 or server_version != PROTOCOL_VERSION:
        raise ProbeError(
            "protocol version mismatch: server version {}".format(server_version))
    if status != 0:
        raise ProbeError("server rejected handshake with status {}".format(status))


def request_frame(request_id, uid, gid):
    header = MESSAGE_HEADER.pack(
        PROTOCOL_MAGIC,
        PROTOCOL_VERSION,
        BENCHMARK_SINK,
        request_id,
        0,
        len(REQUEST_PAYLOAD),
        uid,
        gid,
    )
    return header + REQUEST_PAYLOAD


def run_probe(host, port, token, mode):
    uid = os.getuid()
    gid = os.getgid()
    if not (0 <= uid <= 0xFFFFFFFF and 0 <= gid <= 0xFFFFFFFF):
        raise ProbeError("local uid/gid cannot be encoded in request credentials")

    deadline_ns = time.monotonic_ns() + EXCHANGE_TIMEOUT_NS
    with socket.create_connection((host, port),
                                  timeout=remaining_seconds(deadline_ns)) as sock:
        perform_handshake(sock, token, deadline_ns)

        # One submission is required so the server's item-8 delay applies to a
        # single coalesced batch rather than to unrelated request batches.
        request_bytes = b"".join(request_frame(request_id, uid, gid)
                                 for request_id in REQUEST_IDS)
        send_all(sock, request_bytes, deadline_ns, "sixteen request frames")
        send_completed_ns = time.monotonic_ns()

        receive_offsets_ns = {}
        while len(receive_offsets_ns) < len(REQUEST_IDS):
            raw_header = recv_exact(sock, MESSAGE_HEADER.size, deadline_ns,
                                    "response header")
            (magic, version, opcode, request_id, status, payload_size,
             _response_uid, _response_gid) = MESSAGE_HEADER.unpack(raw_header)
            if magic != PROTOCOL_MAGIC:
                raise ProbeError("invalid response protocol magic")
            if version != PROTOCOL_VERSION:
                raise ProbeError("invalid response protocol version {}".format(version))
            if payload_size > MAX_PAYLOAD_SIZE:
                raise ProbeError("response payload exceeds protocol limit")
            if request_id not in REQUEST_IDS:
                raise ProbeError("unexpected response request id {}".format(request_id))
            if request_id in receive_offsets_ns:
                raise ProbeError("duplicate response request id {}".format(request_id))

            response_payload = recv_exact(sock, payload_size, deadline_ns,
                                          "response payload")
            if opcode != BENCHMARK_SINK:
                raise ProbeError(
                    "wrong response opcode {} for request {}".format(opcode, request_id))
            if status != 0:
                raise ProbeError(
                    "response status {} for request {}".format(status, request_id))
            if response_payload != EXPECTED_RESPONSE_PAYLOAD:
                raise ProbeError(
                    "nonempty BenchmarkSink response body for request {}".format(request_id))

            receive_offsets_ns[request_id] = time.monotonic_ns() - send_completed_ns
            if time.monotonic_ns() >= deadline_ns:
                raise ProbeError("exchange exceeded 5 s deadline")

    missing = set(REQUEST_IDS) - set(receive_offsets_ns)
    if missing:
        raise ProbeError("missing response request ids {}".format(sorted(missing)))

    # Demultiplex by request ID: no generic global wire order is assumed.
    first_eight_max_ns = max(receive_offsets_ns[request_id]
                             for request_id in FIRST_EIGHT_IDS)
    all_response_max_ns = max(receive_offsets_ns.values())
    print("first_eight_max_ms={:.3f}".format(first_eight_max_ns / 1_000_000))
    print("all_response_max_ms={:.3f}".format(all_response_max_ns / 1_000_000))

    if mode == "early":
        timing_ok = first_eight_max_ns < DISCRIMINATOR_NS
        comparison = "<"
    else:
        timing_ok = first_eight_max_ns >= DISCRIMINATOR_NS
        comparison = ">="
    if not timing_ok:
        raise ProbeError(
            "{} timing discriminant failed: first-eight max {:.3f} ms, required {} 75.000 ms"
            .format(mode, first_eight_max_ns / 1_000_000, comparison))
    print("PASS mode={}".format(mode))


def main(argv):
    if len(argv) != 5:
        print("usage: {} HOST PORT TOKEN_FILE early|late".format(argv[0]),
              file=sys.stderr)
        return 2
    host, port_text, token_path, mode = argv[1:]
    if mode not in ("early", "late"):
        print("mode must be early or late", file=sys.stderr)
        return 2
    try:
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ProbeError("port must be between 1 and 65535")
        token = load_token(token_path)
        run_probe(host, port, token, mode)
    except Exception as exc:
        # No exception path includes the token or the secret-bearing handshake.
        print("FAIL: {}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
