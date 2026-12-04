#!/usr/bin/env bash
set -uo pipefail
# NOTE: deliberately NOT using `set -e` for the whole script — a single config
# that fails to mount (e.g. an unsupported fuse-max-pages value) must be
# recorded and skipped, not abort the whole sweep.

# Parameter sweep for vbaurfs FUSE client tunables.
#
# Design:
#   * ONE persistent server (started here), exporting a per-run work dir.
#   * A read fixture of --size-mb is created server-side ONCE so every fresh
#     client mount reads it COLD (no client cache yet on a new mount).
#   * For each config and each rep: mount -> fsync'd seq write -> cold seq read
#     -> unmount. Remounting per rep guarantees the read is always cold.
#   * Two phases:
#       factorial : 2^4 over direct_read, direct_write, kernel_writeback_cache,
#                   keep_cache (all numeric knobs at default).
#       ofat      : one-factor-at-a-time over the 6 numeric knobs, from the
#                   all-default baseline.
#
# Emits results-raw.csv (one row per rep). Ranking is done by a separate
# analysis step over that file.
#
# Usage: tools/param-sweep.sh [options]
#   --client PATH        Client binary. Defaults to $VBAURFS_CLIENT or the
#                        selected build directory's vbaurfs-client.
#   --server-bin PATH    Server binary. Defaults to $VBAURFS_SERVER_BIN,
#                        $VBAURFS_SERVER, or the selected build directory's
#                        vbaurfs-server.
#   --listen HOST:PORT   Server listen address (default 127.0.0.1:19920).
#   --output DIR         Output directory (default build/benchmarks/paramsweep-<ts>).
#   --size-mb N          MiB for read/write fixtures (default 128).
#   --reps N             Repetitions per config (default 3).
#   --phase NAME         factorial, ofat, or both (default both).
#   --auth-token TOKEN   Shared secret (or VBAURFS_TOKEN).
#
# Binary defaults mirror Makefile's layout: BUILD=release uses ./build, while
# BUILD=native-release uses ./build/native-release. Override with
# VBAURFS_BUILD_DIR, VBAURFS_BUILD, BUILD, VBAURFS_CLIENT,
# VBAURFS_SERVER_BIN/VBAURFS_SERVER, or the explicit flags above.

generate_auth_token() {
  od -An -N16 -tx1 /dev/urandom | tr -d ' \n'
}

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

build_dir=$(default_build_dir)
client=${VBAURFS_CLIENT:-"$build_dir/vbaurfs-client"}
server_bin=${VBAURFS_SERVER_BIN:-${VBAURFS_SERVER:-"$build_dir/vbaurfs-server"}}
listen=127.0.0.1:19920
output_dir=
size_mb=128
reps=3
phase=both
auth_token=${VBAURFS_TOKEN:-}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client) client=${2:-}; shift 2 ;;
    --server-bin) server_bin=${2:-}; shift 2 ;;
    --listen) listen=${2:-}; shift 2 ;;
    --output) output_dir=${2:-}; shift 2 ;;
    --size-mb) size_mb=${2:-}; shift 2 ;;
    --reps) reps=${2:-}; shift 2 ;;
    --phase) phase=${2:-}; shift 2 ;;   # factorial | ofat | both
    --auth-token) auth_token=${2:-}; shift 2 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

case "$phase" in
  factorial|ofat|both) ;;
  *)
    echo "invalid --phase '$phase' (expected factorial, ofat, or both)" >&2
    exit 2
    ;;
esac

if [[ -z $listen ]]; then
  echo "--listen must not be empty" >&2
  exit 2
fi
require_positive_int "--size-mb" "$size_mb"
require_positive_int "--reps" "$reps"

if ! binary_available "$client"; then
  echo "client binary not found/executable: $client" >&2
  echo "set --client, VBAURFS_CLIENT, VBAURFS_BUILD_DIR, or BUILD=native-release" >&2
  exit 2
fi
if ! binary_available "$server_bin"; then
  echo "server binary not found/executable: $server_bin" >&2
  echo "set --server-bin, VBAURFS_SERVER_BIN/VBAURFS_SERVER, VBAURFS_BUILD_DIR, or BUILD=native-release" >&2
  exit 2
fi

if [[ -z $auth_token ]]; then
  auth_token=$(generate_auth_token)
fi

[[ -z $output_dir ]] && output_dir="build/benchmarks/paramsweep-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$output_dir"
raw_csv="$output_dir/results-raw.csv"
log="$output_dir/sweep.log"

# Default values (must mirror src/client.cpp ClientConfig defaults).
D_RA=4194304      # read-ahead-size
D_PF=2            # read-prefetch-depth
D_WC=1048576      # write-coalesce-size
D_WMIF=16         # write-max-in-flight
D_MP=512          # fuse-max-pages
D_RT=8            # fuse-read-threads
# boolean defaults: direct_read=1 direct_write=1 kernel_writeback_cache=1 keep_cache=0
for default_name in D_RA D_PF D_WC D_WMIF D_MP D_RT; do
  require_positive_int "$default_name" "${!default_name}"
