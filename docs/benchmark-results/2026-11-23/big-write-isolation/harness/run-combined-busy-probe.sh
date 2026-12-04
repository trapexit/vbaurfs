#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
export VB_OUTDIR=$root/combined-busy-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
server_bin=$root/instrumented/build/vbaurfs-server
current_client=$root/legacy-big-write-only/build/vbaurfs-client
variant_client=$current_client
run_case combined-busy 1 control 2g
sha256sum "$server_bin" "$current_client" \
  "$root/instrumented/src/server.cpp" "$root/legacy-big-write-only/src/client.cpp" \
  > "$out/probe-input-hashes.sha256"
printf 'COMBINED_BUSY_PROBE_COMPLETE\n'
