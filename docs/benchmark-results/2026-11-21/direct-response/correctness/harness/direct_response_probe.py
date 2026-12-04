#!/usr/bin/env python3
"""Real vbaurfs-server probe for direct responses and saved frame tails."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

VERSION = 15
GETATTR = 2
RENAME = 10
OPEN = 12
RELEASE = 19
READFH = 22


def read_exactly(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise RuntimeError("connection closed during a response frame")
        data.extend(chunk)
    return bytes(data)


def string_payload(value):
    return struct.pack(">I", len(value)) + value


class Rpc:
    def __init__(self, port, token):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(10)
        self.next_id = 1
        hello = struct.pack(">IHHQQI", 0x56424148, VERSION, 0,
                            0x0102030405060708, 0x1112131415161718,
                            len(token)) + token
        self.sock.sendall(hello)
        magic, version, status = struct.unpack(">IHH", read_exactly(self.sock, 8))
        if magic != 0x56424148 or version != VERSION or status != 0:
            raise RuntimeError("handshake rejected: status=%d" % status)

    def send(self, opcode, payload=b""):
        request_id = self.next_id
        self.next_id += 1
        self.sock.sendall(struct.pack(">IHHQiIII", 0x56424155, VERSION,
                                      opcode, request_id, 0, len(payload),
                                      os.getuid(), os.getgid()) + payload)
        return request_id

    def receive_frame(self):
        header = read_exactly(self.sock, 32)
        magic, version, opcode, request_id, status, size, _, _ = struct.unpack(
            ">IHHQiIII", header)
        if magic != 0x56424155 or version != VERSION:
            raise RuntimeError("invalid response header")
        if size > 16 * 1024 * 1024:
            raise RuntimeError("oversize response")
        return opcode, request_id, status, read_exactly(self.sock, size)

    def receive(self, expected_id, expected_opcode):
        opcode, request_id, status, payload = self.receive_frame()
        if request_id != expected_id or opcode != expected_opcode:
            raise RuntimeError("response/order mismatch: id=%d/%d opcode=%d/%d" %
                               (request_id, expected_id, opcode, expected_opcode))
        return status, payload

    def call(self, opcode, payload=b""):
        return self.receive(self.send(opcode, payload), opcode)

    def close(self):
        self.sock.close()


class Server:
    def __init__(self, binary, root, workers=1):
        self.binary = str(Path(binary).resolve())
        self.root = root
        self.metrics = root / "server-metrics.csv"
        self.logfile = root / "server.log"
        self.export = root / "export"
        self.export.mkdir()
        self.data = bytes((index * 37 + 11) & 255 for index in range(262144))
        (self.export / "payload.bin").write_bytes(self.data)
        (self.export / "rename-a.bin").write_bytes(b"rename payload\n")
        (self.export / "rename-b.bin").unlink(missing_ok=True)
        token_path = root / "token"
        token_path.write_bytes(os.urandom(32) + b"\n")
        token_path.chmod(0o600)
        self.token = token_path.read_bytes().rstrip(b"\r\n")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = os.environ.copy()
        env["VBAURFS_METRICS"] = "1"
        env["VBAURFS_METRICS_FILE"] = str(self.metrics)
        self.argv = [self.binary, "--listen", "127.0.0.1:%d" % self.port,
                     "--export", str(self.export), "--auth-token-file", str(token_path),
                     "--workers", str(workers), "--tcp-send-buffer", "4096"]
        (root / "server-argv.json").write_text(json.dumps(self.argv) + "\n")
        self.log = self.logfile.open("wb")
        try:
            self.process = subprocess.Popen(self.argv, stdout=self.log,
                                            stderr=subprocess.STDOUT, env=env)
        except Exception:
            self.log.close()
            raise
        deadline = time.monotonic() + 5
        while True:
            try:
                probe = Rpc(self.port, self.token)
                probe.close()
                break
            except ConnectionRefusedError:
                if self.process.poll() is not None:
                    self.log.close()
                    raise RuntimeError("server exited during startup")
                if time.monotonic() >= deadline:
                    self.stop()
                    raise RuntimeError("server did not become ready")
                time.sleep(0.01)

    def connect(self):
        return Rpc(self.port, self.token)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            result = self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
            raise RuntimeError("server did not stop cleanly after SIGTERM")
        finally:
            self.log.close()
        if result != 0:
            raise RuntimeError("server exited with status %d" % result)
        text = self.logfile.read_text(errors="replace")
        for marker in ("ERROR: AddressSanitizer", "runtime error:"):
            if marker in text:
                raise RuntimeError("sanitizer diagnostic in server.log: " + marker)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.stop()
        except Exception as error:
            if exc is None:
                raise
            print("server teardown also failed: %s" % error, file=sys.stderr)
            print(self.logfile.read_text(errors="replace"), file=sys.stderr)
        return False


def metric_totals(path):
    values = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(",")
        if fields[0] == "counter":
            values[fields[1]] = int(fields[3])
    return values


def metric_summaries(path):
    values = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(",")
        if fields[0] == "summary":
            values[fields[1]] = {
                "count": int(fields[2]), "total": int(fields[3]),
                "min": int(fields[4]), "max": int(fields[5])
            }
    return values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    root = Path(args.out).resolve()
    if root.exists():
        raise RuntimeError("output directory already exists: %s" % root)
    root.mkdir(parents=True)
    checks = []
    with Server(args.server, root) as server:
        # The first error frame and idle rename fit the direct path exactly once.
        rpc = server.connect()
        status, payload = rpc.call(GETATTR, string_payload(b"missing"))
        assert status == 2 and payload == b"", "missing-file ENOENT was not preserved"
        status, payload = rpc.call(RENAME,
                                   string_payload(b"rename-a.bin") + string_payload(b"rename-b.bin") +
                                   struct.pack(">I", 0))
        assert status == 0 and payload == b"", "idle Rename reply failed"
        assert (server.export / "rename-b.bin").read_bytes() == b"rename payload\n"
        assert not (server.export / "rename-a.bin").exists()
        checks.append("idle Rename and negative GetAttr preserve reply/status")
        status, payload = rpc.call(OPEN, string_payload(b"payload.bin") + struct.pack(">i", 0))
        assert status == 0 and len(payload) == 8, "Open result is malformed"
        handle = struct.unpack(">Q", payload)[0]
        ids = [rpc.send(READFH, struct.pack(">QqI", handle, 0, len(server.data))),
               rpc.send(GETATTR, string_payload(b"missing")),
               rpc.send(GETATTR, string_payload(b""))]
        status, payload = rpc.receive(ids[0], READFH)
        assert status == 0 and payload == server.data, "large ReadFH payload was altered"
        status, payload = rpc.receive(ids[1], GETATTR)
        assert status == 2 and payload == b"", "queued ENOENT was not preserved"
        status, payload = rpc.receive(ids[2], GETATTR)
        assert status == 0 and len(payload) == 88, "queued GetAttr was not preserved"
        assert rpc.call(RELEASE, struct.pack(">Q", handle))[0] == 0
        rpc.close()
        checks.append("large ReadFH and two following small replies remain ordered and intact")

        # A 64 KiB response cannot fit this constrained send buffer in one
        # nonblocking sendmsg. Delay reading so its saved tail has to be drained.
        rpc = server.connect()
        status, payload = rpc.call(OPEN, string_payload(b"payload.bin") + struct.pack(">i", 0))
        assert status == 0 and len(payload) == 8
        handle = struct.unpack(">Q", payload)[0]
        ids = [rpc.send(READFH, struct.pack(">QqI", handle, 0, 65536)),
               rpc.send(GETATTR, string_payload(b""))]
        time.sleep(0.1)
        status, payload = rpc.receive(ids[0], READFH)
        assert status == 0 and payload == server.data[:65536], "partial ReadFH was not reconstructed"
        status, payload = rpc.receive(ids[1], GETATTR)
        assert status == 0 and len(payload) == 88, "frame after a partial tail was corrupted"
        assert rpc.call(RELEASE, struct.pack(">Q", handle))[0] == 0
        rpc.close()
        checks.append("partial 64 KiB ReadFH tail and following GetAttr remain byte-exact")

        rpc = server.connect()
        status, payload = rpc.call(OPEN, string_payload(b"payload.bin") + struct.pack(">i", 0))
        assert status == 0 and len(payload) == 8
        handle = struct.unpack(">Q", payload)[0]
        rpc.send(READFH, struct.pack(">QqI", handle, 0, 65536))
        rpc.close()
        rpc = server.connect()
        status, payload = rpc.call(GETATTR, string_payload(b""))
        assert status == 0 and len(payload) == 88, "fresh connection after a mid-frame close failed"
        rpc.close()
        checks.append("disconnect during a response leaves a healthy listener and fresh session")

    # Four workers must sustain a 96 MiB response backlog behind a client
    # that submits every read before draining any response. Responses may be
    # completed by different workers, so match frames by request ID rather
    # than imposing a worker-completion FIFO order.
    contention_root = root / "contention"
    contention_root.mkdir()
    read_size = 65536
    read_count = 1536
    drain_delay = 0.5
    with Server(args.server, contention_root, workers=4) as contention_server:
        rpc = contention_server.connect()
        status, payload = rpc.call(OPEN, string_payload(b"payload.bin") + struct.pack(">i", 0))
        assert status == 0 and len(payload) == 8
        handle = struct.unpack(">Q", payload)[0]
        expected = {}
        for index in range(read_count):
            offset = (index % 4) * read_size
            request_id = rpc.send(READFH, struct.pack(">QqI", handle, offset, read_size))
            expected[request_id] = contention_server.data[offset:offset + read_size]
        assert len(expected) == read_count
        assert sum(map(len, expected.values())) == 96 * 1024 * 1024
        time.sleep(drain_delay)
        received = set()
        for _ in range(read_count):
            opcode, request_id, status, payload = rpc.receive_frame()
            assert request_id in expected, "unexpected or duplicate ReadFH request ID"
            assert request_id not in received, "duplicate ReadFH response"
            assert opcode == READFH, "wrong opcode in contended response"
            assert status == 0, "contended ReadFH returned an error"
            assert len(payload) == read_size, "contended ReadFH byte count changed"
            assert payload == expected[request_id], "contended ReadFH payload was altered"
            received.add(request_id)
        assert received == set(expected), "one or more ReadFH responses were lost"
        status, payload = rpc.call(GETATTR, string_payload(b""))
        assert status == 0 and len(payload) == 88, "post-contention metadata request failed"
        assert rpc.call(RELEASE, struct.pack(">Q", handle))[0] == 0
        rpc.close()
        checks.append("four workers preserve all 1536 unordered 64 KiB ReadFH replies (96 MiB)")
        checks.append("post-contention GetAttr and Release succeed on the same connection")
    contention_counters = metric_totals(contention_server.metrics)
    contention_summaries = metric_summaries(contention_server.metrics)
    read_direct = "server.response.ReadFH.direct_frames"
    read_partial = "server.response.ReadFH.direct_partial_frames"
    enqueued = "server.response.enqueued"
    queue_depth = contention_summaries.get("server.response.queue_depth")
    queue_wait = contention_summaries.get("server.response.enqueue_to_dequeue_ns")
    assert contention_counters.get(read_direct, 0) > 0, "contention bypassed the direct path"
    assert contention_counters.get(enqueued, 0) > 0, "no responses used the bounded queue"
    assert queue_depth is not None and queue_depth["max"] >= 256, \
        "the bounded response queue did not accumulate a substantial backlog"
    assert queue_wait is not None and queue_wait["count"] > 0 and queue_wait["max"] > 0, \
        "no queued response experienced measurable backpressure delay"
    assert contention_counters.get("server.response.enqueue_deadline_drop", 0) == 0, \
        "backpressure caused a response deadline drop"
    assert contention_counters.get("server.response.ReadFH.direct_send_errors", 0) == 0, \
        "direct response send error occurred"
    contention_partial = contention_counters.get(read_partial, 0)
    contention_tails = contention_counters.get("server.response.direct_tail_frames", 0)
    assert contention_partial > 0, "contention did not exercise a partial direct frame"
    assert contention_tails == contention_partial, \
        "not every saved partial-response tail was drained"
    checks.append("contention produced direct sends, a deep response backlog, and measurable queue delays")
    checks.append("every partial response tail in the contention scenario drained exactly once")

    counters = metric_totals(server.metrics)
    direct = "server.response.Rename.direct_frames"
    attrs = "server.response.GetAttr.direct_frames"
    partial = "server.response.ReadFH.direct_partial_frames"
    tails = "server.response.direct_tail_frames"
    assert counters.get(direct, 0) == 1, "idle Rename did not take direct path exactly once"
    # One initial missing-path direct response and one final fresh-session
    # direct response. Both pipelined GetAttrs must have remained queued.
    assert counters.get(attrs, 0) == 2, "pipelined GetAttr bypassed a nonempty response stream"
    assert counters.get(partial, 0) >= 1, "constrained socket did not exercise a partial direct frame"
    # direct_partial_frames counts prefixes, including the final scenario's
    # deliberately disconnected response. direct_tail_frames counts only tails
    # fully drained before disconnect; it is not a still-queued-frame gauge.
    drained = counters.get(tails, 0)
    assert 0 < drained <= counters[partial], "the completed partial-frame tail was not drained"
    observation = {
        "event": counters[direct], "getattr_direct_frames": counters[attrs],
        "partial_direct_frames": counters[partial], "tail_frames": drained,
        "disconnected_partial_frames": counters[partial] - drained
    }
    contention_observation = {
        "readfh_direct_frames": contention_counters[read_direct],
        "readfh_direct_partial_frames": contention_partial,
        "direct_tail_frames": contention_tails,
        "readfh_direct_would_block": contention_counters.get(
            "server.response.ReadFH.direct_would_block", 0),
        "responses_enqueued": contention_counters[enqueued],
        "queue_depth": queue_depth,
        "enqueue_to_dequeue_ns": contention_summaries.get(
            "server.response.enqueue_to_dequeue_ns"),
        "enqueue_deadline_drop": contention_counters.get(
            "server.response.enqueue_deadline_drop", 0),
        "readfh_direct_send_errors": contention_counters.get(
            "server.response.ReadFH.direct_send_errors", 0)
    }
    report = {
        "status": "ok", "protocol": VERSION, "checks": checks,
        "server_binary": server.binary,
        "server_sha256": hashlib.sha256(Path(server.binary).read_bytes()).hexdigest(),
        "metrics": observation,
        "metrics_sha256": hashlib.sha256(server.metrics.read_bytes()).hexdigest(),
        "contention": {
            "workers": 4, "read_requests": read_count,
            "read_payload_bytes": read_size,
            "total_read_payload_bytes": read_count * read_size,
            "initial_drain_delay_seconds": drain_delay,
            "responses_verified": read_count,
            "server_argv": contention_server.argv,
            "metrics": contention_observation,
            "metrics_sha256": hashlib.sha256(contention_server.metrics.read_bytes()).hexdigest()
        }
    }
    (root / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps(report, indent=2, sort_keys=True))


def termination(signal_number, frame):
    raise SystemExit(128 + signal_number)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, termination)
    signal.signal(signal.SIGHUP, termination)
    signal.signal(signal.SIGINT, termination)
    main()
