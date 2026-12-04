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
declare -a arms=(vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached local control candidate placebo)
declare -A pids=()
runtime=$r/run/$label
server_ssh=
remote_pid=
case $mode in profile|full|mount-only|qd32|write-probe|variable-write-probe|multi-write-probe|read-probe|metadata-probe|fused-open-probe|tuning-probe|writeback-probe|pair-ab) ;; *) printf 'bad VB_MODE: %s\n' "$mode" >&2; exit 2;; esac
[[ $label =~ ^[a-zA-Z0-9._-]+$ ]] || { echo 'unsafe label' >&2; exit 2; }
[[ -x $client_bin && -x $sshfs_bin && -x $bound ]] || { echo 'missing client/tool binaries' >&2; exit 2; }
case $server_bin in "$r"/*) ;; *) echo 'server binary outside private root' >&2; exit 2;; esac
[[ ! -e $runtime ]] || { echo "runtime already exists: $runtime" >&2; exit 2; }
[[ $(hostname -f) == iml310* ]] || { echo 'must run on iml310' >&2; exit 2; }
mkdir -p "$runtime" "$r/harness" "$r/toolroot"
chmod 700 "$runtime"
for arm in "${arms[@]}"; do mkdir -p "$r/mnt/$arm"; done

cleanup() {
  local rc=$? arm count=0
  trap - EXIT
  set +e
  for arm in "${arms[@]}"; do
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
ssh -T "$server_host" "$source_cmd"
for arm in "${arms[@]}"; do
  [[ ! $arm == local ]] || continue
  mkdir -p "$r/export/work/$arm"
done
for arm in "${arms[@]}"; do mountpoint -q "$r/mnt/$arm" && fail "already mounted: $arm"; done
mkdir -p "$r/mnt/local/sources"
for f in read-a.bin read-b-r{1..5}.bin; do
  p="$r/mnt/local/sources/$f"
  [[ -f $p ]] || dd if=/dev/zero of="$p" bs=1M count=2048 conv=fsync status=none
  [[ $(stat -c %s "$p") -eq 2147483648 ]]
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
export PATH="$r/toolroot/usr/bin:$PATH"
mount_one() {
  local arm=$1
  shift
  local argv=("$@")
  local -a env=()
  local probe_library=''
  if [[ ${VB_MALLOC_ALLOCATION_PROBE:-0} == 1 && $arm == vb ]]; then
    [[ $mode == write-probe || $mode == variable-write-probe ]] || fail 'VB_MALLOC_ALLOCATION_PROBE requires a write-probe mode'
    probe_library=${VB_MALLOC_ALLOCATION_LIBRARY:-}
    [[ -r $probe_library ]] || fail 'VB_MALLOC_ALLOCATION_LIBRARY must name the readable probe library'
    env+=("LD_PRELOAD=$probe_library${LD_PRELOAD:+:$LD_PRELOAD}")
    env+=("VBAURFS_MALLOC_REPORT=$runtime/vb-malloc-report.txt")
  fi
if [[ $metrics == 1 ]]; then
 env+=("VBAURFS_METRICS=1" "VBAURFS_METRICS_FILE=$runtime/client-$arm-metrics.csv")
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
if [[ $mode != pair-ab ]]; then
  mount_one vb "$client_bin" --server "$endpoint" --mount "$r/mnt/vb" \
    --auth-token-file "$runtime/token" "${extra[@]}"
  mount_one vb-uncached "$client_bin" --server "$endpoint" --mount "$r/mnt/vb-uncached" \
    --auth-token-file "$runtime/token" --attr-timeout 0 --entry-timeout 0 \
    --readdir-cache false --metadata-cache-timeout 0 "${extra[@]}"
else
  : "${VB_CANDIDATE_BIN:?set VB_CANDIDATE_BIN for pair-ab}"
  : "${VB_PLACEBO_BIN:?set VB_PLACEBO_BIN for pair-ab}"
  cmp -s "$client_bin" "$VB_PLACEBO_BIN" || fail 'the placebo must contain the exact baseline binary'
  if cmp -s "$client_bin" "$VB_CANDIDATE_BIN"; then
    fail 'the measured candidate binary must differ from the baseline'
  fi
  for binary in "$client_bin" "$VB_CANDIDATE_BIN" "$VB_PLACEBO_BIN"; do
    case $binary in "$r"/*) ;; *) printf 'pair binary outside private root: %s\n' "$binary" >&2; exit 2;; esac
    [[ -x $binary ]] || fail "missing pair binary: $binary"
  done
  ssh -Tn -o BatchMode=yes "$server_host" "mkdir -p '$r/export/work' '$r/export/sources'"
  mount_one control "$client_bin" --server "$endpoint" --mount "$r/mnt/control" \
    --auth-token-file "$runtime/token" "${extra[@]}"
  mount_one candidate "$VB_CANDIDATE_BIN" --server "$endpoint" --mount "$r/mnt/candidate" \
    --auth-token-file "$runtime/token" "${extra[@]}"
  mount_one placebo "$VB_PLACEBO_BIN" --server "$endpoint" --mount "$r/mnt/placebo" \
    --auth-token-file "$runtime/token" "${extra[@]}"
  for arm in control candidate placebo; do mkdir -p "$r/mnt/$arm/work"; done
fi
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
if [[ $mode != pair-ab ]]; then
  mount_one ssh373 "$ssh373" "$server_host:$r/export" "$r/mnt/ssh373" \
    -f -o "$ssh_common"
  mount_one ssh377 "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377" \
    -f -o "$ssh_common"
  mount_one ssh377x4 "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377x4" \
    -f -o "$ssh_common,max_conns=4"
  mount_one ssh377-uncached "$sshfs_bin" "$server_host:$r/export" "$r/mnt/ssh377-uncached" \
    -f -o BatchMode=yes,default_permissions,idmap=user,dir_cache=no,dcache_timeout=0,entry_timeout=0,attr_timeout=0,negative_timeout=0
fi

cp "$0" "$runtime/mount-and-bench.sh"
sha256sum "$0" > "$runtime/harness.sha256"
connection_count=$(ss -tnH | awk -v peer="$endpoint" '$5 == peer {count++} END {print count + 0}')
printf 'startup endpoint=%s connections=%s\n' "$endpoint" "$connection_count" > "$runtime/vb-connection-count.txt"

# Original workload functions and their result logging are sourced unchanged.
# Its data-size and source checks still run before the function-only return.
export VBAURFS_FUNCTIONS_ONLY=1 VBAURFS_META_FILES=${VBAURFS_META_FILES:-2000} VBAURFS_META_DIRS=${VBAURFS_META_DIRS:-40}
if [[ $mode == pair-ab ]]; then
  export VBAURFS_CHECK_READ_SOURCES=0
fi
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
elif [[ $mode == pair-ab ]]; then
  [[ -r $r/harness/verify-pattern-file.py ]] || fail 'missing the backend byte verifier'
  pair_reps=${VB_PAIR_REPS:-9}
  [[ $pair_reps =~ ^[1-9][0-9]*$ ]] || fail 'VB_PAIR_REPS must be positive'
  pair_write() {
    local study=$1 arm=$2 kind=$3 rep=$4
    local jobs=1 file_bytes=2147483648 job file_prefix result
    if [[ $kind == multi ]]; then
      jobs=4
      file_bytes=536870912
    elif [[ $kind != single ]]; then
      fail "unknown pair workload: $kind"
    fi
    file_prefix="${study}-${arm}-${kind}-r${rep}"
    run_fio "$arm" "${study}-${kind}" "$rep" "$r/mnt/$arm" \
      --directory="$r/mnt/$arm/work" \
      --filename_format="${file_prefix}.\$jobnum.bin" \
      --rw=write --bs=1m --size="$file_bytes" --numjobs="$jobs" \
      --ioengine=sync --direct=0 --fallocate=none --fsync=0 --fdatasync=0 \
      --end_fsync=0 --fsync_on_close=0 --do_verify=0 --buffer_pattern=0x5a \
      --randseed=12345 --randrepeat=1 --unlink=0
    result="$r/receipts/fio/${study}-${kind}-${arm}-r${rep}.json"
    python3 - "$result" "$jobs" "$file_bytes" <<'PY_PAIR'
import json,sys
with open(sys.argv[1],encoding='ascii') as stream:
    report=json.load(stream)
assert len(report['jobs']) == int(sys.argv[2]), len(report['jobs'])
for job in report['jobs']:
    assert int(job['error']) == 0, job
    assert int(job['write']['io_bytes']) == int(sys.argv[3]), job['write']
    assert float(job['write']['bw_bytes']) > 0, job['write']
PY_PAIR
    # FIO expands $jobnum from zero in --filename_format on this pinned binary.
    for ((job = 0; job < jobs; job++)); do
      ssh -Tn -o BatchMode=yes "$server_host" \
        python3 "$r/harness/verify-pattern-file.py" \
        --path "$r/export/work/${file_prefix}.${job}.bin" \
        --expected-bytes "$file_bytes" --expected-value 0x5a \
        --delete-after-pass >> "$r/receipts/pattern-verify.jsonl"
    done
  }
  # One unmeasured full-file CRC32C validation and mechanism warm-up per client.
  for arm in control candidate placebo; do
    run_fio "$arm" warmup 0 "$r/mnt/$arm" \
      --directory="$r/mnt/$arm/work" \
      --filename_format="warmup-${arm}.\$jobnum.bin" \
      --rw=write --bs=1m --size=32m --numjobs=4 --ioengine=sync --direct=0 \
      --fallocate=none --do_verify=1 --verify=crc32c --verify_fatal=1 \
      --randseed=12345 --randrepeat=1 --verify_state_save=0 --unlink=1
  done
  for study in actual placebo; do
    if [[ $study == actual ]]; then
      counterpart=candidate
    else
      counterpart=placebo
    fi
    for ((rep = 1; rep <= pair_reps; rep++)); do
      if ((rep % 2)); then
        pair_order=(control "$counterpart")
      else
        pair_order=("$counterpart" control)
      fi
      for kind in single multi; do
        for arm in "${pair_order[@]}"; do
          pair_write "$study" "$arm" "$kind" "$rep"
        done
      done
    done
  done
elif [[ $mode == qd32 ]]; then
  run_fio vb randread-4k-qd32 1 "$r/mnt/vb" \
    --filename="$r/mnt/vb/sources/read-a.bin" \
    --rw=randread --readonly --bs=4k --size=2g --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" --direct=1 --iodepth=32 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1
elif [[ $mode == write-probe ]]; then
  run_fio vb write-buffered-1m 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="allocation-probe.\$jobnum.bin" \
    --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 \
    --fallocate=none --fsync=0 --fdatasync=0 --end_fsync=0 \
    --fsync_on_close=0 --do_verify=0 --buffer_pattern=0x5a --unlink=0
elif [[ $mode == variable-write-probe ]]; then
  mkdir -p "$r/receipts"
  [[ -r $r/harness/vary-offset-payload.py ]] || fail 'missing offset-varying payload helper'
  python3 "$r/harness/vary-offset-payload.py" write \
    --path "$r/mnt/vb/work/vary-offset.0.bin" \
    --chunks 2048 --chunk-bytes 1048576 | tee "$r/receipts/vary-offset-source.json"
  ssh -Tn -o BatchMode=yes "$server_host" \
    python3 "$r/harness/vary-offset-payload.py" verify \
    --path "$r/export/work/vary-offset.0.bin" \
    --chunks 2048 --chunk-bytes 1048576 --delete-after-pass | tee "$r/receipts/vary-offset-backend.json"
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
    --rw=randread --readonly --bs=4k --size=2g --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" --direct=1 --iodepth=32 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1
  run_fio vb multi-write-1m-x4 1 "$r/mnt/vb" \
    --directory="$r/mnt/vb/work" \
    --filename_format="tuning-multi-write.\$jobnum.bin" \
    --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 --end_fsync=0 --unlink=1
  for arm in vb ssh373 ssh377 ssh377x4 local; do
    run_metadata "$arm" 1 "$r/mnt/$arm"
  done
fi
# Keep every measured run byte-separated without taking compiler logs.
if [[ $mode != mount-only && $mode != fused-open-probe && $mode != variable-write-probe && ! -s $r/receipts/trial-order.jsonl ]]; then
  fail 'no measured trials recorded'
fi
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
