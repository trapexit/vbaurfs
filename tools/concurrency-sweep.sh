#!/usr/bin/env bash
set -euo pipefail

# Concurrency scale sweep for vbaurfs protocol benchmark.
#
# Launches N parallel `vbaurfs-client --benchmark` processes against a running
# server, each transferring --per-client-mib MiB, and reports BOTH the
# per-client throughput and the aggregate throughput computed from the
# wall-clock span (first launch -> last finish). Sweeps the concurrency list
# for upload and download.
#
# Usage: tools/concurrency-sweep.sh --server HOST:PORT [options]
#   --server HOST:PORT     Running vbaurfs server endpoint (required).
#   --output DIR           Output directory (default build/benchmarks/sweep-<ts>).
#   --per-client-mib N     MiB transferred by each client (default 128).
#   --chunk BYTES          Bytes per benchmark RPC (default 4194304).
#   --levels "1 2 4 8 16"  Concurrency levels to sweep (default "1 2 4 8 16").
#   --modes "upload download"  Directions to test (default both).
#   --client PATH          Client binary. Defaults to $VBAURFS_CLIENT or the
#                          selected build directory's vbaurfs-client.
#   --auth-token TOKEN     Shared secret for the running server (or VBAURFS_TOKEN).
#
# Binary defaults mirror Makefile's layout: BUILD=release uses ./build, while
# BUILD=native-release uses ./build/native-release. Override with
# VBAURFS_BUILD_DIR, VBAURFS_BUILD, BUILD, VBAURFS_CLIENT, or --client.

default_build_dir() {
  if [[ -n ${VBAURFS_BUILD_DIR:-} ]]; then
    printf '%s\n' "$VBAURFS_BUILD_DIR"
    return
  fi

  local selected_build=${VBAURFS_BUILD:-${BUILD:-release}}
  if [[ $selected_build == release ]]; then
    printf '%s\n' ./build
  else
    printf '%s\n' "./build/$selected_build"
  fi
}

