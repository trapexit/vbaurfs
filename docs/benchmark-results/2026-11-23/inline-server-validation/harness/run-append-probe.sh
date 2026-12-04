#!/usr/bin/env bash
# Source-bound append comparison. Run on the iml310 client.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
R=${1:?private session root}
MODE=${2:-baseline}
REPS=${REPS:-3}
ITERS=${APPEND_ITERS:-4096}
BLOCK=${APPEND_BLOCK:-16384}
METRICS=${RUN_METRICS:-0}
server_host=${SERVER_HOST:-iml39.nyp-lab.ms.com}
server_bin=${VB_SERVER_BIN:-$R/build/vbaurfs-server}
client_bin=${VB_CLIENT_BIN:-$R/build/vbaurfs-client}
root=$R
case $root in /dev/shm/vbaurfs-perf-ops.[A-Za-z0-9]*) ;; *) echo 'unsafe session root' >&2; exit 2;; esac
[[ $MODE =~ ^[A-Za-z0-9._-]+$ && $REPS =~ ^[1-9][0-9]*$ && $ITERS =~ ^[1-9][0-9]*$ && $BLOCK =~ ^[1-9][0-9]*$ ]] || { echo 'bad parameters' >&2; exit 2; }
[[ -x $server_bin && -x $client_bin && -x $root/replay/harness/ssh-bound ]] || { echo 'missing baseline or helper' >&2; exit 2; }
ssh_bin=$root/replay/toolroot/usr/bin/sshfs
micro=$root/replay/toolroot/usr/bin/networkfs-microprobe
bound=$root/replay/harness/ssh-bound
[[ -x $ssh_bin && -x $micro ]] || { echo 'missing replay binaries' >&2; exit 2; }
server_ip=$(getent ahostsv4 "$server_host" | awk 'NR == 1 {print $1}')
[[ $server_ip =~ ^[0-9.]+$ ]] || { echo 'no server address' >&2; exit 2; }
export LD_LIBRARY_PATH="$root/replay/toolroot/usr/lib64:$root/replay/toolroot/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
run=$root/run/${MODE}-$(date +%Y%m%dT%H%M%S)-$RANDOM
live=$root/live/$(basename "$run")
mkdir -p "$run" "$live/mnt" "$live/export/work"
ssh -o BatchMode=yes "$server_host" "mkdir -p '$live/export/work' && chmod 700 '$live'"
server_ssh=
declare -a mounts=() client_pids=()
cleanup() {
  local rc=$? arm pid
  trap '' INT TERM
  set +e
  for arm in "${mounts[@]}"; do timeout 20 fusermount3 -u "$live/mnt/$arm"; done
  for pid in "${client_pids[@]}"; do kill -INT "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; done
  if [[ -n $server_ssh ]]; then kill -TERM "$server_ssh" 2>/dev/null; wait "$server_ssh" 2>/dev/null; fi
  printf 'rc=%s\n' "$rc" > "$run/cleanup-status.txt"
  if [[ $METRICS == 1 ]]; then
    cp "$live/client-metrics.csv" "$run/client-metrics.csv" 2>/dev/null || :
    scp -q -o BatchMode=yes "$server_host:$live/server-metrics.csv" "$run/server-metrics.csv" 2>/dev/null || :
  fi
  ssh -o BatchMode=yes "$server_host" "ps -eo pid=,args=" | awk -v bin="$server_bin" '$2 == bin {print}' > "$run/leftover-server.txt"
  test ! -s "$run/leftover-server.txt" || printf 'LEFTOVER SERVER\n' >> "$run/cleanup-status.txt"
  for arm in "${mounts[@]}"; do mountpoint -q "$live/mnt/$arm" && printf 'leftover mount %s\n' "$arm" >> "$run/cleanup-status.txt"; done
  rm -f "$run/token" "$live/token"
  ssh -o BatchMode=yes "$server_host" "rm -f '$live/token'; rm -rf '$live/export' '$live/run' '$live'" </dev/null
  rm -rf "$live"
  printf 'cleanup complete\n' >> "$run/cleanup-status.txt"
  exit "$rc"
}
trap cleanup EXIT
printf 'mode=%s reps=%s block_bytes=%s iterations=%s metrics=%s\n' "$MODE" "$REPS" "$BLOCK" "$ITERS" "$METRICS" > "$run/config.txt"
printf 'client=%s\nserver=%s\nsshfs=%s\nmicro=%s\n' "$client_bin" "$server_bin" "$ssh_bin" "$micro" >> "$run/config.txt"
sha256sum "$client_bin" "$ssh_bin" "$micro" "$0" > "$run/client-input-hashes.txt"
ssh -o BatchMode=yes "$server_host" "sha256sum '$server_bin' '$R/replay/harness/ssh-bound'" > "$run/server-input-hashes.txt"
"$ssh_bin" --version > "$run/sshfs-version.txt" 2>&1
umask 077
python3 -c 'import secrets; print(secrets.token_hex(32))' > "$run/token"
chmod 600 "$run/token"
ssh -o BatchMode=yes "$server_host" "mkdir -p '$live'; chmod 700 '$live'"
scp -q -o BatchMode=yes "$run/token" "$server_host:$live/token"
ssh -o BatchMode=yes "$server_host" "chmod 600 '$live/token'"
port=$(ssh -o BatchMode=yes "$server_host" "python3 -c 'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()' '$server_ip'")
[[ $port =~ ^[0-9]+$ ]] || exit 1
printf 'endpoint=%s:%s\n' "$server_ip" "$port" > "$run/endpoint.txt"
server_args=("$server_bin" --listen "$server_ip:$port" --export "$live/export" --auth-token-file "$live/token")
client_args=(--mount "$live/mnt/vb" --server "$server_ip:$port" --auth-token-file "$run/token")
if [[ $METRICS == 1 ]]; then
  server_args=(env VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$live/server-metrics.csv" "${server_args[@]}")
  client_args=(env VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$live/client-metrics.csv" "$client_bin" "${client_args[@]}")
else
  client_args=("$client_bin" "${client_args[@]}")
fi
printf -v server_cmd '%q ' "$bound" --stop-timeout 5 --stop-signal INT "${server_args[@]}"
ssh -T -o BatchMode=yes "$server_host" "bash $server_cmd" > "$run/server.log" 2>&1 &
server_ssh=$!
for n in $(seq 1 150); do grep -q 'vbaurfs-server exporting' "$run/server.log" && break; sleep 0.1; done
grep -q 'vbaurfs-server exporting' "$run/server.log" || { cat "$run/server.log" >&2; exit 1; }
mapfile -t server_pids < <(ssh -o BatchMode=yes "$server_host" "ps -eo pid=,args=" | awk -v bin="$server_bin" '$2 == bin {print $1}')
[[ ${#server_pids[@]} == 1 && ${server_pids[0]} =~ ^[0-9]+$ ]] || { echo 'server identity mismatch' >&2; exit 1; }
printf '%s\n' "${server_pids[0]}" > "$run/server.pid"
start_mount() {
  local arm=$1; shift
  mkdir -p "$live/mnt/$arm"
  "$bound" --stop-timeout 5 --stop-signal INT "$@" > "$run/$arm.log" 2>&1 &
  last_pid=$!
  client_pids+=("$last_pid")
  for n in $(seq 1 150); do mountpoint -q "$live/mnt/$arm" && break; kill -0 "$last_pid" 2>/dev/null || break; sleep 0.1; done
  if ! mountpoint -q "$live/mnt/$arm"; then cat "$run/$arm.log" >&2; return 1; fi
  mounts+=("$arm")
}
mkdir -p "$live/mnt/vb" "$live/export/work/vb"
start_mount vb "${client_args[@]}"
common=BatchMode=yes,default_permissions,idmap=user
ssh -o BatchMode=yes "$server_host" "mkdir -p '$live/export/work/vb' '$live/export/work/ssh377' '$live/export/work/ssh377x4' '$live/export/work/ssh377-uncached'"
start_mount ssh377 "$ssh_bin" "$server_host:$live/export" "$live/mnt/ssh377" -f -o "$common"
start_mount ssh377x4 "$ssh_bin" "$server_host:$live/export" "$live/mnt/ssh377x4" -f -o "$common,max_conns=4"
start_mount ssh377-uncached "$ssh_bin" "$server_host:$live/export" "$live/mnt/ssh377-uncached" -f -o BatchMode=yes,default_permissions,idmap=user,dir_cache=no,dcache_timeout=0,entry_timeout=0,attr_timeout=0,negative_timeout=0
expected_sha=$(timeout 20 python3 -c 'import hashlib,sys; n=int(sys.argv[1]); print(hashlib.sha256(b"Z" * n).hexdigest())' "$((BLOCK * ITERS))")
printf 'expected_sha256=%s expected_bytes=%s\n' "$expected_sha" "$((BLOCK * ITERS))" > "$run/content-expectation.txt"
arms=(vb ssh377 ssh377x4 ssh377-uncached)
for arm in "${arms[@]}"; do
  timeout -k 5 120 "$micro" append "$live/mnt/$arm/work/$arm/warmup.bin" "$BLOCK" 128 > "$run/warmup-$arm.out" 2> "$run/warmup-$arm.err"
  grep -q '^RESULT mode=append ' "$run/warmup-$arm.out"
done
for ((rep=1; rep<=REPS; rep++)); do
  if ((rep % 2)); then order=("${arms[@]}"); else order=(ssh377-uncached ssh377x4 ssh377 vb); fi
  for arm in "${order[@]}"; do
    out=$run/append-$arm-r$rep.out
    rel=work/$arm/append-r$rep.bin
    start=$(date +%s%N)
    rc=0
    timeout -k 5 120 "$micro" append "$live/mnt/$arm/$rel" "$BLOCK" "$ITERS" > "$out" 2> "$run/append-$arm-r$rep.err" || rc=$?
    end=$(date +%s%N)
    if [[ $rc == 0 ]] && grep -q '^RESULT mode=append ' "$out" && grep -q "operation_bytes=$((BLOCK * ITERS))" "$out"; then
      actual=$(ssh -o BatchMode=yes "$server_host" "sha256sum '$live/export/$rel'" | awk '{print $1}')
      [[ $actual == "$expected_sha" ]] || { echo "content mismatch: $arm r$rep" >&2; exit 1; }
      printf '{"arm":"%s","rep":%s,"start_ns":%s,"end_ns":%s,"content_sha256":"%s","status":"passed"}\n' "$arm" "$rep" "$start" "$end" "$actual" >> "$run/trials.jsonl"
    else
      printf '{"arm":"%s","rep":%s,"rc":%s,"status":"failed"}\n' "$arm" "$rep" "$rc" >> "$run/trials-failures.jsonl"
      echo "append failed: $arm r$rep rc=$rc" >&2; cat "$run/append-$arm-r$rep.err" >&2; exit 1
    fi
  done
done
printf 'APPEND_PROBE_PASS arms=%d reps=%d block=%s iterations=%s\n' "${#arms[@]}" "$REPS" "$BLOCK" "$ITERS"
