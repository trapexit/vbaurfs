#!/usr/bin/env bash
# Regression guard for the malformed-frame DoS (server.cpp dispatch_request
# catch-chain). A single wire frame whose payload is too short for the opcode
# to decode used to throw a plain std::runtime_error ("short protocol read")
# out of BufferReader; dispatch_request caught only RpcError +
# std::invalid_argument, serve_request called dispatch_request outside its own
# try, and worker_loop had no catch — so the exception unwound off the worker
# thread into std::terminate and crashed the whole multi-tenant server.
#
# The fix adds a catch(const std::exception&)/catch(...) catch-all to
# dispatch_request that turns any decode failure into an EIO error reply. This
# script proves it end-to-end: open a connection, send the client handshake,
# consume the handshake ACK, send a valid Hello, then a malformed GetAttr
# (opcode 2, ZERO payload), and
# assert the server is still alive afterward.
#
# Exit 0 = server survived and returned an error reply for the malformed frame.
# Exit 1 = server died or the probe did not exercise the malformed frame.
set -euo pipefail

SERVER="${VBAURFS_SERVER:-./build/vbaurfs-server}"
PORT="${VBAURFS_TEST_PORT:-$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)}"
AUTH_TOKEN="malformed-frame-shared-secret"
TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
RUN_DIR="$TEST_ROOT/malformed-frame-$$-$PORT"
EXPORT="$RUN_DIR/export"
AUTH_FILE="$RUN_DIR/auth-token"
SRVLOG="$RUN_DIR/server.log"
SPID=
cleanup(){
  if [[ -n "$SPID" ]]; then
    kill -TERM "$SPID" 2>/dev/null || true
    sleep 0.1
    kill -9 "$SPID" 2>/dev/null || true
    wait "$SPID" 2>/dev/null || true
  fi
  rm -rf "$RUN_DIR" 2>/dev/null || true
  rmdir "$TEST_ROOT" 2>/dev/null || true
}
trap cleanup EXIT

