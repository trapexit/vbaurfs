#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")" && pwd)
mode=$1
case $mode in
  combined) candidate=$root/legacy-big-write-only ;;
  local-xattr-only) candidate=$root/legacy-local-xattr-only ;;
  *) printf 'mode must be combined or local-xattr-only\n' >&2; exit 2 ;;
esac
export VB_OUTDIR=$root/$mode-evidence VB_FUNCTIONS_ONLY=1
source "$root/run-write-cause.sh"
unset VB_FUNCTIONS_ONLY
server_bin=$root/legacy/build/vbaurfs-server
current_client=$candidate/build/vbaurfs-client
variant_client=$current_client
patch_rc=0
diff -u "$root/legacy/src/client.cpp" "$candidate/src/client.cpp" \
  > "$out/client.patch" || patch_rc=$?
[[ $patch_rc == 1 && -s $out/client.patch ]]
sha256sum "$root/legacy/src/client.cpp" "$candidate/src/client.cpp" \
  "$server_bin" "$current_client" > "$out/input-hashes-extra.sha256"
for repetition in 1 2 3; do
  run_case "$mode" "$repetition" control 2g
done
printf 'CLIENT_ISOLATION_COMPLETE %s\n' "$mode"
