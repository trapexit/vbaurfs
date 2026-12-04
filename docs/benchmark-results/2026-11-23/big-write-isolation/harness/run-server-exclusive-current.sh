#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
candidate=$root/server-exclusive-current
export VB_OUTDIR=$root/server-exclusive-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
server_bin=$candidate/build/vbaurfs-server
current_client=$root/current/build/vbaurfs-client
variant_client=$current_client
patch_rc=0
diff -u "$root/current/src/server.cpp" "$candidate/src/server.cpp" \
  > "$out/server-exclusive.patch" || patch_rc=$?
[[ $patch_rc == 1 && -s $out/server-exclusive.patch ]]
sha256sum "$root/current/src/server.cpp" "$candidate/src/server.cpp" \
  "$root/current/src/client.cpp" "$root/current/build/vbaurfs-client" \
  "$server_bin" > "$out/probe-input-hashes.sha256"
for repetition in 1 2 3; do
  run_case server-exclusive "$repetition" control 2g
done
printf 'SERVER_EXCLUSIVE_CONTROL_COMPLETE\n'