done

work_dir="$output_dir/work"
export_dir="$work_dir/export"
mnt_dir="$work_dir/mnt"
if ! rm -rf "$work_dir" || ! mkdir -p "$export_dir" "$mnt_dir"; then
  echo "failed to prepare work directories under $work_dir" >&2
  exit 1
fi
fixture_name=seqread_fixture.bin
server_pid=

cleanup() {
  if mount 2>/dev/null | grep -qF "$mnt_dir"; then
    fusermount3 -u "$mnt_dir" 2>/dev/null || true
    sleep 0.5
  fi
  [[ -n $server_pid ]] && kill "$server_pid" 2>/dev/null || true
  sleep 0.3
  [[ -n $server_pid ]] && kill -9 "$server_pid" 2>/dev/null || true
  rm -rf "$work_dir" 2>/dev/null || true
}
trap cleanup EXIT

echo "param-sweep -> $output_dir" | tee "$log"
{
  echo "timestamp_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "uname=$(uname -a)"
  echo "listen=$listen size_mb=$size_mb reps=$reps phase=$phase"
  echo "client=$client"
  echo "server_bin=$server_bin"
  echo "build_dir=$build_dir"
  echo "defaults=direct_read=1 direct_write=1 kernel_writeback_cache=1 keep_cache=0 read_ahead=$D_RA prefetch=$D_PF write_coalesce=$D_WC write_inflight=$D_WMIF max_pages=$D_MP read_threads=$D_RT"
  git rev-parse HEAD >/dev/null 2>&1 && echo "git_commit=$(git rev-parse HEAD)"
} > "$output_dir/run-context.txt"

# ---- start persistent server ----
echo "starting server: $server_bin --listen $listen --export $export_dir [auth token via env]" >> "$log"
VBAURFS_SERVER_AUTH_TOKEN="$auth_token" "$server_bin" --listen "$listen" --export "$export_dir" >> "$log" 2>&1 &
server_pid=$!
# Wait until the server logs that it is exporting (i.e. socket bound).
for _ in $(seq 1 60); do
  grep -q "exporting" "$log" 2>/dev/null && break
  kill -0 "$server_pid" 2>/dev/null || { echo "server died at startup" | tee -a "$log"; exit 1; }
  sleep 0.25
done

# ---- create the cold-read fixture server-side (fully allocated, not sparse) ----
if ! dd if=/dev/zero of="$export_dir/$fixture_name" bs=1M count="$size_mb" status=none; then
  echo "failed to create read fixture in $export_dir" | tee -a "$log"
  exit 1
fi
sync

printf 'phase,param,label,direct_read,direct_write,kwb_cache,keep_cache,read_ahead,prefetch,write_coalesce,write_inflight,max_pages,read_threads,rep,write_mibps,read_mibps,status\n' > "$raw_csv"

mount_ready() {
  for _ in $(seq 1 80); do
    mount 2>/dev/null | grep -qF "$mnt_dir" && return 0
    kill -0 "$1" 2>/dev/null || return 1
    sleep 0.25
  done
  return 1
}

