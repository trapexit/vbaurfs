#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
[[ $(hostname -f) == iml310* ]] || { printf 'run on iml310 only\n' >&2; exit 2; }
probe=$root/instrumented
export VB_OUTDIR=$root/busy-control-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
server_bin=$probe/build/vbaurfs-server
current_client=$probe/build/vbaurfs-client
variant_client=$current_client
sha256sum "$probe/src/client.cpp" "$probe/src/server.cpp" \
  "$probe/build/vbaurfs-client" "$probe/build/vbaurfs-server" \
  > "$out/probe-input-hashes.sha256"
run_case busy-trace 1 control 2g
printf 'BUSY_PROBE_COMPLETE\n'
