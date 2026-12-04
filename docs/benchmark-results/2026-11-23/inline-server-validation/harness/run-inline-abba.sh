#!/usr/bin/env bash
# Source-pinned, balanced inline/control append comparison.
set -euo pipefail
BASE=$(cat "${TMPDIR}/vbaurfs-perf-ops.session")
R=/dev/shm/$(basename "$BASE")
CLIENT=iml310.nyp-lab.ms.com
SERVER=iml39.nyp-lab.ms.com
REPS=3
BATCH_ID=$(date -u +%Y%m%dT%H%M%S)-$$-$RANDOM
printf 'BATCH_ID=%s\n' "$BATCH_ID"
mkdir -p "$BASE/evidence/paired-inline"

run_case() {
  local kind=$1 sequence=$2
  local mode="ab-${kind}-r${sequence}-${BATCH_ID}"
  local binary="$R/control-server"
  local rc=0 trial pid
  if [[ $kind == inline ]]; then binary="$R/inline-server"; fi
  local block_bytes iteration_count
  # networkfs-microprobe accepts block sizes through 64 KiB.
  block_bytes=$((16384 * sequence))
  iteration_count=$((67108864 / block_bytes))
  printf 'CASE_START %s server=%s block_bytes=%d iteration_count=%d\n' \
    "$mode" "$binary" "$block_bytes" "$iteration_count"
  ssh -T -o BatchMode=yes "$CLIENT" "export VB_SERVER_BIN='$binary' VB_CLIENT_BIN='$R/control-client' REPS='$REPS' RUN_METRICS=0 APPEND_BLOCK='$block_bytes' APPEND_ITERS='$iteration_count'; bash '$R/harness/run-append-probe.sh' '$R' '$mode'" \
    > "$BASE/evidence/paired-inline/$mode.driver.log" 2>&1 || rc=$?
  [[ $rc -eq 0 ]] || {
    cat "$BASE/evidence/paired-inline/$mode.driver.log"
    printf 'CASE_FAILED %s rc=%d\n' "$mode" "$rc" >&2
    return "$rc"
  }
  trial=$(ssh -T -o BatchMode=yes "$CLIENT" "find '$R/run' -mindepth 1 -maxdepth 1 -type d -name '$mode-*' -print")
  [[ $trial == "$R/run/$mode-"* && $(printf '%s\n' "$trial" | wc -l) -eq 1 ]] || {
    printf 'BAD_TRIAL_DIRECTORY %q\n' "$trial" >&2
    return 1
  }
  pid=$(ssh -T -o BatchMode=yes "$CLIENT" "cat '$trial/server.pid'")
  [[ $pid =~ ^[0-9]+$ ]]
  # The original helper's ps snapshot races graceful server termination. Wait
  # for the exact recorded server pid, rather than polling a tool-owned job or
  # killing a process selected by a broad name match. An absent exe link covers
  # both a reaped process and a zombie whose execution has already terminated.
  ssh -T -o BatchMode=yes "$SERVER" python3 - "$pid" "$binary" <<'PY'
import os
import select
import sys

pid = int(sys.argv[1])
expected = sys.argv[2]
try:
    fd = os.pidfd_open(pid)
except ProcessLookupError:
    print("SERVER_PID_ABSENT", pid)
    raise SystemExit(0)
ready, _, _ = select.select([fd], [], [], 15)
os.close(fd)
try:
    actual = os.readlink(f"/proc/{pid}/exe")
except (FileNotFoundError, ProcessLookupError):
    print("SERVER_EXEC_FINISHED", pid)
    raise SystemExit(0)
if actual == expected:
    print("SERVER_NOT_EXITED", pid, actual)
    raise SystemExit(1)
print("PID_REUSED_WITH_OTHER_EXECUTABLE", pid, actual)
PY
  if grep -Fq 'leftover mount' <(ssh -T -o BatchMode=yes "$CLIENT" "cat '$trial/cleanup-status.txt'"); then
    printf 'MOUNT_LEFTOVER %s\n' "$mode" >&2
    return 1
  fi
  if grep -Fq 'LEFTOVER' <(ssh -T -o BatchMode=yes "$CLIENT" "cat '$trial/cleanup-status.txt'"); then
    printf 'ASYNC_SERVER_MARKER_OVERRIDDEN_BY_PID_WAIT %s\n' "$mode"
  fi
  mkdir -p "$BASE/evidence/paired-inline/$mode"
  ssh -T -o BatchMode=yes "$CLIENT" "cd '$R/run' && tar -czf - '$(basename "$trial")'" \
    > "$BASE/evidence/paired-inline/$mode/receipts.tar.gz"
  tar -xzf "$BASE/evidence/paired-inline/$mode/receipts.tar.gz" -C "$BASE/evidence/paired-inline/$mode"
  printf 'CASE_PASS %s\n' "$mode"
}

run_case inline 1
run_case control 1
run_case control 2
run_case inline 2
run_case control 3
run_case inline 3
run_case inline 4
run_case control 4
printf 'PAIRED_APPEND_ABBA_PASS cases=8 repetitions_per_case=%d per_binary=%d\n' "$REPS" "$((4*REPS))"
if ssh -T -o BatchMode=yes "$CLIENT" "grep -F '$R/live/' /proc/self/mountinfo"; then
  printf 'OWNED_LIVE_MOUNT_REMAINS\n' >&2
  exit 1
fi
printf '%s\n' "$BATCH_ID" > "$BASE/evidence/paired-inline/batch-complete.txt"
printf 'NO_OWNED_LIVE_MOUNTS\n'
