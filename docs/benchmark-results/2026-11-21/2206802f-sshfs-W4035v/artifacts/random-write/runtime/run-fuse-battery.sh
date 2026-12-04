#!/usr/bin/env bash
set -euo pipefail

# Runs on iml310 after all other network benchmark jobs have completed.
r=${VB_SESSION_ROOT:?set VB_SESSION_ROOT}
fio="$r/toolroot/usr/bin/fio"
mkdir -p "$r/receipts/fio" "$r/receipts/metadata" "$r/logs/fio" "$r/mnt/"{vb,vb-uncached,ssh373,ssh377,ssh377x4,ssh377-uncached,local}/{work,sources}
qd32_engine=$("$fio" --enghelp | awk '$1 ~ /^pos.*aio$/ {print $1; exit}')
[[ -n $qd32_engine ]] || { echo 'no supported POSIX AIO engine is available' >&2; exit 1; }
printf 'qd32_engine=%s\n' "$qd32_engine" > "$r/receipts/qd32-engine.txt"

# Populate sources from the server before invoking this script. Check sizes here
# so a silently missing source cannot produce a misleading short test. Each
# buffered-read repetition has a distinct file to keep the client cache cold.
# Only the selective function-loading mode omits these read-only sources.
# Ordinary full-battery invocations retain their original source assertions.
if [[ ${VBAURFS_FUNCTIONS_ONLY:-0} != 1 ]]; then
  sources=(read-a.bin)
  for rep in 1 2 3 4 5; do
    sources+=("read-b-r${rep}.bin")
  done
  for root in "$r/mnt/"{vb,vb-uncached,ssh373,ssh377,ssh377x4,ssh377-uncached,local}; do
    for source in "${sources[@]}"; do
      actual=$(stat -c %s "$root/sources/$source")
      [[ $actual -eq 2147483648 ]] || { echo "bad $root/sources/$source size: $actual" >&2; exit 1; }
    done
  done
fi

log_trial() {
  local arm=$1 workload=$2 rep=$3 output=$4 start=$5 end=$6 start_ns=$7 end_ns=$8
  printf '{"arm":"%s","workload":"%s","rep":%s,"output":"%s","start_epoch":%s,"end_epoch":%s,"start_epoch_ns":%s,"end_epoch_ns":%s,"loadavg":"%s"}\n' \
    "$arm" "$workload" "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns" "$(cut -d' ' -f1-3 /proc/loadavg)" >> "$r/receipts/trial-order.jsonl"
}

run_fio() {
  local arm=$1 workload=$2 rep=$3 root=$4
  shift 4
  local output="$r/receipts/fio/${workload}-${arm}-r${rep}.json"
  local temporary="${output}.tmp"
  local start end start_ns end_ns rc=0
  start_ns=$(date +%s%N)
  start=$(date +%s)
  echo "START arm=$arm workload=$workload rep=$rep time=$start"
  rm -f -- "$temporary"
  timeout -k 5 "${VBAURFS_FIO_TIMEOUT:-180}" "$fio" --name="$workload" --output-format=json --output="$temporary" "$@" \
    >> "$r/logs/fio/${arm}.log" 2>&1 || rc=$?
  end_ns=$(date +%s%N)
  end=$(date +%s)
  if ((rc == 0)); then
    mv -- "$temporary" "$output" || rc=$?
  fi
  if ((rc != 0)); then
    if [[ -s $temporary ]]; then mv -- "$temporary" "${output}.failed.json"; fi
    printf '{"arm":"%s","workload":"%s","rep":%s,"error":%s,"start_epoch_ns":%s,"end_epoch_ns":%s}\n' \
      "$arm" "$workload" "$rep" "$rc" "$start_ns" "$end_ns" >> "$r/receipts/failures.jsonl"
    echo "FAILED arm=$arm workload=$workload rep=$rep rc=$rc" >&2
    return "$rc"
  fi
  log_trial "$arm" "$workload" "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns"
  echo "DONE arm=$arm workload=$workload rep=$rep elapsed=$(((end_ns-start_ns)/1000000000))s"
}

