#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: tools/benchmark.sh --mount PATH [options]

Runs a repeatable filesystem workload suite against an already mounted vbaurfs
mountpoint. Optionally pass --local PATH to run the same suite against a local
directory for host/filesystem comparison.

Options:
  --mount PATH          Mounted vbaurfs path to benchmark.
  --local PATH          Optional local baseline directory.
  --output PATH         Output directory. Defaults to build/benchmarks/<timestamp>.
  --size-mb N           Sequential test file size in MiB. Defaults to 256.
  --small-files N       Number of small files for metadata tests. Defaults to 1000.
  --random-reads N      Number of 4 KiB random reads. Defaults to 1024.
  --concurrency N       Concurrent readers for the parallel read test. Defaults to 4.
  --seed N              Seed for random-read offsets. Defaults to a time-based seed.
  -h, --help            Show this help.

The script writes results.csv plus run-context.txt in the output directory.
Metadata-only workloads record bytes=0 and should be compared with items_per_second.
Failed/skipped rows set throughput fields to -1 and include a reason.
USAGE
}

mount_path=
local_path=
output_dir=
size_mb=256
small_files=1000
random_reads=1024
concurrency=4
random_seed=
stat_cmd=stat

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mount)
      mount_path=${2:-}
      shift 2
      ;;
    --local)
      local_path=${2:-}
      shift 2
      ;;
    --output)
      output_dir=${2:-}
      shift 2
      ;;
    --size-mb)
      size_mb=${2:?'--size-mb requires a value'}
      shift 2
      ;;
    --small-files)
      small_files=${2:?'--small-files requires a value'}
      shift 2
      ;;
    --random-reads)
      random_reads=${2:?'--random-reads requires a value'}
      shift 2
      ;;
    --concurrency)
      concurrency=${2:?'--concurrency requires a value'}
      shift 2
      ;;
    --seed)
      random_seed=${2:?'--seed requires a value'}
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

require_positive_int() {
  local name=$1
  local value=$2
  if [[ ! $value =~ ^[1-9][0-9]*$ ]]; then
    echo "$name must be a positive integer, got: $value" >&2
    exit 2
  fi
}

if [[ -z $mount_path ]]; then
  echo "--mount is required" >&2
  usage >&2
  exit 2
fi

if [[ ! -d $mount_path ]]; then
  echo "mount path does not exist or is not a directory: $mount_path" >&2
  exit 2
fi

if [[ -n $local_path && ! -d $local_path ]]; then
  echo "local path does not exist or is not a directory: $local_path" >&2
  exit 2
fi

require_positive_int "--size-mb" "$size_mb"
require_positive_int "--small-files" "$small_files"
require_positive_int "--random-reads" "$random_reads"
require_positive_int "--concurrency" "$concurrency"
if [[ -n $random_seed && ! $random_seed =~ ^[0-9]+$ ]]; then
  echo "--seed must be a non-negative integer, got: $random_seed" >&2
  exit 2
fi

if [[ -z $random_seed ]]; then
  random_seed=$(( ( $(date +%s%N) ^ $$ ) & 0x7fffffff ))
fi

if ! "$stat_cmd" --printf='' / >/dev/null 2>&1; then
  if /usr/bin/stat --printf='' / >/dev/null 2>&1; then
    stat_cmd=/usr/bin/stat
  else
    echo "benchmark requires GNU stat with --printf support" >&2
    exit 2
  fi
fi

if [[ -z $output_dir ]]; then
  output_dir="build/benchmarks/$(date -u +%Y%m%dT%H%M%SZ)"
fi

mkdir -p "$output_dir"
results_csv="$output_dir/results.csv"
context_txt="$output_dir/run-context.txt"
printf 'suite,workload,bytes,items,seconds,mib_per_second,items_per_second,status,reason\n' > "$results_csv"
benchmark_failures=0
benchmark_file_bytes=$((size_mb * 1024 * 1024))
random_offsets=()

cleanup_paths=()
cleanup() {
  for path in "${cleanup_paths[@]}"; do
    rm -rf -- "$path"
  done
}
trap cleanup EXIT

now_ns() {
  date +%s%N
}

