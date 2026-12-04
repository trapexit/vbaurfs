#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
[[ $(hostname -f) == iml310* ]] || { printf 'run on iml310 only\n' >&2; exit 2; }
candidate=$root/legacy-big-write-only
export VB_OUTDIR=$root/big-write-only-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
server_bin=$root/legacy/build/vbaurfs-server
current_client=$candidate/build/vbaurfs-client
variant_client=$current_client
patch_rc=0
diff -u "$root/legacy/src/client.cpp" "$candidate/src/client.cpp" \
  > "$out/flag-only.patch" || patch_rc=$?
[[ $patch_rc == 1 && -s $out/flag-only.patch ]]
sha256sum "$root/legacy/src/client.cpp" "$candidate/src/client.cpp" \
  "$server_bin" "$current_client" > "$out/flag-only-input-hashes.sha256"
for repetition in 1 2 3; do
  run_case big-write-only "$repetition" control 2g
done
printf 'BIG_WRITE_ONLY_COMPLETE\n'
