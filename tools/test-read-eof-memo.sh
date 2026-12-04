#!/usr/bin/env bash
# Regression tests for read EOF memoization.
#
# The client remembers a short server read (server pread returned fewer
# bytes than requested) as "the file ends at that offset" and answers the
# kernel's follow-up EOF-probe read locally, with 0 bytes, without an RPC.
# The memo must be dropped whenever the read buffer is invalidated (any
# local or remote mutation, any reopen).
#
# Legs:
#   1. EOF memoization answers the follow-up read locally AND the byte
#      count is exact (no premature EOF on any file, incl. exactly
#      request-size files where the next read is the probe).
#   2. Same-mount coherence: read to EOF, append through a second fd,
#      read past the old EOF through the first fd: the new bytes must be
#      visible (the write invalidates the memo; the fallback short read
#      re-proofs EOF at the new end).
#   3. Mid-file short-prefetch safety (the seeded bug): with a read-ahead
#      size smaller than the kernel request, a full non-EOF prefetch
#      buffer must NOT be mistaken for EOF. Read a multi-MiB file whose
#      size is not a multiple of the read-ahead size and verify the byte
#      count and sha256.
#   4. Grown-remotely coherence: after reading to EOF on mount A, another
#      host-side process (the local export dir) grows the file; within
#      the trust window mount A may answer EOF locally (documented,
#      attr-timeout-bounded staleness), so this leg only asserts that
#      after the trust window expires (attr-timeout 0 = no memo, so use
#      a separate mount with --attr-timeout 1 --eof-trust-timeout 1 and
#      sleep past it) the new bytes appear.
#
# Mutant checks: removing the direct-path eof seed fails leg 1
# (RPC count doubles, counter client.read.eof_local stays 0); removing
# the invalidation of the memo in _invalidate_read_buffer_locked fails leg 2;
# comparing fetched_size against the wrong request size (chunk instead of
# the prefetch's _read_ahead_size) fails leg 3 with a truncated read.
#
# Pattern: tools/test-deferred-write-error.sh (skip-77 FUSE preflight).
set -uo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
[[ -x "$CLIENT" ]] || { echo "FAIL: client binary not found: $CLIENT" >&2; exit 2; }
if ! command -v python3 > /dev/null 2>&1; then
  echo "SKIP: python3 unavailable" >&2
  exit 77
fi
FUSERMOUNT=""
if command -v fusermount3 > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount3)
elif command -v fusermount > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount)
else
  echo "skip: no fusermount3/fusermount found" >&2
  exit 77
fi
if ! grep -qs "fuse$" /proc/filesystems; then
  echo "skip: no FUSE support" >&2
  exit 77
fi

TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
mkdir -p "$TEST_ROOT"
PORT="${VBAURFS_TEST_PORT:-$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)}"
RUN_DIR="$TEST_ROOT/eof-memo-$$-$PORT"
MOUNT="$RUN_DIR/mnt"
EXPORT="$RUN_DIR/export"
mkdir -p "$EXPORT" "$MOUNT" "$RUN_DIR"
AUTH_FILE="$RUN_DIR/token"

AUTH_TOKEN=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
printf '%s\n' "$AUTH_TOKEN" > "$AUTH_FILE"
chmod 600 "$AUTH_FILE"

SERVER_PID=""
CLI_PID=""
CLEANED=0

cleanup() {
  if [ "$CLEANED" -ne 0 ]; then
    return
  fi
  CLEANED=1
  if [ -n "$FUSERMOUNT" ] && [ -n "$MOUNT" ]; then
    "$FUSERMOUNT" -uz "$MOUNT" 2>/dev/null || true
  fi
  if [ -n "$CLI_PID" ]; then
    kill -TERM "$CLI_PID" 2>/dev/null || true
    wait "$CLI_PID" 2>/dev/null || true
  fi
  if [ -n "$SERVER_PID" ]; then
    kill -TERM "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$RUN_DIR" 2>/dev/null || true
  rmdir "$TEST_ROOT" 2>/dev/null || true
}
trap cleanup EXIT

