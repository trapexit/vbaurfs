#!/usr/bin/env bash
# Execute locally; serialize remote paired probes on iml310 -> iml39.
set -euo pipefail
scratch=${TMPDIR:?}/vbaurfs-next-performance
h=$scratch/latency-harness
r=$(cat "$h/lab-root.txt")
dest=${WAKE_EVIDENCE:?set WAKE_EVIDENCE}
mkdir -p "$dest"
cp "$h/mount-and-bench.sh" "$dest/mount-and-bench.sh"
sha256sum "$h/mount-and-bench.sh" "$h/run-fuse-battery.sh" "$0" > "$dest/harness.sha256"
: > "$dest/order.jsonl"
for pair in 1 2 3 4 5; do
  if ((pair % 2)); then variants=(base cand); else variants=(cand base); fi
  for variant in "${variants[@]}"; do
    label="wake1-p${pair}-${variant}"
    out="$dest/pair-${pair}-${variant}"
    printf '{"pair":%s,"variant":"%s","label":"%s"}\n' "$pair" "$variant" "$label" >> "$dest/order.jsonl"
    if [[ -s $out/validation.json ]]; then
      printf 'PRESERVED pair=%s variant=%s\n' "$pair" "$variant"
      continue
    fi
    mkdir -p "$out/logs"
    printf 'START pair=%s variant=%s\n' "$pair" "$variant"
    if [[ $variant == base ]]; then server_bus=$r/base/build/vbaurfs-server; else server_bus=$r/server-wake1; fi
    ssh -T -o BatchMode=yes iml310.nyp-lab.ms.com \
      env VB_SESSION_ROOT="$r" VB_LABEL="$label" VB_MODE=qd32 VB_METRICS=0 \
      VB_SERVER_BIN="$server_bus" VB_SERVER_PROCESS_BIN="$server_bus" \
      "$r/harness/mount-and-bench.sh" > "$out/logs/driver.log" 2>&1
    ssh -T -o BatchMode=yes iml310.nyp-lab.ms.com \
      "tar -C '$r/artifacts/$label' -cf - receipts runtime" | tar -C "$out" -xf -
    printf 'cleanup_complete label=%s\n' "$label" | \
      ssh -T -o BatchMode=yes iml310.nyp-lab.ms.com "cat '$r/run/$label/cleanup.txt'" > "$out/runtime/cleanup.txt"
    grep -Fx "cleanup_complete label=$label" "$out/runtime/cleanup.txt" >/dev/null
    ! grep -E 'CLEANUP-FAIL|Traceback|(^|[^0-9])error([^0-9]|$)' "$out/logs/driver.log" >/dev/null
    ssh -T -o BatchMode=yes iml310.nyp-lab.ms.com \
      "! grep -F CLEANUP-FAIL '$r/logs/driver-$label.log' >/dev/null 2>&1 || test ! -e '$r/logs/driver-$label.log'"
    printf 'DONE pair=%s variant=%s\n' "$pair" "$variant"
  done
done
printf 'PAIRED_PROBE_PASS pairs=5 candidates=10\n' | tee "$dest/PAIRED_PROBE_PASS"
