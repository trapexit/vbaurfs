#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
root=$(cd -- "$(dirname -- "$0")" && pwd)
[[ $(hostname -f) == iml310* ]] || { printf 'run on iml310 only\n' >&2; exit 2; }
server_host=iml39.nyp-lab.ms.com
server_ip=10.253.3.139
backend=/dev/shm/vbaurfs-write-cause.pGQ5UvOk
mount_root=/dev/shm/vbaurfs-write-cause.pGQ5UvOk-client
server_bin=$root/current/build/vbaurfs-server
current_client=$root/current/build/vbaurfs-client
variant_client=$root/variant/build/vbaurfs-client
pred_tools=/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr
out=${VB_OUTDIR:-$root/evidence}
[[ ! -e $out ]] || { printf 'evidence root already exists: %s\n' "$out" >&2; exit 2; }
mkdir -p "$mount_root" "$out"
client_pid=
server_pid=
case_root=
cleanup_errors=0
cleanup() {
  local rc=$?
  trap - EXIT HUP INT TERM
  set +e
  if [[ -n $client_pid ]]; then
    if mountpoint -q "$mount_root" 2>/dev/null; then
      fusermount3 -u "$mount_root" || { printf 'CLEANUP_ERROR unmount %s\n' "$mount_root" >&2; cleanup_errors=$((cleanup_errors + 1)); }
    fi
    kill -TERM "$client_pid" 2>/dev/null
    wait "$client_pid" 2>/dev/null
    if mountpoint -q "$mount_root" 2>/dev/null; then
      fusermount3 -uz "$mount_root" || cleanup_errors=$((cleanup_errors + 1))
    fi
    client_pid=
  fi
  if [[ -n $server_pid ]]; then
    ssh -n -T -o BatchMode=yes "$server_host" "set +e
      pid='$server_pid'; bin='$server_bin'
      exe=\$(readlink /proc/\$pid/exe 2>/dev/null)
      if [[ \$exe == \$bin ]]; then
        kill -TERM \$pid
        for n in \$(seq 1 100); do kill -0 \$pid 2>/dev/null || break; sleep 0.05; done
        if kill -0 \$pid 2>/dev/null; then kill -KILL \$pid; fi
      fi
      rm -rf -- '$backend'
    "
    [[ $? -eq 0 ]] || { printf 'CLEANUP_ERROR server teardown %s\n' "$server_pid" >&2; cleanup_errors=$((cleanup_errors + 1)); }
    server_pid=
  fi
  [[ -z $case_root ]] || rm -f -- "$case_root/token"
  exit $((rc != 0 ? rc : cleanup_errors != 0))
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for file in "$server_bin" "$current_client" "$variant_client" "$pred_tools/bin/fio" "$pred_tools/bin/sshfs"; do
  [[ -x $file ]] || { printf 'missing executable %s\n' "$file" >&2; exit 2; }
done
sha256sum "$server_bin" "$current_client" "$variant_client" \
  "$root/current/src/client.cpp" "$root/current/src/server.cpp" \
  "$root/variant/src/client.cpp" "$pred_tools/bin/fio" "$pred_tools/bin/sshfs" > "$out/input-hashes.sha256"
"$pred_tools/bin/fio" --version > "$out/fio-version.txt"
"$pred_tools/bin/sshfs" --version > "$out/sshfs-version.txt" 2>&1
printf 'phase,repetition,role,client,write_MiB_per_second,write_seconds,mean_write_latency_us,p95_write_latency_ns,write_bytes,read_verify_bytes\n' > "$out/results.csv"

next_port() {
  local remote_cmd
  printf -v remote_cmd '%q ' python3 -c \
    'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()' "$server_ip"
  ssh -n -T -o BatchMode=yes "$server_host" "$remote_cmd"
}

start_server() {
  local env_file=$case_root/server-metrics.csv
  python3 -c 'import secrets; print(secrets.token_hex(32))' > "$case_root/token"
  chmod 600 "$case_root/token"
  port=$(next_port)
  [[ $port =~ ^[0-9]+$ ]]
  ssh -n -T -o BatchMode=yes "$server_host" "set -e; mkdir -p '$backend/work'; chmod 600 '$case_root/token'
    setsid env VBAURFS_METRICS=1 VBAURFS_METRICS_FILE='$env_file' \
      '$server_bin' --listen '$server_ip:$port' --export '$backend' --auth-token-file '$case_root/token' \
      > '$case_root/server.log' 2>&1 < /dev/null & printf '%s\n' \$!" > "$case_root/server.pid"
  server_pid=$(<"$case_root/server.pid")
  [[ $server_pid =~ ^[0-9]+$ ]] || { printf 'invalid server pid\n' >&2; return 1; }
  printf '%s\n' "$server_bin --listen $server_ip:$port --export $backend --auth-token-file $case_root/token" > "$case_root/server.argv"
  printf '%s\n' "$port" > "$case_root/port"
  for n in $(seq 1 200); do
    if ssh -n -T -o BatchMode=yes "$server_host" "ss -ltnH 'sport = :$port'" | grep -q LISTEN; then
      return 0
    fi
    if ! ssh -n -T -o BatchMode=yes "$server_host" "kill -0 '$server_pid' 2>/dev/null"; then
      cat "$case_root/server.log" >&2
      return 1
    fi
    sleep 0.05
  done
  printf 'server readiness timeout\n' >&2
  return 1
}

start_mount() {
  local role=$1 bin=$2
  : > "$case_root/client.argv"
  if [[ $role == ssh ]]; then
    printf '%s\n' "$pred_tools/bin/sshfs $server_host:$backend $mount_root -o BatchMode=yes,default_permissions,idmap=user" > "$case_root/client.argv"
    LD_LIBRARY_PATH="$pred_tools/lib64:$pred_tools/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
      "$pred_tools/bin/sshfs" "$server_host:$backend" "$mount_root" \
      -o BatchMode=yes,default_permissions,idmap=user > "$case_root/client.log" 2>&1 &
  else
    printf '%s\n' "$bin --server $server_ip:$port --mount $mount_root --auth-token-file $case_root/token" > "$case_root/client.argv"
    VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$case_root/client-metrics.csv" \
      "$bin" --server "$server_ip:$port" --mount "$mount_root" --auth-token-file "$case_root/token" \
      > "$case_root/client.log" 2>&1 &
  fi
  client_pid=$!
  printf '%s\n' "$client_pid" > "$case_root/client.pid"
  printf '%s\n' "${bin}" > "$case_root/client.path"
  for n in $(seq 1 200); do
    mountpoint -q "$mount_root" && return 0
    if ! kill -0 "$client_pid" 2>/dev/null; then
      cat "$case_root/client.log" >&2
      return 1
    fi
    sleep 0.05
  done
  printf 'client readiness timeout\n' >&2
  return 1
}

finish_case() {
  local role=$1
  if mountpoint -q "$mount_root"; then
    timeout -k 2 15 fusermount3 -u "$mount_root"
  fi
  for ((n = 0; n < 100; n++)); do
    kill -0 "$client_pid" 2>/dev/null || break
    sleep 0.05
  done
  if kill -0 "$client_pid" 2>/dev/null; then kill -TERM "$client_pid"; fi
  client_rc=0
  wait "$client_pid" || client_rc=$?
  printf '%s\n' "$client_rc" > "$case_root/client.exit-status"
  if [[ $client_rc != 0 && $role != ssh ]]; then
    printf 'client exit %s for %s\n' "$client_rc" "$case_root" >&2
    return "$client_rc"
  fi
  client_pid=
  [[ ! -e $case_root/token ]] || rm -f "$case_root/token"
  if mountpoint -q "$mount_root"; then printf 'mount leaked %s\n' "$mount_root" >&2; return 1; fi
  ssh -n -T -o BatchMode=yes "$server_host" "set -e; pid='$server_pid'; exe=\$(readlink /proc/\$pid/exe); [[ \$exe == '$server_bin' ]]; kill -TERM \$pid
    for n in \$(seq 1 100); do kill -0 \$pid 2>/dev/null || break; sleep 0.05; done
    if kill -0 \$pid 2>/dev/null; then exit 1; fi
    [[ ! -e /proc/\$pid/exe || \$(readlink /proc/\$pid/exe) == '$server_bin (deleted)' ]]
    rm -rf -- '$backend'
  "
  server_pid=
  if [[ $role != ssh ]]; then [[ -s $case_root/client-metrics.csv && -s $case_root/server-metrics.csv ]]; fi
}

run_case() {
  local phase=$1 repetition=$2 role=$3 size=$4 bin client_name
  case_root=$out/$phase-$repetition-$role
  mkdir -p "$case_root"
  case $role in
    control) bin=$current_client; client_name=current ;;
    candidate)
      if [[ $phase == placebo ]]; then bin=$current_client; client_name=current
      else bin=$variant_client; client_name=candidate; fi ;;
    ssh) bin=$pred_tools/bin/sshfs; client_name=ssh ;;
    *) printf 'bad role %s\n' "$role" >&2; return 2 ;;
  esac
  start_server
  start_mount "$role" "$bin"
  printf 'role=%s\nphase=%s\nrepetition=%s\n' "$role" "$phase" "$repetition" > "$case_root/config.txt"
  local rc=0
  local -a verify_args=(--verify=crc32c --verify_fatal=1 --verify_dump=1)
  if [[ $phase == warmup ]]; then verify_args=(); fi
  LD_LIBRARY_PATH="$pred_tools/lib64:$pred_tools/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
    "$pred_tools/bin/fio" --name="$phase-$repetition-$role" --filename="$mount_root/work/$phase-$repetition-$role.bin" \
    --rw=write --bs=1m --size="$size" --ioengine=sync --direct=0 --end_fsync=0 --unlink=1 \
    --output-format=json --output="$case_root/fio.json" "${verify_args[@]}" \
    > "$case_root/fio.stdout.log" 2> "$case_root/fio.stderr.log" || rc=$?
  printf '%s\n' "$rc" > "$case_root/fio.exit-status"
  if [[ $rc != 0 ]]; then
    cat "$case_root/fio.stderr.log" >&2
    return "$rc"
  fi
  finish_case "$role"
  python3 - "$phase" "$repetition" "$role" "$client_name" "$size" "$case_root/fio.json" "$out/results.csv" <<'PY'
