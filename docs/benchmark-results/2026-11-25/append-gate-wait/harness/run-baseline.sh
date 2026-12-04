#!/bin/bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_root=${VBAURFS_BENCH_SOURCE:-/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-concurrent-append.kges0i/control-client-build}
client_host=iml310.nyp-lab.ms.com
server_host=iml39.nyp-lab.ms.com
port=${VBAURFS_BENCH_PORT:-29741}
records=1024
reps=${VBAURFS_BENCH_REPS:-4}
expect_append_wait=${VBAURFS_BENCH_EXPECT_APPEND_WAIT:-0}
# SSH here-document scripts must not use -n: OpenSSH would replace their stdin with /dev/null.
runtime=${VBAURFS_BENCH_RUNTIME:-/dev/shm/vbaurfs-concurrent-append.kges0i.candidate50us1}
client_runtime="$runtime.client"
server_runtime="$runtime.server"
out=${VBAURFS_BENCH_OUT:-$root/results}
IFS=' ' read -r -a modes <<<"${VBAURFS_BENCH_MODES:-single shared separate}"
server_pid=
mkdir -p "$out"

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -z "$server_pid" ]; then
    server_pid=$(ssh -T -o BatchMode=yes "$server_host" "if [ -r '$server_runtime/server.pid' ]; then cat '$server_runtime/server.pid'; fi" </dev/null 2>>"$out/server-stop.log") || true
  fi
  case "$server_pid" in *[!0-9]*) server_pid= ;; esac
  if [ -n "$server_pid" ]; then
    local stop_rc=0
    ssh -T -o BatchMode=yes "$server_host" "/bin/bash -s -- '$server_pid' '$server_runtime' '$port'" >>"$out/server-stop.log" 2>&1 <<'STOP' || stop_rc=$?
set -euo pipefail
pid=$1
runtime=$2
port=$3
expected="$runtime/vbaurfs-server"
read_argv0() {
  argv0=
  if [ -r "/proc/$pid/cmdline" ]; then
    IFS= read -r -d '' argv0 <"/proc/$pid/cmdline" || true
  fi
}
read_argv0
if [ "$argv0" != "$expected" ]; then
  exit 0
fi
kill -TERM "$pid"
for attempt in {1..50}; do
  read_argv0
  if [ "$argv0" != "$expected" ]; then break; fi
  sleep 0.1
done
if [ "$argv0" = "$expected" ]; then
  echo "owned server escalation pid=$pid after=5s"
  kill -KILL "$pid"
fi
for attempt in {1..50}; do
  read_argv0
  if [ "$argv0" != "$expected" ]; then break; fi
  sleep 0.1
done
if [ "$argv0" = "$expected" ]; then
  echo "owned server did not stop pid=$pid"
  exit 1
fi
if ss -ltnp "sport = :$port" | grep -Fq "pid=$pid,"; then
  echo "owned server listener persists pid=$pid port=$port"
  exit 1
fi
echo "OWNED_SERVER_STOPPED pid=$pid port=$port"
STOP
    if [ "$stop_rc" -ne 0 ]; then rc=1; fi
  fi
  if [ -n "$server_pid" ]; then
    if ! scp -T -q "$server_host:$server_runtime/server-metrics.csv" "$out/server-metrics.csv"; then
      printf 'SERVER_METRICS_COLLECTION_FAILED pid=%s\n' "$server_pid" >>"$out/server-stop.log"
      rc=1
    fi
    if ! scp -T -q "$server_host:$server_runtime/server-config.ini" "$out/server-config.ini"; then
      printf 'SERVER_CONFIG_COLLECTION_FAILED pid=%s\n' "$server_pid" >>"$out/server-stop.log"
      rc=1
    fi
  fi
  for host in "$client_host" "$server_host"; do
    ssh -T -o BatchMode=yes "$host" "/bin/bash -s -- '$runtime'" <<'CLEAN' >>"$out/cleanup.log" 2>&1 || true
set +e
for base in "$1.client" "$1.server"; do
  [ -d "$base" ] || continue
  case "$base" in
    "$1.client")
      for mount in "$base"/mounts-*/mount-a "$base"/mounts-*/mount-b; do
        if [ -e "$mount" ] && mountpoint -q "$mount"; then fusermount3 -u "$mount"; fi
      done
      ;;
  esac
done
CLEAN
  done
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

case "$source_root:$runtime:$out" in
  ''|*[!A-Za-z0-9_./:,-]*) echo "unsafe source/runtime/output path" >&2; exit 2 ;;
