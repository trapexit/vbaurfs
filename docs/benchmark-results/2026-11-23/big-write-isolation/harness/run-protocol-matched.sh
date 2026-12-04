#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
[[ $(hostname -f) == iml310* ]] || { printf 'run on iml310 only\n' >&2; exit 2; }
export VB_OUTDIR=$root/protocol-matched-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
labels=(old-old new-new)
for repetition in 1 2 3; do
  for offset in 0 1; do
    label=${labels[$(((repetition - 1 + offset) % 2))]}
    if [[ $label == old-old ]]; then
      server_bin=$root/legacy/build/vbaurfs-server
      current_client=$root/legacy/build/vbaurfs-client
    else
      server_bin=$root/current/build/vbaurfs-server
      current_client=$root/current/build/vbaurfs-client
    fi
    run_case "$label" "$repetition" control 2g
  done
done
printf 'PROTOCOL_MATCHED_COMPLETE\n'
