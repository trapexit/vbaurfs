#!/usr/bin/env bash
set -euo pipefail

scratch=${VBAURFS_STUDY_SCRATCH:?set VBAURFS_STUDY_SCRATCH to the private session root}
[[ $(hostname -s) == iml310 ]] || { echo 'read study must run on iml310' >&2; exit 2; }
server_host=iml39.nyp-lab.ms.com
remote_source=/dev/shm/vbaurfs-nextperf.CKuRSiiv/snapshot
study_id=${VBAURFS_READ_NAME:-trial03}
[[ $study_id =~ ^[a-z0-9][a-z0-9._-]*$ ]] || { echo 'unsafe study id' >&2; exit 2; }
lab_root=/dev/shm/vbaurfs-nextperf-readpair-$study_id
output=$scratch/readpair-buffered-$study_id
bundle=${VBAURFS_STUDY_BUNDLE:?set VBAURFS_STUDY_BUNDLE to the preserved provenance helpers}
[[ ! -e $lab_root && ! -e $output ]] || {
  echo 'read-study local root or output already exists; refusing overwrite' >&2; exit 2; }
ssh -T -o BatchMode=yes "$server_host" "test ! -e '$lab_root' && test -x '$remote_source/build/vbaurfs-server'" || {
  echo 'remote read-study root exists or frozen server is absent' >&2; exit 2; }
for input in "$remote_source/build/vbaurfs-client" "$remote_source/build/vbaurfs-server" \
             "$scratch/snapshot-source.tar" "$scratch/source/src/client.cpp" \
             "$scratch/source/src/metrics.cpp" "$scratch/source/src/connection_pool.cpp" \
             "$bundle/mount-and-bench.sh" "$bundle/discovery-workloads.sh" \
             "$bundle/run-fuse-battery.sh" "$bundle/ssh-bound" "$bundle/microprobe.cpp" \
             "$bundle/fio" "$bundle/fio-libaio" "$bundle/microprobe"; do
  [[ -f $input ]] || { echo "missing read-study input: $input" >&2; exit 2; }
done
install -d -m 700 "$lab_root"
ssh -T -o BatchMode=yes "$server_host" "install -d -m 700 '$lab_root'"
log=$output.console.log
printf 'READ_STUDY_CLIENT=%s\nREAD_STUDY_LAB_ROOT=%s\n' "$remote_source/build/vbaurfs-client" "$lab_root"
printf 'READ_STUDY_LOG=%s\n' "$log"
if python3 -B "$scratch/tools/driver-readpair.py" \
  --baseline-client "$remote_source/build/vbaurfs-client" \
  --candidate-client "$remote_source/build/vbaurfs-client" \
  --placebo-client "$remote_source/build/vbaurfs-client" \
  --server "$remote_source/build/vbaurfs-server" \
  --baseline-source-tree "$scratch/source" \
  --candidate-source-tree "$scratch/source" \
  --source-archive "$scratch/snapshot-source.tar" \
  --lab-root "$lab_root" --work-root "$lab_root" --output "$output" \
  --repetitions 9 --workloads read-buffered-1m --server-workers 16 \
  --fio "${VBAURFS_READ_FIO:-$bundle/fio}" --fio-libaio "$bundle/fio-libaio" \
  --microprobe "$bundle/microprobe" --mount-helper "$bundle/mount-and-bench.sh" \
  --discovery-helper "$bundle/discovery-workloads.sh" \
  --battery-helper "$bundle/run-fuse-battery.sh" --ssh-bound "$bundle/ssh-bound" \
  --microprobe-source "$bundle/microprobe.cpp" >"$log" 2>&1; then
  cat "$log"
else
  rc=$?
  cat "$log"
  exit "$rc"
fi