esac
case "$port" in
  *[!0-9]*|'') echo "server port must be numeric" >&2; exit 2 ;;
esac
if [ "$port" -lt 1024 ] || [ "$port" -gt 65535 ]; then
  echo "server port must be between 1024 and 65535" >&2
  exit 2
fi
if [ "$reps" != 4 ]; then
  echo "this runner's backend-check schedule is fixed at four measured repetitions" >&2
  exit 2
fi
case "$expect_append_wait" in
  0|1) ;;
  *) echo "VBAURFS_BENCH_EXPECT_APPEND_WAIT must be 0 or 1" >&2; exit 2 ;;
esac
for mode in "${modes[@]}"; do
  case "$mode" in single|shared|separate) ;; *) echo "unsupported workload mode: $mode" >&2; exit 2 ;; esac
  if [ -e "$out/$mode.results.jsonl" ]; then
    echo "refusing to overwrite an existing $mode result set" >&2
    exit 2
  fi
done
if ssh -T -o BatchMode=yes "$client_host" "test -e '$client_runtime'" </dev/null ||
   ssh -T -o BatchMode=yes "$server_host" "test -e '$server_runtime'" </dev/null; then
  echo "refusing to reuse a nonempty lab runtime directory" >&2
  exit 2
fi

umask 077
python3 -c 'import secrets; print(secrets.token_hex(32))' >"$root/auth.token"
chmod 600 "$root/auth.token"
sha256sum "$source_root/build/vbaurfs-client" "$source_root/build/vbaurfs-server" | tee "$out/frozen-binary.sha256"
# Make every host-local input and output explicit; pathnames alone are not shared-storage evidence.
ssh -T -o BatchMode=yes "$client_host" "mkdir -p '$root/results'" </dev/null
scp -T -p -q "$root/run-mount-phase.sh" "$root/append-probe.cpp" \
  "$source_root/build/vbaurfs-client" "$root/auth.token" "$client_host:$root/"
ssh -T -o BatchMode=yes "$client_host" "/bin/bash -s -- '$root'" >"$out/probe-build.txt" 2>&1 <<'COMPILE'
set -euo pipefail
root=$1
chmod 600 "$root/auth.token"
g++ --version
g++ -std=c++17 -O2 -Wall -Wextra -Werror -pthread "$root/append-probe.cpp" -o "$root/append-probe"
test -x "$root/append-probe"
sha256sum "$root/append-probe.cpp" "$root/append-probe" "$root/vbaurfs-client"
COMPILE
scp -T -p -q "$client_host:$root/append-probe" "$root/append-probe.from-client"
server_ip=$(getent ahostsv4 "$server_host" | awk 'NR == 1 { print $1 }')
python3 -c 'import ipaddress, sys; address = ipaddress.ip_address(sys.argv[1]); assert address.version == 4' "$server_ip"
printf '%s\n' "$server_ip" >"$out/server-ip.txt"

ssh -T -o BatchMode=yes "$server_host" "/bin/bash -c 'set -eu; mkdir -p \"$server_runtime/export\"; test ! -e \"$server_runtime/vbaurfs-server\"; test ! -e \"$server_runtime/auth.token\"'" </dev/null
scp -T -p -q "$source_root/build/vbaurfs-server" "$root/auth.token" "$server_host:$server_runtime/"
scp -T -p -q "$root/append-probe.from-client" "$server_host:$server_runtime/append-probe"
ssh -T -o BatchMode=yes "$server_host" "/bin/bash -s -- '$server_runtime' '$port' '$server_ip'" <<'START'
set -euo pipefail
runtime=$1
port=$2
server_ip=$3
chmod 600 "$runtime/auth.token"
"$runtime/vbaurfs-server" --export "$runtime/export" --listen "$server_ip:$port" \
  --workers 16 --auth-token-file "$runtime/auth.token" --dump-config \
  >"$runtime/server-config.ini"
export VBAURFS_METRICS=1
export VBAURFS_METRICS_FILE="$runtime/server-metrics.csv"
export VBAURFS_METRICS_INTERVAL_SECONDS=0
setsid "$runtime/vbaurfs-server" --export "$runtime/export" --listen "$server_ip:$port" --workers 16 --auth-token-file "$runtime/auth.token" >"$runtime/server.log" 2>&1 </dev/null &
pid=$!
printf '%s\n' "$pid" >"$runtime/server.pid"
for attempt in {1..200}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "server exited before listening" >&2
    cat "$runtime/server.log" >&2
    exit 1
  fi
  if [ "$(readlink "/proc/$pid/exe" 2>/dev/null)" = "$runtime/vbaurfs-server" ] &&
     ss -ltnp "sport = :$port" | grep -Fq "pid=$pid,"; then
    echo "SERVER_READY pid=$pid port=$port owned_listener=yes"
    exit 0
  fi
  sleep 0.1