start_server() {
  "$SERVER" --export "$EXPORT" --listen "127.0.0.1:$PORT" \
            --auth-token-file "$AUTH_FILE" --workers 4 \
            > "$RUN_DIR/server.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 40); do
    if kill -0 "$SERVER_PID" 2>/dev/null && grep -q "exporting" "$RUN_DIR/server.log" 2>/dev/null; then
      return 0
    fi
    sleep 0.25
  done
  return 1
}

start_client() { # $1 = tag, extra args after
  local tag="$1"; shift
  "$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" \
            --auth-token-file "$AUTH_FILE" --foreground "$@" \
            > "$RUN_DIR/client-$tag.log" 2>&1 &
  CLI_PID=$!
  for _ in $(seq 1 40); do
    if mountpoint -q "$MOUNT" 2>/dev/null; then return 0; fi
    kill -0 "$CLI_PID" 2>/dev/null || break
    sleep 0.25
  done
  return 1
}

stop_client() {
  local rc=0
  if [ -n "$CLI_PID" ]; then
    kill -TERM "$CLI_PID" 2>/dev/null || true
    wait "$CLI_PID" 2>/dev/null
    rc=$?
    CLI_PID=""
    if [ "$rc" -ne 0 ]; then
      echo "FAIL: client exited $rc during requested teardown" >&2
      for log in "$RUN_DIR"/client-*.log; do
        [ -f "$log" ] || continue
        echo "--- $log ---" >&2
        tail -n 80 "$log" >&2
      done
      fail "abnormal client shutdown"
    fi
  fi
  if [ -n "${VBAURFS_METRICS_FILE:-}" ] && [ ! -s "$VBAURFS_METRICS_FILE" ]; then
    fail "client did not write requested metrics CSV: $VBAURFS_METRICS_FILE"
  fi
  "$FUSERMOUNT" -uz "$MOUNT" 2>/dev/null || true
}

fail() {
  echo "FAIL: $*" >&2
  if [ -d "$RUN_DIR" ]; then
    for failure_log in "$RUN_DIR"/server.log "$RUN_DIR"/client-*.log; do
      [ -f "$failure_log" ] || continue
      echo "--- $failure_log ---" >&2
      tail -n 80 "$failure_log" >&2
    done
  fi
  exit 1
}
pass() { echo "PASS: $*"; }

# ---------------------------------------------------------------- fixtures
python3 - "$EXPORT" <<'PY'
import os,sys
export=sys.argv[1]
# 300 small files, sizes 1000..2197 (none a multiple of 1 MiB)
for i in range(300):
    with open(os.path.join(export,"f%03d"%i),"wb") as f:
        f.write(os.urandom(1000+i*3))
# one 4 MiB + 12345-byte file for the mid-file prefetch leg
with open(os.path.join(export,"bigfile"),"wb") as f:
    f.write(os.urandom((4<<20)+12345))
PY
[ $? -eq 0 ] || fail "fixture creation failed"

# ---------------------------------------------------------------- leg 1
start_server || fail "server did not start"
if ! start_client default --attr-timeout 1 --entry-timeout 1; then
  fail "client did not mount (leg 1)"
fi
out=$(python3 - "$MOUNT" <<'PY'
import os,sys,glob
mnt=sys.argv[1]
files=sorted(glob.glob(mnt+"/f*"))
total=0
for p in files:
    fd=os.open(p,os.O_RDONLY)
    got=0
    while True:
        d=os.read(fd,1<<20)
        if not d: break
        got+=len(d)
    expected=os.fstat(fd).st_size
    if got!=expected:
        print("TRUNCATED %s: got %d expected %d" % (p,got,expected))
        sys.exit(1)
    total+=got
    os.close(fd)
print("OK total=%d files=%d" % (total,len(files)))
PY
)
case "$out" in
  OK*) pass "leg 1: every file read to exact size (no premature EOF): $out" ;;
  *)   fail "leg 1: $out" ;;
