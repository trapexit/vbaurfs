#!/bin/bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_root=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-concurrent-append.kges0i/control-client-build
client_host=iml310.nyp-lab.ms.com
server_host=iml39.nyp-lab.ms.com
port=29741
records=1024
reps=4
# SSH here-document scripts must not use -n: OpenSSH would replace their stdin with /dev/null.
runtime=/dev/shm/vbaurfs-concurrent-append.kges0i.candidate50us1
client_runtime="$runtime.client"
server_runtime="$runtime.server"
out="$root/results"
server_pid=
mkdir -p "$out"

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "$server_pid" ]; then
    ssh -T -o BatchMode=yes "$server_host" "/bin/bash -c 'if [ -r /proc/$server_pid/cmdline ] && tr \"\\0\" \"\\n\" </proc/$server_pid/cmdline | head -n 1 | grep -Fxq \"$server_runtime/vbaurfs-server\"; then kill -TERM $server_pid; fi' </dev/null" >>"$out/server-stop.log" 2>&1 || true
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

if [ -e "$out/single.results.jsonl" ]; then
  echo "refusing to overwrite an existing baseline result set" >&2
  exit 2
fi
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
ssh -T -o BatchMode=yes "$client_host" "/bin/bash -s -- '$root'" >"$root/results/probe-build.txt" 2>&1 <<'COMPILE'
set -euo pipefail
root=$1
chmod 600 "$root/auth.token"
g++ --version
g++ -std=c++17 -O2 -Wall -Wextra -Werror -pthread "$root/append-probe.cpp" -o "$root/append-probe"
test -x "$root/append-probe"
sha256sum "$root/append-probe.cpp" "$root/append-probe" "$root/vbaurfs-client"
COMPILE
scp -T -p -q "$client_host:$root/append-probe" "$root/append-probe.from-client"

ssh -T -o BatchMode=yes "$server_host" "/bin/bash -c 'set -eu; mkdir -p \"$server_runtime/export\"; test ! -e \"$server_runtime/vbaurfs-server\"; test ! -e \"$server_runtime/auth.token\"'" </dev/null
scp -T -p -q "$source_root/build/vbaurfs-server" "$root/auth.token" "$server_host:$server_runtime/"
scp -T -p -q "$root/append-probe.from-client" "$server_host:$server_runtime/append-probe"
ssh -T -o BatchMode=yes "$server_host" "/bin/bash -s -- '$server_runtime' '$port'" <<'START'
set -euo pipefail
runtime=$1
port=$2
chmod 600 "$runtime/auth.token"
export VBAURFS_METRICS=1
setsid "$runtime/vbaurfs-server" --export "$runtime/export" --listen "0.0.0.0:$port" --workers 16 --auth-token-file "$runtime/auth.token" >"$runtime/server.log" 2>&1 </dev/null &
pid=$!
printf '%s\n' "$pid" >"$runtime/server.pid"
for attempt in {1..200}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "server exited before listening" >&2
    cat "$runtime/server.log" >&2
    exit 1
  fi
  if ss -ltn "sport = :$port" | grep -Fq ":$port"; then
    echo "SERVER_READY pid=$pid port=$port"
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

for mode in single shared separate; do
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

for metrics in "$out"/shared-client-a.log "$out"/shared-client-b.log "$out"/single-client-a.log "$out"/separate-client-a.log "$out"/separate-client-b.log; do
  grep -F 'client.append.retry_before_write' "$metrics" || true
done | tee "$out/retry-counters.txt"
same=$(awk -F, '$2=="client.append.retry_before_write" {sum += $4} END {print sum + 0}' "$out/shared-client-a.log" "$out/shared-client-b.log")
single=$(awk -F, '$2=="client.append.retry_before_write" {sum += $4} END {print sum + 0}' "$out/single-client-a.log")
separate=$(awk -F, '$2=="client.append.retry_before_write" {sum += $4} END {print sum + 0}' "$out/separate-client-a.log" "$out/separate-client-b.log")
[ "$same" -gt 0 ]
printf 'RETRY_TOTALS single=%s shared_same_file=%s separate_files=%s\n' "$single" "$same" "$separate" | tee "$out/retry-totals.txt"
printf 'CONCURRENT_BASELINE_COMPLETE root=%s\n' "$root"
