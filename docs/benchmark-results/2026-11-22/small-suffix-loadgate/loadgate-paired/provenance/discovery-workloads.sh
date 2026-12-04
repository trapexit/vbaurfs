#!/usr/bin/env bash
# Supported-workload discovery against all staged arms. Functions loaded after
# the frozen battery library; $r and log_trial/run_fio come from its caller.
run_discovery() {
  mkdir -p "$r/receipts/micro" "$r/logs/micro"
  local reps=${VB_DISCOVERY_REPS:-3}
  local runtime_s=${VB_DISCOVERY_RUNTIME:-5}
  local append_bytes=${VB_APPEND_BYTES:-16384}
  local append_iterations=${VB_APPEND_ITERATIONS:-4096}
  local micro="$r/toolroot/usr/bin/networkfs-microprobe"
  local arm root rep seed i rc
  local -a order=()
  local -a arms=(vb vb-uncached ssh377x4 ssh377 ssh373 ssh377-uncached local)
  if [[ -n ${VB_DISCOVERY_ARMS:-} ]]; then read -r -a arms <<< "$VB_DISCOVERY_ARMS"; fi
  [[ $reps =~ ^[1-9][0-9]*$ ]] || { printf 'invalid VB_DISCOVERY_REPS=%s\n' "$reps" >&2; return 2; }
  [[ $runtime_s =~ ^[1-9][0-9]*$ ]] || { printf 'invalid VB_DISCOVERY_RUNTIME=%s\n' "$runtime_s" >&2; return 2; }
  [[ $append_bytes =~ ^[1-9][0-9]*$ && $append_bytes -le 65536 ]] || { printf 'invalid VB_APPEND_BYTES=%s\n' "$append_bytes" >&2; return 2; }
  [[ $append_iterations =~ ^[1-9][0-9]*$ && $append_iterations -le 65536 ]] || { printf 'invalid VB_APPEND_ITERATIONS=%s\n' "$append_iterations" >&2; return 2; }
  [[ -x $micro ]] || { printf 'missing microprobe: %s\n' "$micro" >&2; return 2; }
  local -a arm
  for arm in "${arms[@]}"; do
    case $arm in vb|vb-uncached|ssh373|ssh377|ssh377x4|ssh377-uncached|local) ;;
      *) printf 'unknown discovery arm: %s\n' "$arm" >&2; return 2 ;;
    esac
    [[ -d $r/mnt/$arm ]] || { printf 'discovery data directory missing: %s\n' "$arm" >&2; return 3; }
    if [[ $arm != local ]]; then
      mountpoint -q "$r/mnt/$arm" || { printf 'discovery arm not mounted: %s\n' "$arm" >&2; return 3; }
    fi
    for rep in $(seq 1 "$reps"); do
      for source in "read-b-r${rep}.bin" "mmap-r${rep}.bin"; do
        [[ $(stat -c %s "$r/mnt/$arm/sources/$source") -eq 2147483648 ]] || { printf 'invalid source: %s/%s\n' "$arm" "$source" >&2; return 4; }
      done
    done
  done
  printf 'discovery_reps=%s\ndiscovery_runtime_seconds=%s\nappend_bytes=%s\nappend_iterations=%s\n' \
    "$reps" "$runtime_s" "$append_bytes" "$append_iterations" > "$runtime/discovery-config.txt"
  printf 'arms=' >> "$runtime/discovery-config.txt"
  printf '%s ' "${arms[@]}" >> "$runtime/discovery-config.txt"
  printf '\n' >> "$runtime/discovery-config.txt"
  cp "${BASH_SOURCE[0]}" "$runtime/discovery-workloads.sh"
  sha256sum "$micro" "${BASH_SOURCE[0]}" > "$runtime/discovery-input-hashes.txt"

  local successes=0 failures=0 skipped=0
  local -A disabled=()
  record_skip() {
    local arm=$1 workload=$2 rep=$3
    skipped=$((skipped + 1))
    printf '{"arm":"%s","workload":"%s","rep":%s,"status":"skipped","reason":"capability_probe_failed"}\n' \
      "$arm" "$workload" "$rep" >> "$r/receipts/discovery-skips.jsonl"
  }
  run_checked_fio() {
    local arm=$1 workload=$2 rep=$3
    if run_fio "$arm" "$workload" "$rep" "$r/mnt/$arm" "${@:4}"; then
      successes=$((successes + 1)); return 0
    fi
    failures=$((failures + 1)); return 1
  }
  run_micro() {
    local arm=$1 workload=$2 rep=$3 operation=$4 path=$5 count=$6
    local output="$r/receipts/micro/${workload}-${arm}-r${rep}.out"
    local temporary="${output}.tmp"
    local log="$r/logs/micro/${workload}-${arm}-r${rep}.err"
    local start end start_ns end_ns rc=0
    start_ns=$(date +%s%N); start=$(date +%s)
    printf 'START arm=%s workload=%s rep=%s operation=%s\n' "$arm" "$workload" "$rep" "$operation"
    printf '%q ' "$micro" "$operation" "$path" "$append_bytes" "$count" > "$runtime/${workload}-${arm}-r${rep}.argv"
    printf '\n' >> "$runtime/${workload}-${arm}-r${rep}.argv"
    rm -f -- "$temporary"
    timeout -k 5 120 "$micro" "$operation" "$path" "$append_bytes" "$count" > "$temporary" 2> "$log" || rc=$?
    end_ns=$(date +%s%N); end=$(date +%s)
    if ((rc == 0)) && ! grep -q '^RESULT mode=' "$temporary"; then rc=65; fi
    if ((rc == 0)); then
      mv -- "$temporary" "$output"
      log_trial "$arm" "$workload" "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns"
      successes=$((successes + 1))
    else
      [[ ! -s $temporary ]] || mv -- "$temporary" "${output}.failed"
      printf '{"arm":"%s","workload":"%s","rep":%s,"operation":"%s","error":%s,"start_epoch_ns":%s,"end_epoch_ns":%s}\n' \
        "$arm" "$workload" "$rep" "$operation" "$rc" "$start_ns" "$end_ns" >> "$r/receipts/discovery-failures.jsonl"
      failures=$((failures + 1))
      printf 'FAILED arm=%s workload=%s rep=%s rc=%s\n' "$arm" "$workload" "$rep" "$rc" >&2
    fi
    return "$rc"
  }
  # Capability failures are recorded and never disappear from the requested
  # matrix. A root-cause claim is deliberately deferred to log attribution.
  for arm in "${arms[@]}"; do
    if ! run_fio "$arm" capability-mmap-read 0 "$r/mnt/$arm" \
        --filename="$r/mnt/$arm/sources/read-a.bin" --rw=read --readonly \
        --bs=4k --size=64k --number_ios=16 --ioengine=mmap --direct=0 --invalidate=0; then
      failures=$((failures + 1)); disabled["$arm,mmap-read"]=1
    else
      successes=$((successes + 1))
    fi
    if ! run_micro "$arm" capability-append-reopen 0 append-reopen \
        "$r/mnt/$arm/work/append-capability.bin" 1; then
      disabled["$arm,append"]=1; disabled["$arm,append-reopen"]=1
    fi
    if ! run_micro "$arm" capability-sync-write 0 sync-write \
        "$r/mnt/$arm/work/sync-capability.bin" 1; then
      disabled["$arm,sync-write"]=1
    fi
  done

  local rep seed
  for ((rep = 1; rep <= reps; rep++)); do
    if ((rep % 2)); then order=("${arms[@]}"); else
      order=()
      for ((i = ${#arms[@]} - 1; i >= 0; i--)); do order+=("${arms[i]}"); done
    fi
    seed=$((73000 + rep))
    for arm in "${order[@]}"; do
      root="$r/mnt/$arm"
      # Prewarm a distinct source, then time a repeated read of that same source
      # with client invalidation disabled. This is intentionally not a cold read.
      run_checked_fio "$arm" warm-reread-prewarm "$rep" \
        --filename="$root/sources/read-b-r${rep}.bin" --rw=read --readonly \
        --bs=1m --size=2g --ioengine=sync --direct=0 --invalidate=0 || :
      run_checked_fio "$arm" warm-reread "$rep" \
        --filename="$root/sources/read-b-r${rep}.bin" --rw=read --readonly \
        --bs=1m --size=2g --ioengine=sync --direct=0 --invalidate=0 \
        --time_based --runtime="$runtime_s" || :
      run_checked_fio "$arm" randwrite-4k-qd1 "$rep" \
        --directory="$root/work" --filename="$root/work/randwrite-qd1-${arm}-r${rep}.bin" \
        --rw=randwrite --bs=4k --size=1g --number_ios=10000 \
        --ioengine=sync --direct=1 --iodepth=1 --randseed="$seed" \
        --randrepeat=1 --norandommap=1 --end_fsync=0 || :
      run_checked_fio "$arm" randwrite-4k-qd32 "$rep" \
        --directory="$root/work" --filename="$root/work/randwrite-qd32-${arm}-r${rep}.bin" \
        --rw=randwrite --bs=4k --size=1g --ioengine="external:$r/toolroot/usr/lib64/fio/fio-libaio.so" \
        --direct=1 --iodepth=32 --randseed="$seed" --randrepeat=0 \
        --norandommap=1 --time_based --runtime="$runtime_s" || :
      if [[ -n ${disabled["$arm,mmap-read"]:-} ]]; then
        record_skip "$arm" mmap-read "$rep"
      else
        run_checked_fio "$arm" mmap-read "$rep" \
          --filename="$root/sources/mmap-r${rep}.bin" --rw=read --readonly \
          --bs=1m --size=1g --ioengine=mmap --direct=0 --invalidate=0 \
          --time_based --runtime="$runtime_s" || :
      fi
      for operation in append append-reopen sync-write; do
        if [[ -n ${disabled["$arm,${operation}"]:-} ]]; then
          record_skip "$arm" "$operation" "$rep"; continue
        fi
        run_micro "$arm" "$operation" "$rep" "$operation" \
          "$root/work/${operation}-${arm}-r${rep}.bin" "$append_iterations" || :
      done
    done
  done
  if ((failures == 0)); then status=all_commands_succeeded; else status=contains_failures; fi
  printf '{"schema":1,"status":"%s","requested_reps":%s,"completed_trials":%s,"failed_trials":%s,"skipped_trials":%s}\n' \
    "$status" "$reps" "$successes" "$failures" "$skipped" > "$r/receipts/discovery-summary.json"
  printf 'DISCOVERY_RESULT completed=%s failed=%s skipped=%s\n' "$successes" "$failures" "$skipped"
  return 0
}