# measure_config <phase> <param> <label> <dr> <dw> <kwb> <kc> <ra> <pf> <wc> <wmif> <mp> <rt>
measure_config() {
  local phase=$1 param=$2 label=$3 dr=$4 dw=$5 kwb=$6 kc=$7 ra=$8 pf=$9 wc=${10} wmif=${11} mp=${12} rt=${13}
  local rep
  for ((rep = 1; rep <= reps; ++rep)); do
    # Build flag list.
    local flags=(--server "$listen" --mount "$mnt_dir" --foreground)
    if [[ $dr == 1 ]]; then flags+=(--direct-read); else flags+=(--no-direct-read); fi
    if [[ $dw == 1 ]]; then flags+=(--direct-write); else flags+=(--no-direct-write); fi
    if [[ $kwb == 1 ]]; then flags+=(--kernel-writeback-cache); else flags+=(--no-kernel-writeback-cache); fi
    if [[ $kc == 1 ]]; then flags+=(--keep-cache); else flags+=(--no-keep-cache); fi
    flags+=(--read-ahead-size "$ra" --read-prefetch-depth "$pf" \
            --write-coalesce-size "$wc" --write-max-in-flight "$wmif" \
            --fuse-max-pages "$mp" --fuse-read-threads "$rt")
    # Emit the constant 14-field prefix once per rep; the two row writers
    # only append the trailing metrics/status fields.
    printf -v row_prefix '%s,%s,%s,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d' \
      "$phase" "$param" "$label" "$dr" "$dw" "$kwb" "$kc" "$ra" "$pf" "$wc" "$wmif" "$mp" "$rt" "$rep"

    VBAURFS_CLIENT_AUTH_TOKEN="$auth_token" "$client" "${flags[@]}" >> "$log" 2>&1 &
    local cpid=$!
    if ! mount_ready "$cpid"; then
      echo "MOUNT FAILED: $label rep=$rep" | tee -a "$log"
      kill "$cpid" 2>/dev/null || true
      printf '%s,%s,%s,%s\n' "$row_prefix" "-1" "-1" "mount_failed" >> "$raw_csv"
      continue
    fi

    # --- write test (O_WRONLY|O_CREAT|O_TRUNC, fsync at end) ---
    local wf="$mnt_dir/write-$$.bin" ws we wmib rmib status
    status=ok
    wmib=-1
    rmib=-1
    ws=$(date +%s%N)
    if dd if=/dev/zero of="$wf" bs=1M count="$size_mb" conv=fsync status=none; then
      we=$(date +%s%N)
      wmib=$(awk -v s="$ws" -v e="$we" -v mb="$size_mb" 'BEGIN{sec=(e-s)/1e9; r=0; if(sec>0) r=mb/sec; printf "%.3f", r}')
    else
      status=write_failed
      echo "WRITE FAILED: $label rep=$rep" | tee -a "$log"
    fi

    # --- cold read test (fixture untouched on this fresh mount) ---
    local rs re
    if [[ $status == ok ]]; then
      rs=$(date +%s%N)
      if dd if="$mnt_dir/$fixture_name" of=/dev/null bs=1M status=none; then
        re=$(date +%s%N)
        rmib=$(awk -v s="$rs" -v e="$re" -v mb="$size_mb" 'BEGIN{sec=(e-s)/1e9; r=0; if(sec>0) r=mb/sec; printf "%.3f", r}')
      else
        status=read_failed
        echo "READ FAILED: $label rep=$rep" | tee -a "$log"
      fi
    fi

    rm -f "$wf" 2>/dev/null || true
    fusermount3 -u "$mnt_dir" 2>/dev/null || true
    # wait for client to exit so next mount is clean
    for _ in $(seq 1 40); do kill -0 "$cpid" 2>/dev/null || break; sleep 0.1; done
    kill -9 "$cpid" 2>/dev/null || true

    printf '%s,%s,%s,%s\n' "$row_prefix" "$wmib" "$rmib" "$status" >> "$raw_csv"
    if [[ $status == ok ]]; then
      echo "  $label rep=$rep write=$wmib read=$rmib MiB/s" | tee -a "$log"
    else
      echo "  $label rep=$rep status=$status" | tee -a "$log"
    fi
  done
}

# ================= FACTORIAL (2^4 booleans) =================
if [[ $phase == factorial || $phase == both ]]; then
  echo "=== FACTORIAL (direct_read x direct_write x kwb_cache x keep_cache) ===" | tee -a "$log"
  for dr in 0 1; do for dw in 0 1; do for kwb in 0 1; do for kc in 0 1; do
    label="dr${dr}_dw${dw}_kwb${kwb}_kc${kc}"
    measure_config "factorial" "boolean" "$label" "$dr" "$dw" "$kwb" "$kc" \
      "$D_RA" "$D_PF" "$D_WC" "$D_WMIF" "$D_MP" "$D_RT"
  done; done; done; done
fi

# ================= OFAT (numeric, from all-default baseline) =================
if [[ $phase == ofat || $phase == both ]]; then
  echo "=== OFAT numeric sweeps (baseline = all defaults; buffered-read knobs use --no-direct-read) ===" | tee -a "$log"

  # --read-ahead-size and --write-coalesce-size are validated at
  # 1..8388608 (kMaxReadRequestSize / kMaxWriteSize, client.cpp
  # validate_client_config); levels above 8 MiB fail client validation and
  # waste two mount-retry windows per rep, so stay within the accepted
  # range.
  for ra in 1048576 2097152 4194304 8388608; do
    measure_config "ofat" "read_ahead" "ra=$ra" 0 1 1 0 "$ra" "$D_PF" "$D_WC" "$D_WMIF" "$D_MP" "$D_RT"
  done
  for pf in 0 1 3 6 12; do
    measure_config "ofat" "prefetch" "pf=$pf" 0 1 1 0 "$D_RA" "$pf" "$D_WC" "$D_WMIF" "$D_MP" "$D_RT"
  done
  for wc in 1048576 4194304 8388608; do
    measure_config "ofat" "write_coalesce" "wc=$wc" 1 1 1 0 "$D_RA" "$D_PF" "$wc" "$D_WMIF" "$D_MP" "$D_RT"
  done
  for wmif in 1 2 4 8 16 32; do
    measure_config "ofat" "write_inflight" "wmif=$wmif" 1 1 1 0 "$D_RA" "$D_PF" "$D_WC" "$wmif" "$D_MP" "$D_RT"
  done
  for mp in 256 512 1024 2048; do
    measure_config "ofat" "max_pages" "mp=$mp" 1 1 1 0 "$D_RA" "$D_PF" "$D_WC" "$D_WMIF" "$mp" "$D_RT"
  done
  for rt in 1 4 16 64 128; do
    measure_config "ofat" "read_threads" "rt=$rt" 1 1 1 0 "$D_RA" "$D_PF" "$D_WC" "$D_WMIF" "$D_MP" "$rt"
  done
fi

echo "Wrote $raw_csv" | tee -a "$log"
