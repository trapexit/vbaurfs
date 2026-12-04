#!/usr/bin/env bash
# Private iml39 -> iml310 controlled benchmark. Run on iml310.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
: "${VB_SESSION_ROOT:?set VB_SESSION_ROOT}"
: "${VB_LABEL:?set VB_LABEL}"
r=$VB_SESSION_ROOT
label=$VB_LABEL
server_host=${VB_SERVER_HOST:-iml39.nyp-lab.ms.com}
server_ip=${VB_SERVER_IP:-10.253.3.139}
server_bin=${VB_SERVER_BIN:-$r/base/build/vbaurfs-server}
server_process_bin=${VB_SERVER_PROCESS_BIN:-$server_bin}
client_bin=${VB_CLIENT_BIN:-$r/base/build/vbaurfs-client}
sshfs_bin=${VB_SSHFS_BIN:-$r/toolroot/usr/bin/sshfs}
bound=$r/harness/ssh-bound
mode=${VB_MODE:-profile}
metrics=${VB_METRICS:-0}
extra=()
if [[ -n ${VB_CLIENT_EXTRA:-} ]]; then read -r -a extra <<< "$VB_CLIENT_EXTRA"; fi
declare -a arms=(vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached local)
declare -A pids=()
runtime=$r/run/$label
server_ssh=
remote_pid=
case $mode in profile|full|mount-only|qd32|write-probe|multi-write-probe|read-probe|metadata-probe|fused-open-probe|tuning-probe|writeback-probe|synthetic-probe|latency-probe) ;; *) printf 'bad VB_MODE: %s\n' "$mode" >&2; exit 2;; esac
[[ $label =~ ^[a-zA-Z0-9._-]+$ ]] || { echo 'unsafe label' >&2; exit 2; }
[[ -x $client_bin && -x $sshfs_bin && -x $bound ]] || { echo 'missing client/tool binaries' >&2; exit 2; }
case $server_bin in "$r"/*) ;; *) echo 'server binary outside private root' >&2; exit 2;; esac
[[ ! -e $runtime ]] || { echo "runtime already exists: $runtime" >&2; exit 2; }
if [[ ${VB_ALLOW_LOOPBACK:-0} == 1 ]]; then
  [[ $server_host == "$(hostname -f)" && $server_ip == 127.0.0.1 ]] || \
    { echo 'loopback mode requires colocated server/host and 127.0.0.1' >&2; exit 2; }
else
  [[ $(hostname -f) == iml310* ]] || { echo 'must run on iml310' >&2; exit 2; }
fi
mkdir -p "$runtime" "$r/harness" "$r/toolroot"
chmod 700 "$runtime"
for arm in "${arms[@]}"; do mkdir -p "$r/mnt/$arm"; done

cleanup() {
  local rc=$? arm count=0
  trap - EXIT
  set +e
  for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached; do
    if mountpoint -q "$r/mnt/$arm"; then
      timeout -k 2 15 fusermount3 -u "$r/mnt/$arm"
    fi
    if [[ -n ${pids[$arm]-} ]]; then
      count=0
      while kill -0 "${pids[$arm]}" 2>/dev/null && ((count++ < 100)); do sleep 0.1; done
      kill -TERM "${pids[$arm]}" 2>/dev/null
      for ((count = 0; count < 100; count++)); do
        kill -0 "${pids[$arm]}" 2>/dev/null || break
        sleep 0.1
      done
      if kill -0 "${pids[$arm]}" 2>/dev/null; then
        printf 'CLEANUP-FAIL client did not exit: %s %s\n' "$arm" "${pids[$arm]}" >&2
        kill -KILL "${pids[$arm]}" 2>/dev/null
        rc=1
      fi
      wait "${pids[$arm]}" 2>/dev/null
    fi
  done
  if [[ -n $remote_pid ]]; then
    ssh -T "$server_host" kill -TERM "$remote_pid" >/dev/null 2>&1
  fi
  if [[ -n $server_ssh ]]; then wait "$server_ssh"; fi
  if [[ $metrics == 1 && -n ${artifacts:-} ]]; then
    scp -q -o BatchMode=yes "$server_host:$runtime/server-metrics.csv" "$artifacts/server-metrics.csv"
  fi
  for arm in "${arms[@]}"; do
    if mountpoint -q "$r/mnt/$arm"; then
      printf 'CLEANUP-FAIL still mounted: %s\n' "$r/mnt/$arm" >&2
      rc=1
    fi
  done
  printf 'cleanup_complete label=%s\n' "$label" >> "$runtime/cleanup.txt"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

fail() { printf 'FAIL: %s\n' "$*" >&2; return 1; }

printf 'session=%s\nlabel=%s\nmode=%s\nmetrics=%s\n' "$r" "$label" "$mode" "$metrics" > "$runtime/config.txt"
printf 'server_bin=%s\nclient_bin=%s\nsshfs_bin=%s\nclient_extra=%s\n' \
  "$server_bin" "$client_bin" "$sshfs_bin" "${VB_CLIENT_EXTRA:-}" >> "$runtime/config.txt"
sha256sum "$client_bin" "$sshfs_bin" > "$runtime/client-hashes.txt"
ssh -T "$server_host" "sha256sum '$server_bin'" > "$runtime/server-hashes.txt"
cp "$r/toolroot/networkfs-metadata.py" "$runtime/networkfs-metadata.py"
sha256sum "$runtime/networkfs-metadata.py" > "$runtime/metadata-hash.txt"

# Prepare identical-sized sources outside the mounts. Existing sources belong
# to this private fixture and are reused, matching its warm-server-cache model.
source_cmd='set -euo pipefail; r='"$r"'; mkdir -p "$r/export/sources"; for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached local; do mkdir -p "$r/export/work/$arm"; done; for f in read-a.bin read-b-r1.bin read-b-r2.bin read-b-r3.bin read-b-r4.bin read-b-r5.bin; do p="$r/export/sources/$f"; if [[ ! -f "$p" ]]; then dd if=/dev/zero of="$p" bs=1M count=2048 conv=fsync status=none; fi; [[ $(stat -c %s "$p") -eq 2147483648 ]]; done'
source_mib=2048
if [[ $mode == latency-probe || $mode == qd32 ]]; then
  source_mib=64
  export VBAURFS_SOURCE_BYTES=$((64 * 1024 * 1024))
  source_cmd='set -euo pipefail; r='"$r"'; mkdir -p "$r/export/sources"; for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached local; do mkdir -p "$r/export/work/$arm"; done; for f in read-a.bin read-b-r1.bin read-b-r2.bin read-b-r3.bin read-b-r4.bin read-b-r5.bin; do p="$r/export/sources/$f"; if [[ ! -f "$p" ]]; then dd if=/dev/zero of="$p" bs=1M count=64 conv=fsync status=none; fi; [[ $(stat -c %s "$p") -eq 67108864 ]]; done'
fi
ssh -T "$server_host" "$source_cmd"
for arm in "${arms[@]}"; do
  [[ ! $arm == local ]] || continue
  mkdir -p "$r/export/work/$arm"
done
for arm in "${arms[@]}"; do mountpoint -q "$r/mnt/$arm" && fail "already mounted: $arm"; done
mkdir -p "$r/mnt/local/sources"
for f in read-a.bin read-b-r{1..5}.bin; do
  p="$r/mnt/local/sources/$f"
  [[ -f $p ]] || dd if=/dev/zero of="$p" bs=1M count="$source_mib" conv=fsync status=none
  [[ $(stat -c %s "$p") -eq $((source_mib * 1024 * 1024)) ]]
done

umask 077
python3 -c 'import secrets; print(secrets.token_hex(32))' > "$runtime/token"
chmod 600 "$runtime/token"
ssh -T "$server_host" "mkdir -p '$runtime'; chmod 700 '$runtime'"
scp -q -o BatchMode=yes "$runtime/token" "$server_host:$runtime/token"
ssh -T "$server_host" "chmod 600 '$runtime/token'"
scp -q -o BatchMode=yes "$bound" "$server_host:$runtime/ssh-bound"
ssh -T "$server_host" "chmod 700 '$runtime/ssh-bound'"
printf -v port_cmd '%q ' python3 -c 'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()' "$server_ip"
port=$(ssh -T "$server_host" "$port_cmd")
endpoint=$server_ip:$port
server_argv=()
if [[ $metrics == 1 ]]; then
 server_argv+=(env "VBAURFS_METRICS=1" "VBAURFS_METRICS_FILE=$runtime/server-metrics.csv")
 if [[ -n ${VBAURFS_METRICS_INTERVAL_SECONDS:-} ]]; then
  [[ $VBAURFS_METRICS_INTERVAL_SECONDS =~ ^[1-9][0-9]*$ ]] || { echo 'VBAURFS_METRICS_INTERVAL_SECONDS must be positive' >&2; exit 2; }
  server_argv+=("VBAURFS_METRICS_INTERVAL_SECONDS=$VBAURFS_METRICS_INTERVAL_SECONDS")
 fi
fi
if [[ -n ${VB_SERVER_STRACE:-} ]]; then
  server_argv+=(strace -ff -tt -s 4096 -e trace=%file -o "$VB_SERVER_STRACE")
fi
server_argv+=("$server_bin" --listen "$endpoint" --export "$r/export" --auth-token-file "$runtime/token")
if [[ -n ${VB_SERVER_EXTRA:-} ]]; then read -r -a server_extra <<< "$VB_SERVER_EXTRA"; server_argv+=("${server_extra[@]}"); fi
printf '%q ' "${server_argv[@]}" > "$runtime/server.argv"; printf '\n' >> "$runtime/server.argv"
printf -v remote_cmd '%q ' "$runtime/ssh-bound" --stop-timeout 20 "${server_argv[@]}"
ssh -T "$server_host" "bash $remote_cmd" > "$runtime/server.log" 2>&1 &
server_ssh=$!
printf '%s\n' "$server_ssh" > "$runtime/server-ssh.pid"
for n in $(seq 1 200); do
  grep -q 'vbaurfs-server exporting' "$runtime/server.log" 2>/dev/null && break
  kill -0 "$server_ssh" 2>/dev/null || { cat "$runtime/server.log" >&2; exit 1; }
  sleep 0.1
done
grep -q 'vbaurfs-server exporting' "$runtime/server.log" || { cat "$runtime/server.log" >&2; exit 1; }
mapfile -t found < <(ssh -T "$server_host" 'ps -eo pid=,args=' | awk -v bin="$server_process_bin" '$2 == bin {print $1}')
[[ ${#found[@]} -eq 1 ]] || fail "expected one owned server pid, found ${#found[@]}"
remote_pid=${found[0]}
[[ $remote_pid =~ ^[0-9]+$ ]] || fail 'non-numeric server pid'
printf '%s\n' "$remote_pid" > "$runtime/server.pid"

export LD_LIBRARY_PATH="$r/toolroot/usr/lib64:$r/toolroot/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
# Private tools use absolute paths.  Do not let their user-owned fusermount3
# shadow the root-owned system helper; the earlier setuid bit cannot elevate.
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
mount_one() {
  local arm=$1
  shift
  local argv=("$@")
  local -a env=()
if [[ $metrics == 1 ]]; then
 env=("VBAURFS_METRICS=1" "VBAURFS_METRICS_FILE=$runtime/client-$arm-metrics.csv")
fi
if [[ -n ${VBAURFS_METRICS_INTERVAL_SECONDS:-} ]]; then
 [[ $metrics == 1 && $VBAURFS_METRICS_INTERVAL_SECONDS =~ ^[1-9][0-9]*$ ]] || fail 'VBAURFS_METRICS_INTERVAL_SECONDS must be positive and require VB_METRICS=1'
 env+=("VBAURFS_METRICS_INTERVAL_SECONDS=$VBAURFS_METRICS_INTERVAL_SECONDS")
fi
printf '%q ' "${argv[@]}" > "$runtime/$arm.argv"; printf '\n' >> "$runtime/$arm.argv"
  env "${env[@]}" "${argv[@]}" > "$runtime/$arm.log" 2>&1 &
  local pid=$!
  pids[$arm]=$pid
  printf '%s\n' "$pid" > "$runtime/$arm.pid"
  for n in $(seq 1 150); do
    mountpoint -q "$r/mnt/$arm" && return 0
    kill -0 "$pid" 2>/dev/null || { cat "$runtime/$arm.log" >&2; return 1; }
    sleep 0.1
  done
  printf 'mount timeout: %s\n' "$arm" >&2
  return 1
}
mount_one vb "$client_bin" --server "$endpoint" --mount "$r/mnt/vb" \
  --auth-token-file "$runtime/token" "${extra[@]}"
mount_one vb-uncached "$client_bin" --server "$endpoint" --mount "$r/mnt/vb-uncached" \
  --auth-token-file "$runtime/token" --attr-timeout 0 --entry-timeout 0 \
  --readdir-cache false --metadata-cache-timeout 0 "${extra[@]}"
ssh373=${SSH373_BIN:-$r/toolroot/ssh373/usr/bin/sshfs}
[[ -x $ssh373 ]] || fail 'SSHFS 3.7.3 binary is not staged'
"$sshfs_bin" --version > "$runtime/ssh377-version.txt" 2>&1
grep -q 'SSHFS version 3.7.7' "$runtime/ssh377-version.txt" || fail 'ssh377 version mismatch'
"$ssh373" --version > "$runtime/ssh373-version.txt" 2>&1
grep -q 'SSHFS version 3.7.3' "$runtime/ssh373-version.txt" || fail 'ssh373 version mismatch'
ssh_common=BatchMode=yes,default_permissions,idmap=user
if [[ -n ${VB_SSHFS_EXTRA:-} ]]; then
  ssh_common+=",$VB_SSHFS_EXTRA"
fi
mount_one ssh373 "$ssh373" "$server_host:$r/export" "$r/mnt/ssh373" \
  -f -o "$ssh_common"
mount_one ssh377 "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377" \
  -f -o "$ssh_common"
mount_one ssh377x4 "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377x4" \
  -f -o "$ssh_common,max_conns=4"
mount_one ssh377-uncached "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377-uncached" \
  -f -o BatchMode=yes,default_permissions,idmap=user,dir_cache=no,dcache_timeout=0,entry_timeout=0,attr_timeout=0,negative_timeout=0

cp "$0" "$runtime/mount-and-bench.sh"
sha256sum "$0" > "$runtime/harness.sha256"
connection_count=$(ss -tnH | awk -v peer="$endpoint" '$5 == peer {count++} END {print count + 0}')
printf 'startup endpoint=%s connections=%s\n' "$endpoint" "$connection_count" > "$runtime/vb-connection-count.txt"

# Original workload functions and their result logging are sourced unchanged.
# Its data-size and source checks still run before the function-only return.
export VBAURFS_FUNCTIONS_ONLY=1 VBAURFS_META_FILES=${VBAURFS_META_FILES:-2000} VBAURFS_META_DIRS=${VBAURFS_META_DIRS:-40}
source "$r/harness/run-fuse-battery.sh"
if [[ $mode == profile ]]; then
  for arm in vb ssh373 ssh377 ssh377x4 local; do
    run_fio "$arm" warmup 0 "$r/mnt/$arm" \
      --directory="$r/mnt/$arm/work" --filename_format="warmup-${arm}.\$jobnum.bin" \
      --rw=write --bs=1m --size=32m --numjobs=4 --ioengine=sync --direct=0 --unlink=1 \
      > "$r/logs/warmup-${arm}.out" 2>&1
  done
  for arm in vb ssh373 ssh377 ssh377x4 local; do run_arm "$arm" 1 "$r/mnt/$arm"; done
elif [[ $mode == full ]]; then
  env -u VBAURFS_FUNCTIONS_ONLY bash "$r/harness/run-fuse-battery.sh"
elif [[ $mode == qd32 ]]; then
  run_fio vb randread-4k-qd32 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-a.bin" \
    --rw=randread --readonly --bs=4k --size="${VBAURFS_SOURCE_BYTES:-2g}" --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" --direct=1 --iodepth=32 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1
elif [[ $mode == write-probe ]]; then
  run_fio vb write-buffered-1m 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="write-probe.\$jobnum.bin" \
    --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 \
    --fallocate=none --fsync=0 --fdatasync=0 --end_fsync=0 \
    --fsync_on_close=0 --do_verify=0 --unlink=1
elif [[ $mode == multi-write-probe ]]; then
  case ${VB_FALLOCATE_AB:-0} in
    0|1) ;;
    *) printf 'VB_FALLOCATE_AB must be 0 or 1\n' >&2; exit 2 ;;
  esac
  printf 'fallocate-ab=%s\n' "${VB_FALLOCATE_AB:-0}" >> "$runtime/config.txt"
  if [[ ${VB_FALLOCATE_AB:-0} == 1 ]]; then
    # Diagnostic counterfactual only. "keep" omits the flag, preserving fio's
    # default fallocate flavor; it does not mean --fallocate=keep_size.
    for target in vb ssh377x4; do
      for rep in 1 2 3 4 5; do
        if ((rep % 2)); then order=(keep none); else order=(none keep); fi
        for variant in "${order[@]}"; do
          arm="$target-$variant"
          fallocate_args=()
          if [[ $variant == none ]]; then fallocate_args=(--fallocate=none); fi
          run_fio "$arm" multi-write-1m-x4 "$rep" "$r/mnt/$target" \
            --directory="$r/mnt/$target/work" \
            --filename_format="$arm-fallocate-ab-r$rep.\$jobnum.bin" \
            --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 \
            --end_fsync=0 --unlink=1 "${fallocate_args[@]}"
        done
      done
    done
  else
    arms=(vb ssh377x4)
    for rep in 1 2 3 4 5; do
      if ((rep % 2)); then order=("${arms[@]}"); else order=(ssh377x4 vb); fi
      for arm in "${order[@]}"; do
        run_fio "$arm" multi-write-1m-x4 "$rep" "$r/mnt/$arm" \
          --directory="$r/mnt/$arm/work" \
          --filename_format="${arm}-probe-multi-write-r${rep}.\$jobnum.bin" \
          --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 \
          --end_fsync=0 --unlink=1
      done
    done
  fi
elif [[ $mode == read-probe ]]; then
  run_fio vb read-buffered-1m 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-b-r1.bin" \
    --rw=read --readonly --bs=1m --size=2g --ioengine=sync --direct=0 --invalidate=1
elif [[ $mode == writeback-probe ]]; then
  run_fio vb write-buffered-1m 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="writeback-single.\$jobnum.bin" \
    --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 \
    --end_fsync=1 --fsync_on_close=0 --do_verify=0 --unlink=1
  run_fio vb multi-write-1m-x4 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="writeback-multi.\$jobnum.bin" \
    --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 \
    --end_fsync=1 --fsync_on_close=0 --do_verify=0 --unlink=1
elif [[ $mode == metadata-probe ]]; then
  metadata_arms=(vb ssh373 ssh377 ssh377x4 local)
if [[ ${VB_METADATA_EXTENDED:-0} == 1 ]]; then
 metadata_arms=(vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached local)
fi
if [[ -n ${VB_METADATA_ARMS:-} ]]; then
 read -r -a metadata_arms <<< "$VB_METADATA_ARMS"
 ((${#metadata_arms[@]} > 0)) || fail 'VB_METADATA_ARMS must select at least one existing arm'
 for arm in "${metadata_arms[@]}"; do
  case $arm in vb|vb-uncached|ssh373|ssh377|ssh377x4|ssh377-uncached|local) ;; *) fail "unknown metadata arm: $arm" ;; esac
 done
fi
metadata_reps=${VB_METADATA_REPS:-1}
  [[ $metadata_reps =~ ^[1-9][0-9]*$ ]] || fail 'VB_METADATA_REPS must be positive'
  for ((rep = 1; rep <= metadata_reps; rep++)); do
    for arm in "${metadata_arms[@]}"; do
      run_metadata "$arm" "$rep" "$r/mnt/$arm"
      if [[ $arm == vb ]]; then
        mapfile -t client_sockets < <(ss -tnH | awk -v peer="$endpoint" '$5 == peer')
        printf '%s\n' "${client_sockets[@]}" > "$runtime/vb-connections-after-workload.txt"
        printf 'rep=%s post-workload connections=%s\n' "$rep" "${#client_sockets[@]}" >> "$runtime/vb-connection-count.txt"
        if [[ ${VB_EXPECTED_CLIENT_CONNECTIONS:-0} -gt 0 ]] &&
           ((${#client_sockets[@]} < VB_EXPECTED_CLIENT_CONNECTIONS)); then
          fail "expected ${VB_EXPECTED_CLIENT_CONNECTIONS} client connections after workload, observed ${#client_sockets[@]}"
        fi
      fi
    done
  done
  if [[ ${VB_RUNTIME_OPEN_PROBE:-0} == 1 ]]; then
    "$r/harness/runtime-open-probe.sh" "$r/mnt/vb/work" "$r/export/work" "$client_bin" "$server_host" "$remote_pid" | tee "$runtime/runtime-open-probe.txt"
  fi
  if [[ ${VB_ATTRIBUTES_PROBE:-0} == 1 ]]; then
    [[ $metrics == 1 ]] || fail 'the create-attribute proof requires VB_METRICS=1'
    python3 "$r/harness/create-attrs-probe.py" --root "$r/mnt/vb/work" \
      --backend "$r/export/work" --server-host "$server_host" \
      > "$runtime/create-attrs-probe.json"
  fi
elif [[ $mode == fused-open-probe ]]; then
  "$r/harness/runtime-open-probe.sh" "$r/mnt/vb/work" "$r/export/work" "$client_bin" "$server_host" "$remote_pid" | tee "$runtime/runtime-open-probe.txt"
elif [[ $mode == synthetic-probe ]]; then
  printf 'synthetic_mib=1\nsynthetic_chunk_bytes=16\n' >> "$runtime/config.txt"
  for direction in upload download; do
    client_metrics=$runtime/synthetic-client-$direction-metrics.csv
    timeout -k 5 55 env VBAURFS_METRICS=1 \
      VBAURFS_METRICS_FILE="$client_metrics" \
      VBAURFS_METRICS_INTERVAL_SECONDS=1 \
      "$client_bin" --server "$endpoint" --auth-token-file "$runtime/token" \
      --benchmark "$direction" --benchmark-mib 1 --benchmark-chunk 16 \
      > "$runtime/synthetic-$direction.log" 2>&1
    cat "$runtime/synthetic-$direction.log"
    [[ -s $client_metrics ]] || fail "synthetic proof requires $direction client metrics"
  done
elif [[ $mode == tuning-probe ]]; then
  run_fio vb write-buffered-1m 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="tuning-write.\$jobnum.bin" \
    --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 --end_fsync=0 --unlink=1
  run_fio vb read-buffered-1m 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-b-r1.bin" \
    --rw=read --readonly --bs=1m --size=2g --ioengine=sync --direct=0 --invalidate=1
  run_fio vb read-direct-1m 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-a.bin" \
    --rw=read --readonly --bs=1m --size=2g --ioengine=sync --direct=1 --invalidate=1
  run_fio vb multi-read-1m-x4 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-a.bin" \
    --rw=read --readonly --bs=1m --size=512m --offset_increment=512m \
    --numjobs=4 --ioengine=sync --direct=1 --invalidate=1
  run_fio vb randread-4k-qd32 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-a.bin" \
    --rw=randread --readonly --bs=4k --size="${VBAURFS_SOURCE_BYTES:-2g}" --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" --direct=1 --iodepth=32 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1
  run_fio vb multi-write-1m-x4 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="tuning-multi-write.\$jobnum.bin" \
    --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 --end_fsync=0 --unlink=1
  for arm in vb ssh373 ssh377 ssh377x4 local; do
    run_metadata "$arm" 1 "$r/mnt/$arm"
  done
fi
if [[ $mode == latency-probe ]]; then
  export VBAURFS_META_FILES="${VBAURFS_META_FILES:-800}" VBAURFS_META_DIRS="${VBAURFS_META_DIRS:-16}"
  latency_arms=(vb ssh377 ssh377x4)
  for arm in "${latency_arms[@]}"; do
    run_fio "$arm" latency-warmup 0 "$r/mnt/$arm" \
      --filename="$r/mnt/$arm/work/latency-warmup.bin" \
      --rw=randwrite --bs=4k --size=64m --ioengine=sync --direct=1 \
      --number_ios=64 --randseed=731 --norandommap=1 --unlink=1
  done
  for rep in 1 2 3 4 5; do
    if ((rep % 2)); then order=(vb ssh377 ssh377x4); else order=(ssh377x4 ssh377 vb); fi
    for arm in "${order[@]}"; do
      run_fio "$arm" randwrite-4k-qd1 "$rep" "$r/mnt/$arm" \
        --filename="$r/mnt/$arm/work/randwrite-4k-r${rep}.bin" \
        --rw=randwrite --bs=4k --size=64m --ioengine=sync --direct=1 \
        --number_ios=4000 --randseed=731 --norandommap=1 \
        --verify=crc32c --verify_fatal=1 --verify_dump=1 --unlink=1
      run_fio "$arm" randread-4k-qd1 "$rep" "$r/mnt/$arm" \
        --filename="$r/mnt/$arm/sources/read-a.bin" --readonly \
        --rw=randread --bs=4k --size=64m --ioengine=sync --direct=1 \
        --number_ios=4000 --randseed=731 --norandommap=1
      run_fio "$arm" randread-4k-qd32 "$rep" "$r/mnt/$arm" \
        --filename="$r/mnt/$arm/sources/read-a.bin" --readonly \
        --rw=randread --bs=4k --size=64m \
        --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" --direct=1 \
        --iodepth=32 --number_ios=10000 --randseed=731 --norandommap=1
      run_fio "$arm" read-direct-128k "$rep" "$r/mnt/$arm" \
        --filename="$r/mnt/$arm/sources/read-b-r${rep}.bin" --readonly \
        --rw=read --bs=128k --size=64m --ioengine=sync --direct=1 --invalidate=1
    done
  done
  metadata_arms=(vb vb-uncached ssh377 ssh377-uncached)
  for rep in 1 2 3 4 5; do
    if ((rep % 2)); then
      order=("${metadata_arms[@]}")
    else
      order=(ssh377-uncached ssh377 vb-uncached vb)
    fi
    for arm in "${order[@]}"; do run_metadata "$arm" "$rep" "$r/mnt/$arm"; done
  done
fi
# Periodic snapshots precede preservation and the EXIT teardown. A nonempty
# file is a transport/naming check only; phase-specific counts are validated
# separately by the analysis, never inferred from filename presence.
if [[ $metrics == 1 && ${VBAURFS_METRICS_INTERVAL_SECONDS:-} =~ ^[1-9][0-9]*$ ]]; then
  sleep "$((VBAURFS_METRICS_INTERVAL_SECONDS + 1))"
  [[ -s $runtime/client-vb-metrics.csv ]] || fail 'preservation blocked: missing/empty client-vb-metrics.csv'
  case $(ssh -T "$server_host" "if test -s '$runtime/server-metrics.csv'; then printf present; else printf absent; fi") in
    present) printf 'periodic_metric_files_verified=true\n' >> "$runtime/config.txt" ;;
    *) fail 'preservation blocked: missing/empty remote server-metrics.csv' ;;
  esac
fi
# Keep every measured run byte-separated without taking compiler logs.
if [[ $mode != mount-only && $mode != fused-open-probe && $mode != synthetic-probe && ! -s $r/receipts/trial-order.jsonl ]]; then
  fail 'no measured trials recorded'
fi
# The throwaway shared secret is not measurement evidence. It is no longer
# needed after both endpoints finished, and must never enter artifacts.
rm -f "$runtime/token"
[[ ! -e $runtime/token ]] || fail 'preservation refused: client auth token remains'
artifacts=$r/artifacts/$label
mkdir -p "$artifacts/logs"
cp -a "$runtime" "$artifacts/runtime"
if [[ $metrics == 1 ]]; then
  scp -q -o BatchMode=yes "$server_host:$runtime/server-metrics.csv" "$artifacts/server-metrics.csv" || \
    printf 'server metrics unavailable after teardown; client metrics and workload receipts retained\n' > "$artifacts/server-metrics.unavailable"
fi
[[ ! -d $r/receipts ]] || mv "$r/receipts" "$artifacts/receipts"
[[ ! -d $r/logs/fio ]] || mv "$r/logs/fio" "$artifacts/logs/fio"
for f in "$r/logs"/warmup-*.out; do
  [[ ! -f $f ]] || mv "$f" "$artifacts/logs/"
done
