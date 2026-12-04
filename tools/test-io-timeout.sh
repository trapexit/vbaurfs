#!/usr/bin/env bash
# Steady-state io-timeout probe (--io-timeout-ms / VBAURFS_CLIENT_IO_TIMEOUT_MS).
# Pins the retry-vs-fail contract introduced with the fixed per-connection
# SO_RCVTIMEO/SO_SNDTIMEO (connection_pool.cpp arm_steady_state_socket_timeouts
# + reader_loop SocketStallError gate + read_exactly authoritative Partial
# upgrade).
#
# Mechanics proven by tests/test_fix_verification socketpair cases; this probe
# covers the real FUSE + TCP path end-to-end:
#
#   leg 1 (stall, in-flight): mount --io-timeout-ms 1500, SIGSTOP the server,
#        ONE dd iflag=direct read of a file created after the stop (no cache
#        can serve it) under timeout -s KILL 30. Must fail with EIO within
#        ~12s (single FUSE attempt honors the 1.5s io timeout; slack for
#        retries). SIGCONT + fresh read must succeed (reconnect).
#   leg 1n (negative control): same stall with --io-timeout-ms 0 must STAY
#        blocked for 4s and complete after SIGCONT (unbounded blocking is the
#        contract; the outer read is bounded at 90s as a make-check safety net).
#   leg 2 (idle survives): --io-timeout-ms 1500 --request-deadline-ms 0;
#        after 4s idle (well past the 1.5s timeout) the ORIGINAL established
#        TCP connections must be unchanged (idle header-wait stalls retry,
#        never fail_transport) and a fresh read must return correct data.
#
# Exit 0 = all legs behaved; exit 1 = hang, wrong failure, or churn.
set -euo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
[[ -x "$CLIENT" ]] || { echo "FAIL: client binary not found: $CLIENT" >&2; exit 2; }
# Skip (not a failure) when FUSE is unavailable, mirroring test-loopback.sh:
# `make check` and CI stay green on hosts without FUSE support.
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
if command -v ss > /dev/null 2>&1; then CONN_TOOL=ss; elif command -v netstat > /dev/null 2>&1; then CONN_TOOL=netstat; else echo "FAIL: ss or netstat required" >&2; exit 2; fi

PORT=$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)

TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
RUN_DIR="$TEST_ROOT/io-timeout-$$-$PORT"
EXPORT="$RUN_DIR/export"
AUTH_FILE="$RUN_DIR/auth-token"
MOUNT="$RUN_DIR/mnt"
mkdir -p "$EXPORT" "$MOUNT"
printf 'io-timeout-shared-secret\n' > "$AUTH_FILE"
chmod 600 "$AUTH_FILE"

