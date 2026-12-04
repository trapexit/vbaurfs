#!/usr/bin/env bash
set -euo pipefail

# Retains the established run-write-cause.sh completion, validation, and
# teardown functions. Only the current client is used; there is no candidate
# patch or partial-write success interpretation in this probe.
root=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-current-write.inx29h
source_root=/dev/shm/vbaurfs-cwrite-inx29h-current
export VB_OUTDIR=$root/current-evidence
export VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY

backend=/dev/shm/vbaurfs-cwrite-inx29h-server
mount_root=/dev/shm/vbaurfs-cwrite-inx29h-mnt
mkdir -p "$mount_root"
server_bin=$source_root/build/vbaurfs-server
current_client=$source_root/build/vbaurfs-client
sha256sum "$source_root/src/client.cpp" "$source_root/src/server.cpp" \
  "$server_bin" "$current_client" > "$out/current-source-and-binaries.sha256"
"$current_client" --help > "$out/current-client-help.txt"

for role in control ssh; do
  run_case warmup 0 "$role" 64m
done
for repetition in 1 2 3; do
  if ((repetition % 2)); then
    roles='control ssh'
  else
    roles='ssh control'
  fi
  for role in $roles; do
    run_case reference "$repetition" "$role" 2g
  done
done
python3 - "$out/results.csv" > "$out/summary.txt" <<'PY'
import csv, statistics, sys
with open(sys.argv[1], newline='') as f:
    rows = list(csv.DictReader(f))
for role in ('current', 'ssh'):
    selected = [r for r in rows if r['phase'] == 'reference' and r['client'] == role]
    assert len(selected) == 3, (role, selected)
    rates = [float(r['write_MiB_per_second']) for r in selected]
    for row in selected:
        assert int(row['write_bytes']) == 2147483648
        assert int(row['read_verify_bytes']) == 2147483648
    print('%s rates_MiB_per_second=%s median=%.3f' %
          (role, rates, statistics.median(rates)))
PY
cat "$out/summary.txt"
printf 'CURRENT_VS_SSH_WRITE_PROBE_COMPLETE\n'