done
echo "server did not listen within 20 seconds" >&2
cat "$runtime/server.log" >&2
exit 1
START
server_pid=$(ssh -T -o BatchMode=yes "$server_host" "cat '$server_runtime/server.pid'" </dev/null)
printf '%s\n' "$server_pid" >"$out/server.pid"
printf '%s\n' "$server_runtime/export" >"$out/server-export.path"
ssh -T -o BatchMode=yes "$server_host" "sh -c 'sha256sum \"$server_runtime/append-probe\" \"$server_runtime/vbaurfs-server\"; cat /proc/loadavg'" </dev/null | tee "$out/lab-identities.txt"

for mode in "${modes[@]}"; do
  echo "PHASE_START $mode"
  timeout -k 10 240 ssh -T -o BatchMode=yes "$client_host" \
    "bash -x '$root/run-mount-phase.sh'" "$root/vbaurfs-client" "$root/append-probe" \
    "$server_host" "$port" "$client_runtime/mounts-$mode" "$client_runtime/results" "$root/auth.token" \
    "$mode" "$records" "$reps" </dev/null
  scp -T -q -r "$client_host:$client_runtime/results/." "$out/"
  test -s "$out/$mode.results.jsonl"
  [ "$(wc -l < "$out/$mode.results.jsonl")" = "$reps" ]
  for name in "vbaurfs-probe-$mode-warm" "vbaurfs-probe-$mode-0" "vbaurfs-probe-$mode-1" "vbaurfs-probe-$mode-2" "vbaurfs-probe-$mode-3"; do
    selection=writer0
    if [ "$mode" = shared ]; then selection=both; fi
    timeout 90 ssh -T -o BatchMode=yes "$server_host" \
      "$server_runtime/append-probe --verify '$server_runtime/export/$name' '$records' '$selection'" </dev/null \
      | tee "$out/$name.backend-verify.txt"
    if [ "$mode" = separate ]; then
      timeout 90 ssh -T -o BatchMode=yes "$server_host" \
        "$server_runtime/append-probe --verify '$server_runtime/export/$name.other' '$records' writer1" </dev/null \
        | tee "$out/$name.other.backend-verify.txt"
    fi
  done
done

cp "$root/append-probe.cpp" "$out/append-probe.cpp.reference"
scp -T -q "$server_host:$server_runtime/export/vbaurfs-probe-shared-warm" "$root/negative-control.bin"
last=$((2 * records * 16384 - 1))
printf '\0' | dd of="$root/negative-control.bin" bs=1 seek="$last" count=1 conv=notrunc status=none
scp -T -q "$root/negative-control.bin" "$client_host:$root/negative-control.bin"
if ssh -T -o BatchMode=yes "$client_host" "$root/append-probe --verify '$root/negative-control.bin' '$records' both" </dev/null >"$out/negative-control.log" 2>&1; then
  echo "negative control falsely accepted a corrupted file" >&2
  exit 1
fi
grep -F "payload byte mismatch" "$out/negative-control.log" >/dev/null
printf 'NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch\n' | tee -a "$out/negative-control.log"

: >"$out/retry-counters.txt"
: >"$out/retry-totals.txt"
for mode in "${modes[@]}"; do
  for side in a b; do
    grep -F 'client.append.retry_before_write' "$out/$mode-client-$side.log" || true
  done | tee -a "$out/retry-counters.txt"
  retries=$(awk -F, '$2=="client.append.retry_before_write" {sum += $4} END {print sum + 0}' "$out/$mode-client-a.log" "$out/$mode-client-b.log")
  if [ "$mode" = shared ] && [ "$expect_append_wait" = 0 ]; then [ "$retries" -gt 0 ]; fi
  printf 'RETRY_TOTALS mode=%s retries=%s\n' "$mode" "$retries" | tee -a "$out/retry-totals.txt"
done
# The outer driver validates wait counters only after this runner's cleanup
# has stopped the owned server and collected its final CSV and configuration.
{
  env | grep '^VBAURFS_BENCH_' | sort || true
} >"$out/harness-environment.txt"
printf 'CONCURRENT_BASELINE_COMPLETE root=%s\n' "$root"