run_metadata() {
  local arm=$1 rep=$2 root=$3
  local output="$r/receipts/metadata/${arm}-r${rep}.json"
  local temporary="${output}.tmp"
  local start end start_ns end_ns
  start_ns=$(date +%s%N)
  start=$(date +%s)
  echo "START arm=$arm workload=metadata rep=$rep time=$start"
  rm -f -- "$temporary"
  python3 "$r/toolroot/vbaurfs-metadata-timed.py" --root "$root/work" --label "$arm" \
    --files "${VBAURFS_META_FILES:-2000}" --directories "${VBAURFS_META_DIRS:-40}" > "$temporary"
  mv -- "$temporary" "$output"
  end_ns=$(date +%s%N)
  end=$(date +%s)
  log_trial "$arm" metadata "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns"
  echo "DONE arm=$arm workload=metadata rep=$rep elapsed=$(((end_ns-start_ns)/1000000000))s"
}

run_arm() {
  local arm=$1 rep=$2 root=$3

  run_fio "$arm" write-buffered-1m "$rep" "$root" \
    --directory="$root/work" \
    --filename_format="${arm}-write-buffered-r${rep}.\$jobnum.bin" \
    --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 --end_fsync=0 --unlink=1

  run_fio "$arm" read-buffered-1m "$rep" "$root" \
    --filename="$root/sources/read-b-r${rep}.bin" \
    --rw=read --readonly --bs=1m --size=2g --ioengine=sync --direct=0 --invalidate=1

  run_fio "$arm" read-direct-1m "$rep" "$root" \
    --filename="$root/sources/read-a.bin" \
    --rw=read --readonly --bs=1m --size=2g --ioengine=sync --direct=1 --invalidate=1

  run_fio "$arm" write-fsync-1m "$rep" "$root" \
    --directory="$root/work" \
    --filename_format="${arm}-write-fsync-r${rep}.\$jobnum.bin" \
    --rw=write --bs=1m --size=1g --ioengine=sync --direct=0 --end_fsync=1 --unlink=1

  run_fio "$arm" randread-4k-qd1 "$rep" "$root" \
    --filename="$root/sources/read-a.bin" \
    --rw=randread --readonly --bs=4k --size=2g --ioengine=sync --direct=1 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1

  run_fio "$arm" randread-4k-qd32 "$rep" "$root" \
    --filename="$root/sources/read-a.bin" \
    --rw=randread --readonly --bs=4k --size=2g --ioengine="$qd32_engine" --direct=1 --iodepth=32 \
    --number_ios=10000 --randseed=12345 --randrepeat=1 --norandommap=1

  run_fio "$arm" multi-read-1m-x4 "$rep" "$root" \
    --filename="$root/sources/read-a.bin" \
    --rw=read --readonly --bs=1m --size=512m --offset_increment=512m \
    --numjobs=4 --ioengine=sync --direct=1 --invalidate=1

  run_fio "$arm" multi-write-1m-x4 "$rep" "$root" \
    --directory="$root/work" \
    --filename_format="${arm}-multi-write-r${rep}.\$jobnum.bin" \
    --rw=write --bs=1m --size=512m --numjobs=4 --ioengine=sync --direct=0 --end_fsync=0 --unlink=1

  run_metadata "$arm" "$rep" "$root"
}

# Load helpers without starting a full driver when doing an orchestration smoke.
if [[ ${VBAURFS_FUNCTIONS_ONLY:-0} == 1 ]]; then
  return 0 2>/dev/null || exit 0
fi

# One unmeasured mechanism warm-up per arm, including parallel I/O for max_conns.
for arm in vb ssh373 ssh377 ssh377x4 local; do
  root="$r/mnt/$arm"
  run_fio "$arm" warmup 0 "$root" \
    --directory="$root/work" --filename_format="warmup-${arm}.\$jobnum.bin" \
    --rw=write --bs=1m --size=32m --numjobs=4 --ioengine=sync --direct=0 --unlink=1 \
    > "$r/logs/warmup-${arm}.out" 2>&1
  python3 "$r/toolroot/vbaurfs-metadata-timed.py" --root "$root/work" --label "${arm}-warmup" \
    --files 100 --directories 4 > "$r/receipts/metadata/${arm}-warmup.json"
done

arms=(vb ssh373 ssh377 ssh377x4 local)
for rep in 1 2 3 4 5; do
  if ((rep % 2)); then
    order=("${arms[@]}")
  else
    order=(local ssh377x4 ssh377 ssh373 vb)
  fi
  for arm in "${order[@]}"; do
    run_arm "$arm" "$rep" "$r/mnt/$arm"
  done
  if ((rep % 2)); then
    metadata_uncached=(vb-uncached ssh377-uncached)
  else
    metadata_uncached=(ssh377-uncached vb-uncached)
  fi
  for arm in "${metadata_uncached[@]}"; do
    run_metadata "$arm" "$rep" "$r/mnt/$arm"
  done
done

echo "FUSE battery complete"