binary_available() {
  local binary=$1
  if [[ $binary == */* ]]; then
    [[ -x $binary ]]
  else
    command -v "$binary" >/dev/null 2>&1
  fi
}

require_positive_int() {
  local name=$1
  local value=$2
  if [[ ! $value =~ ^[1-9][0-9]*$ ]]; then
    echo "$name must be a positive integer, got: $value" >&2
    exit 2
  fi
}

require_positive_int_list() {
  local name=$1
  local values=$2
  local value
  local count=0
  for value in $values; do
    require_positive_int "$name" "$value"
    count=$((count + 1))
  done
  if ((count == 0)); then
    echo "$name must include at least one positive integer" >&2
    exit 2
  fi
}

validate_modes() {
  local values=$1
  local mode
  local count=0
  for mode in $values; do
    case "$mode" in
      upload|download) ;;
      *) echo "--modes contains unsupported mode '$mode' (expected upload and/or download)" >&2; exit 2 ;;
    esac
    count=$((count + 1))
  done
  if ((count == 0)); then
    echo "--modes must include upload and/or download" >&2
    exit 2
  fi
}

server=
output_dir=
per_client_mib=128
chunk=4194304
levels="1 2 4 8 16"
modes="upload download"
build_dir=$(default_build_dir)
client=${VBAURFS_CLIENT:-"$build_dir/vbaurfs-client"}
auth_token=${VBAURFS_TOKEN:-}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) server=${2:-}; shift 2 ;;
    --output) output_dir=${2:-}; shift 2 ;;
    --per-client-mib) per_client_mib=${2:-}; shift 2 ;;
    --chunk) chunk=${2:-}; shift 2 ;;
    --levels) levels=${2:-}; shift 2 ;;
    --modes) modes=${2:-}; shift 2 ;;
    --client) client=${2:-}; shift 2 ;;
    --auth-token) auth_token=${2:-}; shift 2 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z $server ]]; then
  echo "--server HOST:PORT is required" >&2
  exit 2
fi

require_positive_int "--per-client-mib" "$per_client_mib"
require_positive_int "--chunk" "$chunk"
require_positive_int_list "--levels" "$levels"
validate_modes "$modes"

if ! binary_available "$client"; then
  echo "client binary not found/executable: $client" >&2
  echo "set --client, VBAURFS_CLIENT, VBAURFS_BUILD_DIR, or BUILD=native-release" >&2
  exit 2
fi

if [[ -z $output_dir ]]; then
  output_dir="build/benchmarks/sweep-$(date -u +%Y%m%dT%H%M%SZ)"
fi
mkdir -p "$output_dir"
agg_csv="$output_dir/aggregate.csv"
per_csv="$output_dir/per-client.csv"
printf 'mode,concurrency,per_client_mib,chunk_bytes,total_mib,wall_seconds,aggregate_mib_per_second,status,completed_clients,completed_mib\n' > "$agg_csv"
printf 'mode,concurrency,client_index,mib,chunk_bytes,seconds,mib_per_second,status\n' > "$per_csv"

run_level() {
  local mode=$1
  local conc=$2
  local tmpdir
  tmpdir="$output_dir/.concurrency-${mode}-${conc}-$$"
  rm -rf "$tmpdir"
  mkdir -p "$tmpdir"
  local pids=()
  local statuses=()
  local i

  local start_ns end_ns
  start_ns=$(date +%s%N)
  local auth_args=()
  if [[ -n $auth_token ]]; then
    auth_args=(--auth-token "$auth_token")
  fi
  for ((i = 0; i < conc; ++i)); do
    "$client" --server "$server" "${auth_args[@]}" --benchmark "$mode" \
      --benchmark-mib "$per_client_mib" --benchmark-chunk "$chunk" \
      > "$tmpdir/client-$i.out" 2>"$tmpdir/client-$i.err" &
    pids+=("$!")
  done
  local rc=0
  local pid
  for i in "${!pids[@]}"; do
    pid=${pids[$i]}
    if wait "$pid"; then
      statuses[$i]=ok
    else
      statuses[$i]=failed
      rc=1
    fi
  done
  end_ns=$(date +%s%N)

  if (( rc != 0 )); then
    echo "  WARN: a client at concurrency=$conc mode=$mode exited non-zero" >&2
    for ((i = 0; i < conc; ++i)); do
      [[ -s "$tmpdir/client-$i.err" ]] && sed 's/^/    ERR /' "$tmpdir/client-$i.err" >&2
    done
  fi

  # Per-client rows: each .out has header + one data row.
  local completed_clients=0
  for ((i = 0; i < conc; ++i)); do
    local row
    local client_status=${statuses[$i]:-failed}
    row=$(tail -n 1 "$tmpdir/client-$i.out" 2>/dev/null || true)
    # row = mode,bytes,chunk_bytes,seconds,mib_per_second
    if [[ $row == "$mode",* && $client_status == ok ]]; then
      awk -F, -v mode="$mode" -v conc="$conc" -v idx="$i" \
        '{ printf "%s,%d,%d,%.3f,%d,%s,%s,ok\n", mode, conc, idx, ($2/1048576.0), $3, $4, $5; }' \
        <<<"$row" >> "$per_csv"
      completed_clients=$((completed_clients + 1))
    else
      rc=1
      printf '%s,%d,%d,%d,%d,%d,%d,%s\n' "$mode" "$conc" "$i" -1 "$chunk" -1 -1 "$client_status" >> "$per_csv"
    fi
  done

  local total_mib
  total_mib=$(( conc * per_client_mib ))
  local completed_mib
  completed_mib=$(( completed_clients * per_client_mib ))
  local status=ok
  if ((completed_clients != conc)); then
    status=failed
  fi
  awk -v mode="$mode" -v conc="$conc" -v pcm="$per_client_mib" -v chunk="$chunk" \
      -v total="$total_mib" -v completed="$completed_mib" -v completed_clients="$completed_clients" \
      -v s="$start_ns" -v e="$end_ns" -v status="$status" \
      'BEGIN{ secs=(e-s)/1e9; mibps = secs>0 ? completed/secs : 0;
              printf "%s,%d,%d,%d,%d,%.6f,%.3f,%s,%d,%d\n", mode, conc, pcm, chunk, total, secs, mibps, status, completed_clients, completed; }' \
      >> "$agg_csv"

  local printed
  printed=$(tail -n 1 "$agg_csv")
  echo "  $printed"
  rm -rf "$tmpdir"
  return "$rc"
}

echo "vbaurfs concurrency sweep -> $output_dir"
{
  echo "timestamp_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "uname=$(uname -a)"
  echo "server=$server"
  echo "client=$client"
  echo "build_dir=$build_dir"
  echo "per_client_mib=$per_client_mib"
  echo "chunk=$chunk"
  echo "levels=$levels"
  echo "modes=$modes"
  echo "defaults=per_client_mib=128 chunk=4194304 levels='1 2 4 8 16' modes='upload download'"
  if git rev-parse --show-toplevel >/dev/null 2>&1; then
    echo "git_commit=$(git rev-parse HEAD)"
  fi
} > "$output_dir/run-context.txt"

overall_rc=0
for mode in $modes; do
  echo "mode=$mode"
  for conc in $levels; do
    if ! run_level "$mode" "$conc"; then
      overall_rc=1
    fi
  done
done

echo "Wrote $agg_csv"
echo "Wrote $per_csv"
exit "$overall_rc"