record_result() {
  local suite=$1
  local workload=$2
  local bytes=$3
  local items=$4
  local start_ns=$5
  local end_ns=$6
  local status=$7
  local reason=${8:-}
  reason=${reason//$'\n'/ }
  reason=${reason//,/;}
  awk -v suite="$suite" \
      -v workload="$workload" \
      -v bytes="$bytes" \
      -v items="$items" \
      -v start_ns="$start_ns" \
      -v end_ns="$end_ns" \
      -v status="$status" \
      -v reason="$reason" \
      'BEGIN {
        seconds = (end_ns - start_ns) / 1000000000.0;
        if (status != "ok") {
          mibps = -1;
        } else if (bytes == 0) {
          mibps = 0;
        } else if (seconds > 0) {
          mibps = (bytes / 1048576.0) / seconds;
        } else {
          mibps = -1;
        }
        itemsps = (status == "ok" && seconds > 0 && items > 0) ? items / seconds : -1;
        printf "%s,%s,%d,%d,%.6f,%.3f,%.3f,%s,%s\n", suite, workload, bytes, items, seconds, mibps, itemsps, status, reason;
      }' >> "$results_csv"
}

record_skipped() {
  local suite=$1
  local workload=$2
  local bytes=$3
  local items=$4
  local reason=$5
  local now
  now=$(now_ns)
  echo "WARN: $suite/$workload skipped: $reason" >&2
  record_result "$suite" "$workload" "$bytes" "$items" "$now" "$now" "skipped" "$reason"
}

generate_random_offsets() {
  local file_bytes=$1
  local blocks=$((file_bytes / 4096))
  local i
  local block
  if ((blocks < 1)); then
    blocks=1
  fi
  RANDOM=$random_seed
  random_offsets=()
  for ((i = 0; i < random_reads; ++i)); do
    block=$(( ((RANDOM << 16) ^ RANDOM) % blocks ))
    random_offsets+=("$block")
  done
}

run_timed() {
  local suite=$1
  local workload=$2
  local bytes=$3
  local items=$4
  shift 4

  local start_ns
  local end_ns
  local status=ok
  local reason=
  local rc=0
  start_ns=$(now_ns)
  "$@" || {
    rc=$?
    status=failed
    reason="command_failed_rc_$rc"
    benchmark_failures=$((benchmark_failures + 1))
    echo "WARN: $suite/$workload failed; recording status=failed" >&2
  }
  end_ns=$(now_ns)
  record_result "$suite" "$workload" "$bytes" "$items" "$start_ns" "$end_ns" "$status" "$reason"
  return "$rc"
}

verify_file_size() {
  local path=$1
  local expected_bytes=$2
  local actual_bytes
  [[ -f $path ]] || return 1
  actual_bytes=$("$stat_cmd" --printf='%s' "$path") || return 1
  [[ $actual_bytes -eq $expected_bytes ]]
}

write_seq_file() {
  local path=$1
  local expected_bytes=$2
  dd if=/dev/zero of="$path" bs=1M count="$size_mb" conv=fsync status=none &&
    verify_file_size "$path" "$expected_bytes"
}

create_small_files() {
  local dir=$1
  mkdir -p "$dir" || return 1
  local i
  local rc=0
  for ((i = 0; i < small_files; ++i)); do
    if ! printf 'vbaurfs benchmark file %08d\n' "$i" > "$dir/file-$i.txt"; then
      rc=1
    fi
  done
  return "$rc"
}

verify_small_file_count() {
  local dir=$1
  local expected_count=$2
  local actual_count
  [[ -d $dir ]] || return 1
  actual_count=$(find "$dir" -maxdepth 1 -type f -name '*.txt' | wc -l)
  [[ $actual_count -eq $expected_count ]]
}

create_and_verify_small_files() {
  local dir=$1
  create_small_files "$dir" &&
    verify_small_file_count "$dir" "$small_files"
}

stat_small_files() {
  local dir=$1
  local path
  local rc=0
  for path in "$dir"/*.txt; do
    if [[ ! -e $path ]]; then
      # Unexpanded glob (no .txt matches): the workload would silently
      # shrink to one literal-path stat - fail loudly instead.
      echo "stat_small_files: no .txt files under $dir (unexpanded glob)" >&2
      return 1
    fi
    if ! "$stat_cmd" --printf='' "$path"; then
      rc=1
    fi
  done
  return "$rc"
}

scan_small_files() {
  local dir=$1
  find "$dir" -maxdepth 1 -type f -print > /dev/null
}

random_read_file() {
  local file=$1
  local block
  local rc=0
  for block in "${random_offsets[@]}"; do
    if ! dd if="$file" of=/dev/null bs=4096 count=1 skip="$block" status=none; then
      rc=1
    fi
  done
  return "$rc"
}

concurrent_read_file() {
  local file=$1
  local pids=()
  local i
  local pid
  local rc=0
  for ((i = 0; i < concurrency; ++i)); do
    dd if="$file" of=/dev/null bs=1M status=none &
    pids+=("$!")
  done
  for pid in "${pids[@]}"; do
    if ! wait "$pid"; then
      rc=1
    fi
  done
  return "$rc"
}

run_suite() {
  local suite=$1
  local root=$2
  local bench_dir="$root/.vbaurfs-bench-$$-$suite"
  local seq_file="$bench_dir/seq.bin"
  local small_dir="$bench_dir/small"
  local file_bytes=$benchmark_file_bytes
  local rand_bytes=$((random_reads * 4096))
  local conc_bytes=$((file_bytes * concurrency))

  cleanup_paths+=("$bench_dir")
  mkdir -p "$bench_dir"

  if run_timed "$suite" "sequential-write" "$file_bytes" 1 \
       write_seq_file "$seq_file" "$file_bytes"; then
    run_timed "$suite" "sequential-read" "$file_bytes" 1 \
      dd if="$seq_file" of=/dev/null bs=1M status=none || true

    run_timed "$suite" "random-read-4k" "$rand_bytes" "$random_reads" \
      random_read_file "$seq_file" || true

    run_timed "$suite" "concurrent-read" "$conc_bytes" "$concurrency" \
      concurrent_read_file "$seq_file" || true
  else
    record_skipped "$suite" "sequential-read" "$file_bytes" 1 "sequential-write failed"
    record_skipped "$suite" "random-read-4k" "$rand_bytes" "$random_reads" "sequential-write failed"
    record_skipped "$suite" "concurrent-read" "$conc_bytes" "$concurrency" "sequential-write failed"
  fi

  if run_timed "$suite" "small-file-create" 0 "$small_files" \
       create_and_verify_small_files "$small_dir"; then
    if ! run_timed "$suite" "small-file-stat" 0 "$small_files" \
      stat_small_files "$small_dir"; then
      record_skipped "$suite" "directory-scan" 0 "$small_files" "small-file-stat failed"
    else
      run_timed "$suite" "directory-scan" 0 "$small_files" \
        scan_small_files "$small_dir" || true
    fi
  else
    record_skipped "$suite" "small-file-stat" 0 "$small_files" "small-file-create failed"
    record_skipped "$suite" "directory-scan" 0 "$small_files" "small-file-create failed"
  fi
}

{
  echo "timestamp_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "uname=$(uname -a)"
  echo "mount_path=$mount_path"
  echo "local_path=${local_path:-}"
  echo "size_mb=$size_mb"
  echo "small_files=$small_files"
  echo "random_reads=$random_reads"
  echo "random_seed=$random_seed"
  echo "concurrency=$concurrency"
  echo "results_csv_columns=suite,workload,bytes,items,seconds,mib_per_second,items_per_second,status,reason"
  echo "results_csv_semantics=bytes=0 marks metadata/count workloads; failed/skipped rows use -1 rates and a reason"
  if git rev-parse --show-toplevel >/dev/null 2>&1; then
    echo "git_commit=$(git rev-parse HEAD)"
    echo "git_status=$(git status --short | wc -l) changed paths"
  fi
} > "$context_txt"

generate_random_offsets "$benchmark_file_bytes"

run_suite "vbaurfs" "$mount_path"
if [[ -n $local_path ]]; then
  run_suite "local" "$local_path"
fi

echo "Wrote $results_csv"
echo "Wrote $context_txt"
if ((benchmark_failures > 0)); then
  echo "WARN: $benchmark_failures benchmark workload(s) failed; see status column in $results_csv" >&2
  exit 1
fi
