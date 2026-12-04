#!/usr/bin/env bash
# Client-handshake deadline probe: the client's handshake send + ack-wait
# must be bounded by an absolute ~10 s deadline (connection_pool.cpp
# _send_client_handshake). This probe starts a MOCK server (a Python
# socket listener) that accepts connections but never speaks, and asserts
# the real client binary fails within a bounded window (~15 s) instead of
# hanging forever.
#
# This pins the wire-level behavior the unit suite cannot (the test binary
# links only common.o; _send_client_handshake lives in connection_pool.cpp).
#
# Exit 0 = client failed bounded; exit 1 = client hung or exited 0.
set -euo pipefail

CLIENT="${VBAURFS_CLIENT:-./build/vbaurfs-client}"
[[ -x "$CLIENT" ]] || { echo "FAIL: client binary not found: $CLIENT" >&2; exit 2; }
command -v python3 > /dev/null 2>&1 || { echo "FAIL: python3 required" >&2; exit 2; }

PORT=$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)

OUT_DIR=$(mktemp -d /tmp/vbaurfs-hs-deadline.XXXXXX)
MOCK_PID=""
CLIENT_PID=""
cleanup() {
  if [ -n "$MOCK_PID" ]; then
    kill "$MOCK_PID" 2> /dev/null || true
  fi
  if [ -n "$CLIENT_PID" ]; then
    kill "$CLIENT_PID" 2> /dev/null || true
    wait "$CLIENT_PID" 2> /dev/null || true
  fi
  rm -rf "$OUT_DIR"
}
trap cleanup EXIT

# Mock server: accept connections and never send a byte (live-but-silent).
python3 - "$PORT" > "$OUT_DIR/mock.log" 2>&1 <<'PY' &
import socket, sys, time
port = int(sys.argv[1])
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(8)
end = time.time() + 60
while time.time() < end:
    try:
        srv.settimeout(max(0.1, end - time.time()))
        conn, _ = srv.accept()
        # Hold the connection open, never reply.
        conn.settimeout(max(0.1, end - time.time()))
        try:
            conn.recv(4096)
        except Exception:
            pass
    except socket.timeout:
        break
PY
MOCK_PID=$!

# CT-009 / PR-053: a blind sleep can let the probe pass vacuously - if the
# mock is not yet accepting, the client fails instantly with ECONNREFUSED,
# which satisfies the exit!=0 check without exercising the deadline. Poll
# until the mock actually accepts connections before starting the client.
MOCK_READY=0
for _ in $(seq 1 50); do
  if python3 -c "import socket; socket.create_connection(('127.0.0.1', $PORT), timeout=0.2).close()" 2> /dev/null; then
    MOCK_READY=1
    break
  fi
  sleep 0.1
done
if [ "$MOCK_READY" -ne 1 ]; then
  echo "FAIL: mock server never became ready in 5s" >&2
  exit 1
fi

MOUNT="$OUT_DIR/mnt"
mkdir -p "$MOUNT"
TOKEN_FILE="$OUT_DIR/token"
printf 'handshake-deadline-test-token\n' > "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"

START=$(date +%s)
CLIENT_EXIT=""
"$CLIENT" --server "127.0.0.1:$PORT" \
         --mount "$MOUNT" \
         --auth-token-file "$TOKEN_FILE" \
         --foreground > "$OUT_DIR/client.log" 2>&1 &
CLIENT_PID=$!

# The client must fail on its own within the bounded window. The handshake
# deadline is ~10 s; allow generous headroom but detect a hang.
for _ in $(seq 1 30); do
  if ! kill -0 "$CLIENT_PID" 2> /dev/null; then
    CLIENT_EXIT=0
    wait "$CLIENT_PID" 2> /dev/null || CLIENT_EXIT=$?
    break
  fi
  sleep 1
done
END=$(date +%s)
ELAPSED=$((END - START))

if [ -z "$CLIENT_EXIT" ]; then
  echo "FAIL: client still running after ${ELAPSED}s (handshake not bounded)" >&2
  kill "$CLIENT_PID" 2> /dev/null || true
  wait "$CLIENT_PID" 2> /dev/null || true
  CLIENT_PID=""
  exit 1
fi

if [ "$CLIENT_EXIT" = "0" ]; then
  echo "FAIL: client exited 0 against a silent server" >&2
  exit 1
fi

# CT-009 / PR-053: the exit!=0 check alone is satisfiable by an instant
# ECONNREFUSED, which would mean the probe never exercised the deadline.
# Assert the failure is the genuine handshake-ack timeout AND that it took
# real time (the handshake deadline is ~10s; ECONNREFUSED fails in <1s).
if ! grep -q 'timed out waiting for server handshake ack' "$OUT_DIR/client.log"; then
  echo "FAIL: client failure was not the handshake-ack timeout (see $OUT_DIR/client.log)" >&2
  exit 1
fi
if [ "$ELAPSED" -lt 5 ]; then
  echo "FAIL: client failed after only ${ELAPSED}s - not the ~10s handshake deadline (vacuous pass)" >&2
  exit 1
fi

if [ "$ELAPSED" -gt 25 ]; then
  echo "FAIL: client took ${ELAPSED}s to fail (expected within the ~10s handshake bound)" >&2
  exit 1
fi

echo "PASS: client failed bounded (exit $CLIENT_EXIT after ${ELAPSED}s against a live-but-silent server)"
echo "--- client log:"
cat "$OUT_DIR/client.log"
