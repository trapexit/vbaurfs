import hashlib, json, os, platform, secrets, shlex, statistics, struct, subprocess, time
from pathlib import Path

# OpenSSH SFTP protocol v3; one outstanding write per measured RTT.
# This isolates protocol/SSH/native-server latency, not FUSE behavior.
count = 4096
body = b"R" * 4096
host = "iml39.nyp-lab.ms.com"
remote = "/dev/shm/vbaurfs-sftp-ack-%d-%s" % (os.getpid(), secrets.token_hex(4))
remote_file = remote + "/writes.bin"
probe = None
created = False

def exact(stream, length):
    result = bytearray()
    while len(result) < length:
        chunk = stream.read(length - len(result))
        if not chunk:
            raise RuntimeError("unexpected EOF from SFTP server")
        result.extend(chunk)
    return bytes(result)

def packet(kind, payload):
    return struct.pack(">IB", len(payload) + 1, kind) + payload

def field(value):
    return struct.pack(">I", len(value)) + value

def receive():
    size = struct.unpack(">I", exact(probe.stdout, 4))[0]
    if size < 1 or size > 1048576:
        raise RuntimeError("invalid SFTP frame size")
    frame = exact(probe.stdout, size)
    return frame[0], frame[1:]

def request(kind, payload):
    start = time.perf_counter_ns()
    probe.stdin.write(packet(kind, payload))
    reply_kind, reply = receive()
    if reply_kind != 101 or len(reply) < 8 or struct.unpack(">I", reply[:4])[0] != struct.unpack(">I", payload[:4])[0]:
        raise RuntimeError("unexpected SFTP response")
    status = struct.unpack(">I", reply[4:8])[0]
    if status != 0:
        raise RuntimeError("SFTP server status=%d" % status)
    return time.perf_counter_ns() - start

rus = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
try:
    prepared = subprocess.run(rus + ["mkdir -m 700 %s" % shlex.quote(remote)], capture_output=True, text=True, timeout=20)
    if prepared.returncode != 0:
        raise RuntimeError(prepared.stderr)
    created = True
    probe = subprocess.Popen(rus + ["exec /usr/libexec/openssh/sftp-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    probe.stdin.write(packet(1, struct.pack(">I", 3)))
    kind, version = receive()
    if kind != 2 or struct.unpack(">I", version[:4])[0] != 3:
        raise RuntimeError("SFTP version negotiation failed")
    flags = 2 | 8 | 32  # SSH_FXF_WRITE | CREAT | EXCL
    probe.stdin.write(packet(3, struct.pack(">I", 1) + field(remote_file.encode()) + struct.pack(">II", flags, 0)))
    kind, opened = receive()
    if kind != 102 or struct.unpack(">I", opened[:4])[0] != 1:
        raise RuntimeError("SFTP open failed: %r" % (opened,))
    handle_len = struct.unpack(">I", opened[4:8])[0]
    handle = opened[8:8 + handle_len]
    timings = []
    for i in range(count + 64):
        payload = struct.pack(">I", i + 100) + field(handle) + struct.pack(">Q", i * len(body)) + field(body)
        elapsed = request(6, payload)
        if i >= 64:
            timings.append(elapsed)
    request(4, struct.pack(">I", 1) + field(handle))
    probe.stdin.close()
    stdout = probe.stdout.read()
    stderr = probe.stderr.read()
    rc = probe.wait(timeout=15)
    if rc != 0:
        raise RuntimeError("SFTP server exit=%d stderr=%r" % (rc, stderr))
    expected = hashlib.sha256(body * (count + 64)).hexdigest()
    verification = subprocess.run(rus + ["stat -c '%%s' %s; sha256sum %s" % (remote_file, remote_file)], capture_output=True, text=True, timeout=30)
    lines = verification.stdout.splitlines()
    if verification.returncode != 0 or len(lines) != 2:
        raise RuntimeError("server content verification failed: " + verification.stdout + verification.stderr)
    verified_bytes = int(lines[0])
    verified_hash = lines[1].split()[0]
    assert verified_bytes == len(body) * (count + 64)
    assert verified_hash == expected
    ordered = sorted(timings)
    report = {"kind": "One-outstanding OpenSSH SFTP sequential write/status-ack, no FUSE", "controller_host": platform.node(), "sftp_server": host, "request_bytes": len(body), "measured_writes": count, "warmup": 64, "protocol_version": 3, "rtt_ns": timings, "summary_ns": {"min": min(timings), "median": statistics.median(timings), "mean": statistics.mean(timings), "p95": ordered[int(.95 * count) - 1], "max": max(timings)}, "verified_bytes": verified_bytes, "verified_sha256": verified_hash, "server_exit": rc, "epoch_ns": time.time_ns()}
    output = Path(os.environ["VBAURFS_PROBE_DIR"]) / "sftp-write-ack-4k.json"
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "rtt_ns"}, indent=2))
    print("evidence", output)
finally:
    if probe is not None and probe.poll() is None:
        probe.terminate()
        try:
            probe.wait(timeout=5)
        except subprocess.TimeoutExpired:
            probe.kill()
            probe.wait(timeout=5)
    if created:
        cleanup = subprocess.run(rus + ["rm -rf -- %s" % shlex.quote(remote)], capture_output=True, text=True, timeout=25)
        if cleanup.returncode != 0:
            raise RuntimeError("owned SFTP fixture cleanup failed: " + cleanup.stderr)