import csv,json,sys
phase,repetition,role,client,size,source,dest=sys.argv[1:]
with open(source) as f: data=json.load(f)
job=data['jobs'][0]
assert size[-1] in ('k', 'm', 'g'), size
expected_bytes=int(size[:-1]) * {'k': 1024, 'm': 1048576, 'g': 1073741824}[size[-1]]
assert int(job['write']['io_bytes']) == expected_bytes, (job['write'],expected_bytes)
if phase != 'warmup':
    assert int(job['read']['io_bytes']) == expected_bytes, (job['read'],expected_bytes)
assert job['write']['runtime'] > 0
row=[phase,repetition,role,client,job['write']['bw_bytes']/1048576,
     job['write']['runtime']/1000,job['write']['lat_ns']['mean']/1000,
     job['write']['lat_ns'].get('percentile',{}).get('95.000000',0),
     job['write']['io_bytes'],job['read']['io_bytes']]
with open(dest,'a',newline='') as f: csv.writer(f).writerow(row)
print('WRITE_CASE phase=%s repetition=%s role=%s MiB_s=%.3f write_seconds=%.3f verified_read_bytes=%d' %
      (phase,repetition,role,row[4],row[5],row[-1]))
PY
  case_root=
}

if [[ ${VB_FUNCTIONS_ONLY:-0} == 1 ]]; then return 0; fi
for role in control ssh; do run_case warmup 0 "$role" 64m; done
for repetition in 1 2; do
  if ((repetition % 2)); then roles='control ssh'; else roles='ssh control'; fi
  for role in $roles; do run_case reference "$repetition" "$role" 512m; done
done
for comparison in ab placebo; do
  for repetition in 1 2 3; do
    if ((repetition % 2)); then roles='control candidate'; else roles='candidate control'; fi
    for role in $roles; do
      run_case "$comparison" "$repetition" "$role" 512m
    done
  done
done
printf 'WRITE_CAUSE_BATTERY_COMPLETE\n'
