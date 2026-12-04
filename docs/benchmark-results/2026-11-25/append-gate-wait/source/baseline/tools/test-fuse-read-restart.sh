#!/usr/bin/env bash
# FUSE read-restart probe: an idle client survives a stopped/continued
# process. Pins the vendored libfuse fix that sizes /dev/fuse receive
# buffers for the configured max_pages BEFORE INIT (fuse_session_loop_mt).
#
# Reader threads allocate a buffer and block in read() before INIT. INIT
# advertises max_write = --fuse-max-pages * pagesize; idle readers (with the
# default read spin, every reader but the hot one) stay blocked on their
# pre-INIT buffer. SIGSTOP/SIGCONT (or a ptrace attach such as strace)
# restarts each blocked read, and the kernel re-checks the buffer against the
# negotiated max_write: an undersized buffer gets EINVAL, the worker logs
# "error reading from /dev/fuse" and the session ends (mount gone,
# "Transport endpoint is not connected").
#
# Per leg: mount, then STOP/CONT the idle client 10 times straight away,
# stating through the mount after each cycle. The client must stay alive
# and mounted, every stat must succeed, and the log must not contain
# "error reading". Legs cover the default read spin and --fuse-read-spin-us 0.
#
# Exit 0 = all legs survived; 1 = mount died; 77 = FUSE unavailable.
set -euo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
[[ -x "$CLIENT" ]] || { echo "FAIL: client binary not found: $CLIENT" >&2; exit 2; }
FUSERMOUNT=""
if command -v fusermount3 > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount3)
elif command -v fusermount > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount)
else
  echo "skip: no fusermount3/fusermount found" >&2
  exit 77
fi
if [[ ! -e /dev/fuse ]]; then
  echo "skip: /dev/fuse not available" >&2
  exit 77
fi

PORT=$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)

TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
RUN_DIR="$TEST_ROOT/fuse-read-restart-$$-$PORT"
EXPORT="$RUN_DIR/export"
AUTH_FILE="$RUN_DIR/auth-token"
MOUNT="$RUN_DIR/mnt"
mkdir -p "$EXPORT" "$MOUNT"
printf 'fuse-read-restart-secret\n' > "$AUTH_FILE"
chmod 600 "$AUTH_FILE"
printf 'payload\n' > "$EXPORT/f"

SRV_PID=""
CLI_PID=""
MOUNTED=0
cleanup() {
  if [[ -n "$CLI_PID" ]]; then
    kill -CONT "$CLI_PID" 2>/dev/null || true
  fi
  if [[ "$MOUNTED" = 1 ]]; then
    "$FUSERMOUNT" -uz "$MOUNT" 2>/dev/null || true
  fi
  if [[ -n "$CLI_PID" ]]; then
    kill -9 "$CLI_PID" 2>/dev/null || true
    wait "$CLI_PID" 2>/dev/null || true
  fi
  if [[ -n "$SRV_PID" ]]; then
    kill -9 "$SRV_PID" 2>/dev/null || true
    wait "$SRV_PID" 2>/dev/null || true
  fi
  rm -rf "$RUN_DIR" 2>/dev/null || true
  rmdir "$TEST_ROOT" 2>/dev/null || true
}
trap cleanup EXIT

"$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" \
          --auth-token-file "$AUTH_FILE" > "$RUN_DIR/server.log" 2>&1 &
SRV_PID=$!
for _ in $(seq 1 40); do
  grep -q exporting "$RUN_DIR/server.log" 2>/dev/null && break
  sleep 0.25
done
grep -q exporting "$RUN_DIR/server.log" \
  || { echo "FAIL: server did not start" >&2; cat "$RUN_DIR/server.log" >&2; exit 2; }

run_leg() { # $1 = leg label, extra client args after
  local leg="$1"; shift
  local log="$RUN_DIR/client-$leg.log"
  "$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" \
            --auth-token-file "$AUTH_FILE" --foreground \
            --attr-timeout 0 --entry-timeout 0 "$@" > "$log" 2>&1 &
  CLI_PID=$!
  for _ in $(seq 1 40); do
    if mountpoint -q "$MOUNT" 2>/dev/null; then MOUNTED=1; break; fi
    kill -0 "$CLI_PID" 2>/dev/null || break
    sleep 0.25
  done
  [[ "$MOUNTED" = 1 ]] \
    || { echo "FAIL: client did not mount (leg $leg)" >&2; cat "$log" >&2; exit 2; }

  # No warm-up: right after INIT almost every reader is still parked on the
  # buffer it allocated before INIT (a reader that has served a request has
  # re-allocated at the post-INIT size), so the first cycle is the sharpest.
  local cycle
  for cycle in $(seq 1 10); do
    # Idle readers are parked in read(); STOP/CONT restarts every one.
    kill -STOP "$CLI_PID"
    sleep 0.2
    kill -CONT "$CLI_PID"
    sleep 0.2
    if ! timeout 10 stat "$MOUNT/f" > /dev/null 2>&1; then
      echo "FAIL: stat after STOP/CONT cycle $cycle failed (leg $leg)" >&2
      cat "$log" >&2
      exit 1
    fi
  done
  if ! kill -0 "$CLI_PID" 2>/dev/null; then
    echo "FAIL: client exited after STOP/CONT (leg $leg)" >&2
    cat "$log" >&2
    exit 1
  fi
  if grep -q "error reading" "$log"; then
    echo "FAIL: FUSE reader failed after STOP/CONT (leg $leg)" >&2
    cat "$log" >&2
    exit 1
  fi
  echo "PASS: fuse reads restarted cleanly after 10 STOP/CONT cycles ($leg)"

  "$FUSERMOUNT" -u "$MOUNT" 2>/dev/null || "$FUSERMOUNT" -uz "$MOUNT" 2>/dev/null || true
  MOUNTED=0
  wait "$CLI_PID" 2>/dev/null || true
  CLI_PID=""
}

run_leg default-spin
run_leg spin-0 --fuse-read-spin-us 0

echo "ALL PASS"