[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found/executable: $SERVER" >&2; exit 2; }

rm -rf "$RUN_DIR"
mkdir -p "$EXPORT"
printf '%s' "$AUTH_TOKEN" > "$AUTH_FILE"
chmod 600 "$AUTH_FILE"
"$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" --auth-token-file "$AUTH_FILE" >"$SRVLOG" 2>&1 &
SPID=$!
for _ in $(seq 1 40); do grep -q exporting "$SRVLOG" 2>/dev/null && break; sleep 0.25; done
kill -0 "$SPID" 2>/dev/null || { echo "FAIL: server did not start" >&2; cat "$SRVLOG" >&2; exit 2; }

# Use valid forwarded credentials for the protocol; filesystem operations run
# with the server process privileges, so malformed payload decoding should
# still happen before any syscall-specific error can mask it.
WIRE_UID=$(id -u)
WIRE_GID=$(id -g)
echo "## server up (pid $SPID); sending Hello then malformed GetAttr (payload_size=0) as uid=$WIRE_UID gid=$WIRE_GID"

python3 - "$PORT" "$WIRE_UID" "$WIRE_GID" "$AUTH_FILE" <<'PY'
import socket, struct, sys
port = int(sys.argv[1]); uid = int(sys.argv[2]); gid = int(sys.argv[3])
with open(sys.argv[4], "rb") as f:
    token = f.read().rstrip(b"\r\n")
VERSION = 15

def frame(opcode, payload=b"", rid=1):
    # 32-byte big-endian header: magic, version, opcode, request_id, status,
    # payload_size, uid, gid — then payload.
    return struct.pack(">IHHQiIII", 0x56424155, VERSION, opcode, rid, 0,
                       len(payload), uid, gid) + payload

s = socket.create_connection(("127.0.0.1", port), timeout=5)
s.settimeout(2)

# Fixed connection handshake: magic "VBAH", protocol version, reserved
# flags, a non-zero client instance id, and the shared-secret auth token.
s.sendall(struct.pack(">IHHQQI", 0x56424148, VERSION, 0,
                      0x0102030405060708,
                      0x1112131415161718,
                      len(token)) + token)

# Consume the 8-byte handshake ACK: [magic:4][version:2][status:2] (protocol v9).
ack = b""
while len(ack) < 8:
    chunk = s.recv(8 - len(ack))
    if not chunk:
        raise RuntimeError("handshake ack truncated (server rejected handshake?)")
    ack += chunk
amagic, aver, astatus = struct.unpack(">IHH", ack)
if amagic != 0x56424148 or astatus != 0:
    raise RuntimeError(f"handshake rejected: status={astatus} server_version={aver}")

# 0) Handshake rejection probes: version mismatch, bad token, and bad magic
#    must produce the documented ACK statuses (1, 2, and close-without-ack
#    respectively) on separate connections before the main probe runs.
def _probe_rejection(port, token, version=VERSION, magic=0x56424148,
                      expect_status=None, expect_eof=False):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(2)
    try:
        s.sendall(struct.pack(">IHHQQI", magic, version, 0,
                              0x0102030405060708,
                              0x1112131415161718,
                              len(token)) + token)
        if expect_eof:
            try:
                chunk = s.recv(8)
            except ConnectionResetError:
                # The server closes with our token bytes still unread, so the
                # kernel may send RST instead of FIN; both mean "no ack".
                chunk = b""
            if chunk != b"":
                raise RuntimeError(f"bad-magic handshake got {chunk!r}, expected close")
            return
        ack = b""
        while len(ack) < 8:
            chunk = s.recv(8 - len(ack))
            if not chunk:
                raise RuntimeError("handshake ack truncated (server rejected handshake?)")
            ack += chunk
        amagic, aver, astatus = struct.unpack(">IHH", ack)
        if amagic != 0x56424148:
            raise RuntimeError(f"bad ack magic: {amagic:#x}")
        if astatus != expect_status:
            raise RuntimeError(f"expected ack status {expect_status}, got {astatus}")
        print(f"   handshake rejection probe ok: status={astatus} server_version={aver}")
    finally:
        s.close()

_probe_rejection(port, token, version=VERSION - 1,
                 expect_status=1)
_probe_rejection(port, b"wrong-token", expect_status=2)
_probe_rejection(port, token, magic=0xDEADBEEF, expect_eof=True)
print("   handshake rejection probes passed")

# 1) Valid Hello (opcode 1) -> baseline the connection.
s.sendall(frame(1, b""))
hello = s.recv(256)
if len(hello) < 20:
    raise RuntimeError(f"Hello reply too short: {len(hello)} bytes")
st = struct.unpack('>i', hello[16:20])[0]
print(f"   Hello reply: {len(hello)} bytes status={st}")
if st != 0:
    raise RuntimeError(f"Hello returned unexpected status {st}")

# 2) Malformed GetAttr (opcode 2, ZERO payload) -> decode_path/string_view
#    throws std::runtime_error. With the fix this returns an EIO error reply;
#    without it the server process aborts.
s.sendall(frame(2, b"", rid=2))
r = s.recv(256)
if len(r) < 20:
    raise RuntimeError(f"malformed-GetAttr reply too short: {len(r)} bytes")
st = struct.unpack('>i', r[16:20])[0]
print(f"   malformed-GetAttr reply: {len(r)} bytes status={st} (handled)")
if st != 5:
    raise RuntimeError(f"malformed-GetAttr returned status {st}, expected EIO (5)")
s.close()
PY

sleep 0.5
if kill -0 "$SPID" 2>/dev/null; then
  echo "## PASS: server still alive — malformed frame handled gracefully"
  exit 0
fi
echo "## FAIL: server process DIED — malformed-frame DoS has regressed" >&2
tail -6 "$SRVLOG" >&2
exit 1
