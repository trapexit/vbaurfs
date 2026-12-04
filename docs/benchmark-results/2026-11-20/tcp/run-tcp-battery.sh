#!/usr/bin/env bash
set -euo pipefail
r=/dev/shm/netcmp-xAhPJq
binary="$r/src/build/tcp-throughput"
endpoint=10.253.3.139:23941
outdir="$r/receipts/tcp"
mkdir -p "$outdir"

run_trial() {
  local mode=$1 rep=$2 mib=$3
  local output="$outdir/${mode}-r${rep}.csv"
  local temporary="${output}.tmp"
  local start_ns end_ns load
  load=$(cut -d' ' -f1-3 /proc/loadavg)
  start_ns=$(date +%s%N)
  timeout 90 "$binary" --client --connect "$endpoint" --mode "$mode" --mib "$mib" --chunk 1048576 > "$temporary"
  mv -- "$temporary" "$output"
  end_ns=$(date +%s%N)
  printf '{"mode":"%s","rep":%s,"output":"%s","start_epoch_ns":%s,"end_epoch_ns":%s,"loadavg":"%s"}\n' \
    "$mode" "$rep" "$output" "$start_ns" "$end_ns" "$load" >> "$r/receipts/tcp-trial-order.jsonl"
  printf 'TCP done mode=%s rep=%s MiB=%s: ' "$mode" "$rep" "$mib"
  tail -n 1 "$output"
}

run_trial upload 0 256
run_trial download 0 256
for rep in 1 2 3 4 5; do
  if ((rep % 2)); then modes=(upload download); else modes=(download upload); fi
  for mode in "${modes[@]}"; do run_trial "$mode" "$rep" 4096; done
done
printf 'TCP baseline complete\n'