esac
# Direct handles keep the follow-up EOF reads as client downcalls; a
# writeback-cache mount may instead answer them from zero-padded pages.
# These 50 sub-page files must yield 50 fused-open reads, 50 memo hits,
# and no separate ReadFH seed RPCs. The EOF memo remains responsible for the
# follow-up probe; the initial data proves the fused path was exercised.
# The direct-handle counter guard proves that this mode was actually used.
stop_client
METRICS="$RUN_DIR/client-metrics.csv"
rm -f "$METRICS"
VBAURFS_METRICS=1
VBAURFS_METRICS_FILE="$METRICS"
export VBAURFS_METRICS VBAURFS_METRICS_FILE
start_client metrics --direct-read --attr-timeout 5 --entry-timeout 1 \
  --eof-trust-timeout 5 --no-direct-write || fail "metrics remount failed"
MP="$MOUNT" EXP="$EXPORT" python3 - <<'PY'
import os,glob,sys
mnt=os.environ["MP"]
export=os.environ["EXP"]
for p in sorted(glob.glob(mnt+"/f*"))[:50]:
    fd=os.open(p,os.O_RDONLY)
    got=bytearray()
    while True:
        data=os.read(fd,1<<20)
        if not data:
            break
        got.extend(data)
    os.close(fd)
    with open(os.path.join(export,os.path.basename(p)),"rb") as expected:
        if got != expected.read():
            raise OSError("fused-open payload mismatch: "+p)
PY
# start_client made this client a direct shell child: wait for its teardown
# metrics dump before reading the completed CSV, not for an arbitrary sleep.
stop_client
unset VBAURFS_METRICS VBAURFS_METRICS_FILE
read_metric() { # $1 = row type, $2 = metric name, $3 = optional "zero"
  local kind="$1" name="$2" absent="${3:-missing}"
  awk -F, -v kind="$kind" -v name="$name" -v absent="$absent" '
    $1 == kind && $2 == name { value=$4; found=1; exit }
    END {
      if (!found) {
        if (absent == "zero") {
          print 0
          exit 0
        }
        exit 1
      }
      if (value !~ /^[0-9]+$/) {
        exit 1
      }
      print value
    }
  ' "$METRICS"
}
EOF_LOCAL=$(read_metric counter client.read.eof_local) || fail "leg 1: missing or invalid client.read.eof_local metric"
DIRECT_HANDLES=$(read_metric counter client.fuse.direct_io_handles) || fail "leg 1: missing or invalid client.fuse.direct_io_handles metric"
# ReadFH is a lazy counter: no row means this fused-read leg issued no such RPC.
# stop_client separately rejects a missing or empty requested metrics CSV.
READ_FH_REQUESTS=$(read_metric counter client.rpc.ReadFH.requests zero) || fail "leg 1: invalid client.rpc.ReadFH.requests metric"
OPEN_READ_REQUESTS=$(read_metric counter client.rpc.OpenReadFH.requests) || fail "leg 1: missing or invalid client.rpc.OpenReadFH.requests metric"
PREFETCH_BYTES=$(read_metric summary client.open.prefetch_bytes) || fail "leg 1: missing or invalid client.open.prefetch_bytes metric"
if [ "$DIRECT_HANDLES" -lt 1 ]; then
  fail "leg 1: no direct-IO handles; EOF counter proof did not use the intended path"
fi
if [ "$READ_FH_REQUESTS" -ne 0 ]; then
  fail "leg 1: fused small reads issued $READ_FH_REQUESTS redundant ReadFH requests"
fi
if [ "$OPEN_READ_REQUESTS" -ne 50 ] || [ "$PREFETCH_BYTES" -ne 53675 ]; then
  fail "leg 1: expected 50 fused reads totaling 53675 bytes, got $OPEN_READ_REQUESTS/$PREFETCH_BYTES"
fi
if [ "$EOF_LOCAL" -ne 50 ]; then
  fail "leg 1: expected 50 local EOF replies, got $EOF_LOCAL"
fi
pass "leg 1: 50 fused reads, zero ReadFH RPCs, and 50 local EOF replies (direct handles=$DIRECT_HANDLES)"

