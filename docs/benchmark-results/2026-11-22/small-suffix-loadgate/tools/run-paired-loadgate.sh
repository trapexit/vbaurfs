#!/usr/bin/env bash
# Run on iml310 after the full-matrix timing job has completed.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export LC_ALL=C
base=/dev/shm/vbaurfs-next.ByIBvM
session=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-next.ByIBvM
server=iml39.nyp-lab.ms.com
[[ $(hostname -s) == iml310 ]]
[[ -x $base/snapshot/build/vbaurfs-client ]]
[[ -x $base/candidate-loadgate-controlled-v3/build/vbaurfs-client ]]
[[ $(sha256sum "$base/snapshot/build/vbaurfs-client" | cut -d' ' -f1) == 6ae3b817a772550970778b1e1840365e35ad3fedb8849182cfd68753f3585f2d ]]
tag=$(date -u +%Y%m%dT%H%M%SZ)-$$
label=small-suffix-$tag
lab=$base/paired-$tag
[[ $lab == "$base"/paired-* ]]
[[ ! -e $lab ]]
ssh -T -o BatchMode=yes "$server" "test ! -e '$lab' && mkdir -m 700 '$lab'"
mkdir -m 700 "$lab"
mkdir -p "$lab/toolroot/usr/bin"
cp /v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs/docs/benchmark-results/2026-11-21/write-path-reference/tools/networkfs-microprobe "$lab/toolroot/usr/bin/networkfs-microprobe"
cp "$session/paired-suffix/harness/microprobe.cpp" "$lab/toolroot/microprobe.cpp"
cp "$session/paired-loadgate/driver.py" "$lab/driver.py"
[[ $(sha256sum "$lab/toolroot/usr/bin/networkfs-microprobe" | cut -d' ' -f1) == 8e647823a12fe13123bb0dc7b5fbc5e2ad6f6ea3d954381c993153f031601498 ]]
[[ $(sha256sum "$lab/toolroot/microprobe.cpp" | cut -d' ' -f1) == 487c3e67dd4af4b57c05f8deb7ef79fc7d1f247f8521e1074619d6c61bac0fe6 ]]
chmod 700 "$lab/toolroot/usr/bin/networkfs-microprobe" "$lab/driver.py"
python3 -m py_compile "$lab/driver.py"
args=(
  "$lab/driver.py"
  --baseline-client "$base/snapshot/build/vbaurfs-client"
  --candidate-client "$base/candidate-loadgate-controlled-v3/build/vbaurfs-client"
  --server "$base/snapshot/build/vbaurfs-server"
  --lab-root "$lab"
  --work-root "$lab"
  --output "$lab/out"
  --label "$label"
  --repetitions 9
  --qd32-repetitions 5
  --workloads randwrite-4k-qd1,append-microprobe,randwrite-4k-qd32
  --server-host "$server"
  --server-ip 10.253.3.139
  --server-workers 16
  --fio /dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/bin/fio
  --fio-libaio /dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64/fio/fio-libaio.so
  --microprobe "$lab/toolroot/usr/bin/networkfs-microprobe"
  --mount-helper "$session/paired-suffix/harness/mount-and-bench.sh"
  --discovery-helper "$session/paired-suffix/harness/discovery-workloads.sh"
  --battery-helper "$session/paired-suffix/harness/run-fuse-battery.sh"
  --ssh-bound "$session/paired-suffix/harness/ssh-bound"
  --microprobe-source "$lab/toolroot/microprobe.cpp"
  --baseline-source-tree "$base/snapshot"
  --candidate-source-tree "$base/candidate-loadgate-controlled-v3"
  --source-archive "$session/snapshot-source.tar"
)
capture=$session/paired-output-$tag
finish() {
  rc=$?
  if [[ -d $lab/out && ! -e $capture ]]; then
    cp -a "$lab/out" "$capture"
  fi
  printf 'PAIRED_DRIVER_EXIT=%s\nLAB_ROOT=%s\nCAPTURE=%s\n' "$rc" "$lab" "$capture"
  exit "$rc"
}
trap finish EXIT
printf 'PAIRED_ARGS='; printf '%q ' "${args[@]}"; printf '\n'
"${args[@]}" > "$lab/driver.log" 2>&1
python3 - "$lab/out/cleanup.json" <<'CHECK_CLEANUP'
import json
import sys
with open(sys.argv[1]) as stream:
    report = json.load(stream)
assert report["complete"] is True, report
print("PAIRED_CLEANUP_COMPLETE")
CHECK_CLEANUP
cat "$lab/driver.log"
printf 'PAIRED_MEASUREMENT_COMPLETE label=%s\n' "$label"