SRV_PID=""
CLI_PID=""
MOUNTED=0
cleanup() {
  # SIGCONT the server first: if it is STOPped, any pending FUSE request
  # parked in the kernel would deadlock the unmount/wait below.
  if [[ -n "$SRV_PID" ]]; then
    kill -CONT "$SRV_PID" 2>/dev/null || true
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

start_server() {
  "$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" \
            --auth-token-file "$AUTH_FILE" > "$RUN_DIR/server-$1.log" 2>&1 &
  SRV_PID=$!
  for _ in $(seq 1 40); do
    grep -q exporting "$RUN_DIR/server-$1.log" 2>/dev/null && return 0
    sleep 0.25
  done
  echo "FAIL: server did not start (leg $1)" >&2
  cat "$RUN_DIR/server-$1.log" >&2
  exit 2
}

stop_server() {
  kill -TERM "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
  SRV_PID=""
}

start_client() { # $1 = leg label, extra args after
  local leg="$1"; shift
  "$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" \
            --auth-token-file "$AUTH_FILE" --foreground "$@" \
            > "$RUN_DIR/client-$leg.log" 2>&1 &
  CLI_PID=$!
  for _ in $(seq 1 40); do
    if mountpoint -q "$MOUNT" 2>/dev/null; then MOUNTED=1; return 0; fi
    kill -0 "$CLI_PID" 2>/dev/null || break
    sleep 0.25
  done
  echo "FAIL: client did not mount (leg $leg)" >&2
  cat "$RUN_DIR/client-$leg.log" >&2
  exit 2
}

stop_client() {
  "$FUSERMOUNT" -u "$MOUNT" 2>/dev/null || "$FUSERMOUNT" -uz "$MOUNT" 2>/dev/null || true
  MOUNTED=0
  wait "$CLI_PID" 2>/dev/null || true
  CLI_PID=""
}

finish_leg() {
  stop_client
  stop_server
}

# Sorted local-port list of established client->server connections.
conn_ports() {
  if [[ "$CONN_TOOL" = ss ]]; then
    ss -tnH state established "dport = :$PORT" 2>/dev/null \
      | awk '{n=split($3,a,":"); print a[n]}' | sort
  else
    netstat -tn 2>/dev/null | awk -v p=":$PORT" '$6=="ESTABLISHED" && $5 ~ (p "$") {n=split($4,a,":"); print a[n]}' | sort
  fi
}

echo "== leg 1: stall while read in flight (io-timeout 1500ms)"
start_server 1
printf 'warm\n' > "$EXPORT/warm.txt"
start_client 1 --io-timeout-ms 1500 --request-deadline-ms 0
head -c 5 "$MOUNT/warm.txt" > /dev/null   # warm connection (real RPC)

# Let the fully idle response-header wait consume half its SO_RCVTIMEO before
# issuing a new request. That earlier idle time must not count against the
# new request's 1500ms response-stall budget.
sleep 0.75

# Freeze the server, then create a file the kernel/attr caches cannot know.
kill -STOP "$SRV_PID"
printf 'fresh-after-stop\n' > "$EXPORT/fresh.txt"

# ONE bounded attempt: direct I/O (bypasses the page cache). A hang here
# exits 137; success (rc 0) means the stall was NOT fatal, which is a fail.
set +e
T0=$(date +%s%3N)
timeout -s KILL 30 dd iflag=direct if="$MOUNT/fresh.txt" of=/dev/null bs=4096 2>/dev/null
DD_RC=$?
T1=$(date +%s%3N)
set -e
ELAPSED=$((T1 - T0))

if [[ "$DD_RC" -eq 137 ]]; then
  echo "FAIL: read hung past the 30s bound (io-timeout did not fire)" >&2
  exit 1
fi
if [[ "$DD_RC" -eq 0 ]]; then
  echo "FAIL: read during stall returned SUCCESS (must be EIO)" >&2
  exit 1
fi
# EIO must arrive no faster than ~0.8x the 1500ms io-timeout could fire
# (a 0.6s EIO would mean something OTHER than the gate failed the read),
# and within 12s (io timeout + FUSE retry slack).
if [[ "$ELAPSED" -lt 1200 ]]; then
  echo "FAIL: EIO after only ${ELAPSED}ms — too fast for a 1500ms io-timeout; something else failed the read" >&2
  exit 1
fi
if [[ "$ELAPSED" -gt 12000 ]]; then
  echo "FAIL: stall took ${ELAPSED}ms to surface (expected ~1.5s io timeout + slack)" >&2
  exit 1
fi
echo "PASS: stall surfaced as EIO after ${ELAPSED}ms (1200ms <= t <= 12000ms)"

# Reconnect proof: SIGCONT the server; a fresh read must succeed.
kill -CONT "$SRV_PID"
sleep 1
timeout 8 dd iflag=direct if="$MOUNT/fresh.txt" of="$RUN_DIR/reconnect.out" bs=4096 2>"$RUN_DIR/reconnect.err"
OUT=$(head -c 15 "$RUN_DIR/reconnect.out" | tr -d '\n')
if [[ "$OUT" != "fresh-after-sto" ]]; then
  echo "FAIL: read after reconnect returned wrong data: '$OUT'" >&2
  cat "$RUN_DIR/reconnect.err" >&2
  exit 1
fi
echo "PASS: fresh read succeeded after server SIGCONT (reconnect works)"

finish_leg

echo "== leg 1 negative control: --io-timeout-ms 0 must NOT unblock (20s)"
start_server 1n
start_client 1n --io-timeout-ms 0 --request-deadline-ms 0
head -c 5 "$MOUNT/warm.txt" > /dev/null
kill -STOP "$SRV_PID"
printf 'fresh-nc\n' > "$EXPORT/fresh.txt"

# The reader must STAY blocked (no unblock) while the server is stopped —
# without a timeout kill, so the leg cleans up after itself: background the
# dd, assert it is still alive after 4s, SIGCONT, then require rc=0 with
# correct data (proves nothing fired early and the read completes normally).
set +e
timeout -s KILL 90 dd iflag=direct if="$MOUNT/fresh.txt" of="$RUN_DIR/nc.out" bs=4096 2>"$RUN_DIR/nc.err" &
NC_PID=$!
sleep 4
if ! kill -0 "$NC_PID" 2>/dev/null; then
  echo "FAIL: negative control read UNBLOCKED while server was stopped (io-timeout 0 must block forever)" >&2
  wait "$NC_PID" 2>/dev/null || true
  exit 1
fi
kill -CONT "$SRV_PID" 2>/dev/null || true
# Bound the post-SIGCONT wait: a gate regression that keeps the read blocked
# forever must fail red here instead of hanging make check.
NC_RC=0
if ! timeout -s KILL 30 bash -c 'while kill -0 "$1" 2>/dev/null; do sleep 0.5; done' _ "$NC_PID"; then
  echo "FAIL: negative control read still blocked 30s after SIGCONT (must complete)" >&2
  exit 1
fi
wait "$NC_PID" || NC_RC=$?
set -e

if [[ "$NC_RC" -ne 0 ]]; then
  echo "FAIL: negative control read failed after SIGCONT (rc=$NC_RC): $(cat "$RUN_DIR/nc.err")" >&2
  exit 1
fi
if [[ "$(head -c 7 "$RUN_DIR/nc.out" | tr -d '\n')" != "fresh-n" ]]; then
  echo "FAIL: negative control read returned wrong data: '$(cat "$RUN_DIR/nc.out")'" >&2
  exit 1
fi
echo "PASS: negative control stayed blocked 4s and completed after SIGCONT (io-timeout 0 = unbounded)"

# The blocked request completed when the server resumed (no kernel wedge);
# normal unmount works.
finish_leg

echo "== leg 2: idle connection survives past io-timeout (no churn)"
start_server 2
printf 'leg2-payload\n' > "$EXPORT/leg2.txt"
start_client 2 --io-timeout-ms 1500 --request-deadline-ms 0
head -c 12 "$MOUNT/leg2.txt" > /dev/null   # warm

BEFORE=$(conn_ports)
if [[ -z "$BEFORE" ]]; then
  echo "FAIL: no established connections after warmup" >&2
  exit 1
fi

sleep 4

AFTER=$(conn_ports)
if [[ "$BEFORE" != "$AFTER" ]]; then
  echo "FAIL: connection set changed across idle window (idle stall must retry, not fail_transport)" >&2
  echo "  before: $(echo $BEFORE)" >&2
  echo "  after:  $(echo $AFTER)" >&2
  exit 1
fi
if ! mountpoint -q "$MOUNT" 2>/dev/null; then
  echo "FAIL: mount died during idle period" >&2
  exit 1
fi
timeout -s KILL 60 dd iflag=direct if="$MOUNT/leg2.txt" of="$RUN_DIR/leg2.out" bs=4096 2>"$RUN_DIR/leg2.err" \
  || { echo "FAIL: read after idle failed: $(cat "$RUN_DIR/leg2.err")" >&2; exit 1; }
OUT=$(head -c 12 "$RUN_DIR/leg2.out" | tr -d '\n')
if [[ "$OUT" != "leg2-payload" ]]; then
  echo "FAIL: read after idle returned wrong data: $OUT" >&2
  exit 1
fi
echo "PASS: idle survived 4s with identical TCP connections and served a correct read"

finish_leg

echo "== leg 3: deadline fires before io-timeout (F-01 sink abandonment interplay)"
# --request-deadline-ms 1000 expires while the server is STOPped, so the
# waiter abandons (nulls) the sink per F-01; when the io-timeout (3000ms)
# then fires, the reader must tear the connection down cleanly — no crash,
# no hang — and a post-SIGCONT reconnect must work. This is the ASan leg:
# under BUILD=asan any use-after-free in the abandonment path aborts here.
start_server 3
printf 'warm3\n' > "$EXPORT/warm3.txt"
start_client 3 --io-timeout-ms 3000 --request-deadline-ms 1000
head -c 5 "$MOUNT/warm3.txt" > /dev/null

kill -STOP "$SRV_PID"
printf 'fresh3-after-stop\n' > "$EXPORT/fresh3.txt"

set +e
T0=$(date +%s%3N)
timeout -s KILL 20 dd iflag=direct if="$MOUNT/fresh3.txt" of=/dev/null bs=4096 2>/dev/null
DD3_RC=$?
T1=$(date +%s%3N)
set -e
MS3=$((T1 - T0))
kill -CONT "$SRV_PID" 2>/dev/null || true

# Either the deadline (rc!=0 at ~1s) or the io-timeout (rc!=0 at ~3s) must
# fail the read — nothing may hang, nothing may succeed, and the client
# process must still be alive (no crash from the abandoned sink).
if [[ "$DD3_RC" -eq 0 ]]; then
  echo "FAIL: read during stall returned SUCCESS (deadline/io-timeout did not fire)" >&2
  exit 1
fi
if [[ "$MS3" -lt 800 || "$MS3" -gt 15000 ]]; then
  echo "FAIL: interplay read unblocked at ${MS3}ms (expected ~1000ms deadline or ~3000ms io-timeout + slack)" >&2
  exit 1
fi
if ! kill -0 "$CLI_PID" 2>/dev/null; then
  echo "FAIL: client process died during deadline/io-timeout interplay (abandoned-sink bug?)" >&2
  cat "$RUN_DIR/client-3.log" >&2
  exit 1
fi
echo "PASS: deadline+io-timeout interplay unblocked at ${MS3}ms with the client alive"

# Reconnect proof after the interplay teardown.
sleep 1
timeout 8 dd iflag=direct if="$MOUNT/fresh3.txt" of="$RUN_DIR/leg3.out" bs=4096 2>"$RUN_DIR/leg3.err" \
  || { echo "FAIL: read after interplay reconnect failed: $(cat "$RUN_DIR/leg3.err")" >&2; exit 1; }
if [[ "$(head -c 7 "$RUN_DIR/leg3.out" | tr -d '\n')" != "fresh3-" ]]; then
  echo "FAIL: read after interplay reconnect returned wrong data" >&2
  exit 1
fi
echo "PASS: reconnect works after interplay teardown"

finish_leg

echo "ALL PASS"