# ---------------------------------------------------------------- leg 2
start_client default --attr-timeout 1 --entry-timeout 1 || fail "client did not mount (leg 2)"
out=$(python3 - "$MOUNT" <<'PY'
import os,sys
p=sys.argv[1]+"/f000"
fd1=os.open(p,os.O_RDONLY)
size1=os.fstat(fd1).st_size
data=os.pread(fd1,1<<20,0)
assert len(data)==size1
# append through a second fd on the SAME mount
fd2=os.open(p,os.O_WRONLY|os.O_APPEND)
os.write(fd2,b"APPENDED-XYZ")
os.fsync(fd2)
os.close(fd2)
# read past the old EOF through the first fd
later=os.pread(fd1,64,size1)
os.close(fd1)
if not later.startswith(b"APPENDED-XYZ"):
    print("STALE-EOF got=%r" % later)
    sys.exit(1)
print("OK")
PY
)
case "$out" in
  OK*) pass "leg 2: append via second fd is visible after memoized EOF" ;;
  *)   fail "leg 2: $out" ;;
esac
stop_client

# ---------------------------------------------------------------- leg 3
# Vary the demand size with speculative reads outstanding. A short reply
# must be classified against the size of the issued RPC, not the next read.
start_client mixed --direct-read || fail "client did not mount (mixed read sizes)"
python3 - "$EXPORT/bigfile" "$MOUNT/bigfile" <<'PY' || fail "variable-size read returned wrong bytes or premature EOF"
import sys
with open(sys.argv[1], 'rb') as backend, open(sys.argv[2], 'rb', buffering=0) as mounted:
    for size in (131072, 131072, 131072, 1048576, 4096, 1048576, 131072, 1048576, 1048576):
        if mounted.read(size) != backend.read(size):
            raise SystemExit('mismatch at backend offset %d' % backend.tell())
    if mounted.read(1) != b'' or backend.read(1) != b'':
        raise SystemExit('unexpected data after EOF')
PY
pass "variable-size sequential reads match the backing file through EOF"
stop_client

start_client default --attr-timeout 1 --entry-timeout 1 \
  --read-ahead-size 262144 || fail "client did not mount (leg 3)"
out=$(python3 - "$EXPORT" "$MOUNT" <<'PY'
import os,sys,hashlib
export,mnt=sys.argv[1],sys.argv[2]
src=os.path.join(export,"bigfile")
h=hashlib.sha256()
with open(src,"rb") as f:
    for chunk in iter(lambda: f.read(1<<20),b""):
        h.update(chunk)
expect=h.hexdigest()
fd=os.open(mnt+"/bigfile",os.O_RDONLY)
h2=hashlib.sha256(); got=0
while True:
    d=os.read(fd,1<<20)
    if not d: break
    got+=len(d); h2.update(d)
os.close(fd)
if got!=(4<<20)+12345 or h2.hexdigest()!=expect:
    print("MISMATCH got=%d sha=%s" % (got,h2.hexdigest()))
    sys.exit(1)
print("OK")
PY
)
case "$out" in
  OK*) pass "leg 3: 4 MiB file intact with 256 KiB read-ahead (no mid-file EOF)" ;;
  *)   fail "leg 3: $out" ;;
esac
stop_client

# ---------------------------------------------------------------- leg 4
# Trust window expiry: memo must expire after the window so remotely grown
# data becomes visible without any local invalidation.
start_client default --attr-timeout 1 --entry-timeout 1 || fail "client did not mount (leg 4)"
out=$(python3 - "$MOUNT" "$EXPORT" <<'PY'
import os,sys,time
mnt,export=sys.argv[1],sys.argv[2]
p=mnt+"/f050"
local=os.path.join(export,"f050")
fd1=os.open(p,os.O_RDONLY)
size1=os.fstat(fd1).st_size
os.pread(fd1,1<<20,0)
# grow the file on the server side (the "other client")
fd2=os.open(local,os.O_WRONLY|os.O_APPEND)
os.write(fd2,b"REMOTE-GROWTH")
os.close(fd2)
# still inside the 1s trust window: EOF may be answered locally (documented
# staleness); wait past the window and require visibility.
time.sleep(1.6)
later=os.pread(fd1,64,size1)
os.close(fd1)
if not later.startswith(b"REMOTE-GROWTH"):
    print("STALE-AFTER-WINDOW got=%r" % later)
    sys.exit(1)
print("OK")
PY
)
case "$out" in
  OK*) pass "leg 4: memo expires with the trust window; remote growth visible" ;;
  *)   fail "leg 4: $out" ;;
esac
stop_client

echo "ALL PASS"
exit 0
