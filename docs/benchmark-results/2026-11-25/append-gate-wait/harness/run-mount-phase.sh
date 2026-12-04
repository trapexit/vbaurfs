#!/bin/bash
set -euo pipefail
if [ "$#" != 10 ]; then
  echo "usage: run-mount-phase.sh CLIENT PROBE HOST PORT WORK OUT TOKEN MODE RECORDS REPS" >&2
  exit 2
fi
client=$1
probe=$2
host=$3
port=$4
work=$5
out=$6
token=$7
mode=$8
records=$9
reps=${10}
mkdir -p "$work" "$out"
mount_a="$work/mount-a"
mount_b="$work/mount-b"
mkdir -p "$mount_a" "$mount_b"
pid_a=
pid_b=
cleaned=0
reap_client() {
  local pid=$1
  local ticks
  local wait_rc=0
  [ -n "$pid" ] || return 0
  for ticks in {1..50}; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    for ticks in {1..40}; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
  fi
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
  fi
  wait "$pid" || wait_rc=$?
  return "$wait_rc"
}
cleanup() {
  local rc=$?
  local mount pid
  trap - EXIT
  if [ "$cleaned" = 0 ]; then
    for mount in "$mount_b" "$mount_a"; do
      if mountpoint -q "$mount"; then
        timeout 45 fusermount3 -u "$mount" || rc=1
      fi
    done
    for pid in "$pid_b" "$pid_a"; do
      if [ -n "$pid" ]; then
        reap_client "$pid" || rc=1
      fi
    done
  fi
  if [ "$rc" = 0 ] && [ -e "$work" ]; then
    find "$work" -mindepth 1 -maxdepth 1 -type d -empty -delete
    rmdir "$work"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

env -u VBAURFS_METRICS_FILE -u VBAURFS_METRICS_INTERVAL_SECONDS VBAURFS_METRICS=1 "$client" --foreground --server "$host:$port" --mount "$mount_a" \
  --auth-token-file "$token" --min-connections 1 --max-connections 1 \
  --idle-connection-timeout 0 --attr-timeout 0 --entry-timeout 0 \
  --metadata-cache-timeout 0 --readdir-cache false --direct-write \
  >"$out/$mode-client-a.log" 2>&1 &
pid_a=$!
env -u VBAURFS_METRICS_FILE -u VBAURFS_METRICS_INTERVAL_SECONDS VBAURFS_METRICS=1 "$client" --foreground --server "$host:$port" --mount "$mount_b" \
  --auth-token-file "$token" --min-connections 1 --max-connections 1 \
  --idle-connection-timeout 0 --attr-timeout 0 --entry-timeout 0 \
  --metadata-cache-timeout 0 --readdir-cache false --direct-write \
  >"$out/$mode-client-b.log" 2>&1 &
pid_b=$!
wait_count=0
while ! { mountpoint -q "$mount_a" && mountpoint -q "$mount_b" && stat -c %d "$mount_a" >/dev/null && stat -c %d "$mount_b" >/dev/null; }; do
  if ! kill -0 "$pid_a" 2>/dev/null || ! kill -0 "$pid_b" 2>/dev/null; then
    echo "mount process exited before readiness" >&2
    exit 1
  fi
  wait_count=$((wait_count + 1))
  if [ "$wait_count" = 200 ]; then
    echo "mount readiness timed out" >&2
    exit 1
  fi
  sleep 0.1
done
if ! mountpoint -q "$mount_a" || ! mountpoint -q "$mount_b"; then
  exit 1
fi

"$probe" --run "$mount_a" "$mount_b" "vbaurfs-probe-$mode-warm" "$records" "$mode" --keep >"$out/$mode-warmup.json"
: >"$out/$mode.results.jsonl"
for ((rep=0; rep<reps; ++rep)); do
  "$probe" --run "$mount_a" "$mount_b" "vbaurfs-probe-$mode-$rep" "$records" "$mode" --keep >"$out/trial.json"
  printf '{"phase":"%s","rep":%s,"trial":%s}\n' "$mode" "$rep" \
    "$(tr -d '\n' < "$out/trial.json")" >>"$out/$mode.results.jsonl"
done
rm -f "$out/trial.json"
[ "$(wc -l < "$out/$mode.results.jsonl")" = "$reps" ]
cleaned=1
timeout 60 fusermount3 -u "$mount_b"
reap_client "$pid_b"
pid_b=
timeout 60 fusermount3 -u "$mount_a"
reap_client "$pid_a"
pid_a=
for metrics in "$out/$mode-client-a.log" "$out/$mode-client-b.log"; do
  test -r "$metrics"
done
find "$work" -mindepth 1 -maxdepth 1 -type d -empty -delete
rmdir "$work"
echo "PHASE_COMPLETE $mode"
