#!/usr/bin/env bash
# Stage a source-bound vbaurfs binary pair and run the preserved comparison.
# Runs on the controller, not on either timing host.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

label=${1:?label}
source_dir=${2:?source directory below the staged source root}
mode=${3:-full}
[[ $label =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || { echo 'invalid label' >&2; exit 2; }
[[ $source_dir =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]*$ ]] || { echo 'invalid source directory' >&2; exit 2; }
case $mode in full|mount-only|multi-write-probe) ;; *) echo 'mode must be full, mount-only, or multi-write-probe' >&2; exit 2;; esac
readonly CLIENT=iml310.nyp-lab.ms.com
readonly SERVER=iml39.nyp-lab.ms.com
readonly SERVER_IP=10.253.3.139
readonly SESSION=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-nextperf.CKuRSiiv
readonly SOURCE_ROOT=/dev/shm/vbaurfs-nextperf.CKuRSiiv
readonly BUNDLE=/v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs/docs/benchmark-results/2026-11-21/direct-response/tmpfs-validation
readonly TOOLROOT_SOURCE=/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot
readonly RUN_TAG=$(date -u +%Y%m%dT%H%M%SZ)-$$-$RANDOM$RANDOM
readonly ROOT=$SOURCE_ROOT/run-$label-$RUN_TAG
readonly OUT=$SESSION/$label
readonly REQUIRED_BYTES=$((16 * 1024 * 1024 * 1024))
readonly CLIENT_SOURCE=$SOURCE_ROOT/$source_dir/build/vbaurfs-client
# Keep the measured server identical across client variants. The candidate
# build log belongs only to the candidate client.
readonly SERVER_SOURCE=$SOURCE_ROOT/snapshot/build/vbaurfs-server
readonly SERVER_BUILD_LOG=$SOURCE_ROOT/server-build.log
readonly SOURCE_TAR=$SESSION/$source_dir-source.tar
if [[ $source_dir == snapshot ]]; then
    BUILD_LOG=$SOURCE_ROOT/build.log
    UNIT_TEST_LOG=$SOURCE_ROOT/unit-test.log
else
    BUILD_LOG=$SOURCE_ROOT/$source_dir.build.log
    UNIT_TEST_LOG=$SOURCE_ROOT/$source_dir.unit-test.log
fi
readonly BUILD_LOG UNIT_TEST_LOG
CAPTURE_FINISHED=0

[[ ! -e $OUT ]] || { echo "output already exists: $OUT" >&2; exit 2; }
[[ $ROOT == "$SOURCE_ROOT"/run-* ]] || { echo 'unsafe run root' >&2; exit 2; }
mkdir -p "$OUT/harness-logs" "$OUT/provenance" "$OUT/harness"
cp "$0" "$OUT/harness/$(basename "$0")"
[[ -f $SOURCE_TAR ]] || { echo "missing variant source archive: $SOURCE_TAR" >&2; exit 2; }
cp "$SOURCE_TAR" "$OUT/provenance/current-source.tar"
sha256sum "$SOURCE_TAR" > "$OUT/provenance/current-source.tar.sha256"
printf 'label=%s\nmode=%s\nsource_root=%s\nsource_dir=%s\nrun_root=%s\nclient_binary_source=%s\nserver_binary_source=%s\ntoolroot_source=%s\n' \
  "$label" "$mode" "$SOURCE_ROOT" "$source_dir" "$ROOT" "$CLIENT_SOURCE" "$SERVER_SOURCE" "$TOOLROOT_SOURCE" \
  > "$OUT/provenance/inputs.txt"
cp "$BUNDLE/provenance/tmpfs-execution-harness.sha256" "$OUT/provenance/"

# Validate the original harness files, not the stale legacy manifest.
: > "$OUT/provenance/harness-check.sha256"
for file in mount-and-bench.sh run-fuse-battery.sh ssh-bound vbaurfs-metadata-timed.py; do
  expected=$(awk -v p="$file" '$2 == p || $2 == "harness/" p {print $1}' "$BUNDLE/provenance/tmpfs-execution-harness.sha256")
  [[ $expected =~ ^[0-9a-f]{64}$ ]]
  printf '%s  harness/%s\n' "$expected" "$file" >> "$OUT/provenance/harness-check.sha256"
done
(cd "$BUNDLE" && sha256sum -c "$OUT/provenance/harness-check.sha256")
cp -a "$BUNDLE/harness/." "$OUT/harness/"

# Save the staged source and build inputs from the remote build host.
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$SOURCE_ROOT" "$CLIENT_SOURCE" "$source_dir" "$BUILD_LOG" "$UNIT_TEST_LOG" > "$OUT/provenance/current-client-source-and-binaries.sha256" <<'REMOTE_CLIENT_PROVENANCE'
set -euo pipefail
root=$1
client=$2
tree=$root/$3
build_log=$4
unit_test_log=$5
find "$tree" -path "$tree/build" -prune -o -path "$tree/vendored/libfuse/build" -prune -o -type f -print0 | sort -z | xargs -0 sha256sum
sha256sum "$client" "$build_log" "$unit_test_log"
REMOTE_CLIENT_PROVENANCE
ssh -T -o BatchMode=yes "$SERVER" '/bin/bash -s' -- "$SERVER_SOURCE" "$SERVER_BUILD_LOG" > "$OUT/provenance/server-binary-and-build-log.txt" <<'REMOTE_SERVER_PROVENANCE'
set -euo pipefail
test -s "$1"
test -s "$2"
printf 'server=%s build_log=%s\n' "$(hostname -f)" "$2"
sha256sum "$1" "$2"
cat "$2"
REMOTE_SERVER_PROVENANCE

capture() {
  local host=$1 destination=$2 label=$3
  mkdir -p "$destination"
  ssh -T -o BatchMode=yes -o ConnectTimeout=20 "$host" '/bin/bash -s' -- "$ROOT" "$label" <<'CAPTURE_HOST' | tar -C "$destination" -xf -
set -euo pipefail
r=$1
label=$2
paths=(run)
if [[ -d $r/artifacts/$label ]]; then
  paths+=("artifacts/$label")
fi
tar -C "$r" --exclude=token --exclude='*/token' --exclude='*.pem' --exclude='*.key' \
  --exclude='id_rsa*' --exclude='id_ed25519*' -cf - "${paths[@]}"
CAPTURE_HOST
  if find "$destination" -type f \( -name token -o -name '*.pem' -o -name '*.key' -o -name 'id_rsa*' -o -name 'id_ed25519*' \) -print -quit | grep -q .; then
    echo 'credential-shaped file reached capture' >&2
    return 1
  fi
}
on_exit() {
  local rc=$?
  trap - EXIT
  if ((CAPTURE_FINISHED == 0)); then
    set +e
    capture "$CLIENT" "$OUT/artifacts" "$label"
    capture "$SERVER" "$OUT/server-artifacts" "$label"
    set -e
  fi
  printf '%s\n' "$rc" > "$OUT/exit-status.txt"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" "test ! -e '$ROOT'" || { echo "refusing existing root on $host" >&2; exit 2; }
done

# Stage only the actual binaries and original tools. No production file in
# the working repository is overwritten by a benchmark build.
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" "$CLIENT_SOURCE" "$REQUIRED_BYTES" <<'STAGE_CLIENT'
set -euo pipefail
r=$1
src=$2
required=$3
mkdir -m 700 "$r"
mkdir -p "$r/base/build" "$r/run" "$r/mnt/local"
cp "$src" "$r/base/build/vbaurfs-client"
test -x "$r/base/build/vbaurfs-client"
STAGE_CLIENT
ssh -T -o BatchMode=yes "$SERVER" '/bin/bash -s' -- "$ROOT" "$SERVER_SOURCE" "$REQUIRED_BYTES" <<'STAGE_SERVER'
set -euo pipefail
r=$1
src=$2
required=$3
mkdir -m 700 "$r"
mkdir -p "$r/base" "$r/run"
cp "$src" "$r/base/vbaurfs-server"
test -x "$r/base/vbaurfs-server"
STAGE_SERVER
tar -C "$BUNDLE" -cf - harness | ssh -T -o BatchMode=yes "$CLIENT" "tar -C '$ROOT' -xf -"
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$TOOLROOT_SOURCE" "$ROOT" <<'STAGE_TOOLS'
set -euo pipefail
src=$1
r=$2
[[ $src == /dev/shm/vbaurfs-perf.dGC8pEjy/toolroot ]]
[[ $r == /dev/shm/vbaurfs-nextperf.CKuRSiiv/run-* ]]
for spec in \
  534a63f5b4a33ab58b55867b4f451d5c7cd1d894bec53037fc47d1705182029b:usr/bin/fio \
  bd0cfdca025f0fc85d39272a05fb0ba709ba1b91b001d7d7428ddbe3d38ebea8:usr/bin/sshfs \
  8d9179811119d9df78561e3f73daabc420a2dcce02bb3c3ae750b6e6c94c24ae:ssh373/usr/bin/sshfs \
  507cc15ca2f11ed2459b6929fc2e823fbdabf431335a343898551e3fb7d73c09:usr/lib64/fio/fio-libaio.so \
  04a838cf4de14d747af0af4ecbeb6ebabb4beefe5700214d72b9478235a55d97:usr/lib64/libaio.so.1 \
  70f936e3e64edf6679a1502f24a69f25ab71e742b77144f3797e022599a97775:vbaurfs-metadata-timed.py \
  70f936e3e64edf6679a1502f24a69f25ab71e742b77144f3797e022599a97775:networkfs-metadata.py; do
  expected=${spec%%:*}
  file=${spec#*:}
  printf '%s  %s/%s\n' "$expected" "$src" "$file" | sha256sum -c -
done
tar -C "${src%/toolroot}" -cf - toolroot | tar -C "$r" -xf -
# The copied helper must never shadow the root-owned system helper.
rm -f -- "$r/toolroot/usr/bin/fusermount3"
(cd "${src%/toolroot}" && find toolroot -type f ! -path toolroot/usr/bin/fusermount3 -print0 | sort -z | xargs -0 sha256sum > "$r/input-toolroot-hashes.txt")
(cd "$r" && find toolroot -type f ! -path toolroot/usr/bin/fusermount3 -print0 | sort -z | xargs -0 sha256sum > staged-toolroot-hashes.txt)
cmp "$r/input-toolroot-hashes.txt" "$r/staged-toolroot-hashes.txt"
STAGE_TOOLS

for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" '/bin/bash -s' -- "$ROOT" "$REQUIRED_BYTES" > "$OUT/provenance/$host.storage.txt" <<'CHECK_STORAGE'
set -euo pipefail
r=$1
required=$2
[[ $(stat -f -c %T "$r") == tmpfs ]]
[[ $(findmnt -T "$r" -n -o FSTYPE) == tmpfs ]]
avail=$(df -B1 --output=avail "$r" | awk 'NR == 2 {print $1}')
mem=$(awk '/^MemAvailable:/ {print $2 * 1024}' /proc/meminfo)
[[ $avail =~ ^[0-9]+$ && $mem =~ ^[0-9]+$ ]]
((avail >= required && mem >= required))
printf 'host=%s\nfilesystem=tmpfs\ntmpfs_available_bytes=%s\nmem_available_bytes=%s\nrequired_bytes=%s\n' "$(hostname -f)" "$avail" "$mem" "$required"
CHECK_STORAGE
done
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" > "$OUT/provenance/client-tool-and-binary-hashes.sha256" <<'CLIENT_HASHES'
set -euo pipefail
cd "$1"
find harness toolroot -type f -print0 | sort -z | xargs -0 sha256sum
sha256sum base/build/vbaurfs-client
CLIENT_HASHES
ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/base/vbaurfs-server'" > "$OUT/provenance/server-binary.sha256"

# Check the plugin's real, external libaio binding rather than claiming a
# hermetic toolroot. This preserves the original probe's explicit dependency.
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" > "$OUT/provenance/libaio-binding.txt" <<'CHECK_LIBAIO'
set -euo pipefail
r=$1
plugin=$r/toolroot/usr/lib64/fio/fio-libaio.so
staged=$r/toolroot/usr/lib64/libaio.so.1
expected=/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64
readelf -d "$plugin" | grep -F "Library rpath: [$expected]"
resolved=$(ldd "$plugin" | awk '$1 == "libaio.so.1" {print $3}')
[[ $resolved == "$expected/libaio.so.1" ]]
cmp "$resolved" "$staged"
printf 'resolved=%s\nreal=%s\n' "$resolved" "$(readlink -f "$resolved")"
sha256sum "$resolved" "$staged" "$plugin" "$r/toolroot/usr/bin/fio"
CHECK_LIBAIO
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" > "$OUT/provenance/tool-versions.txt" <<'CHECK_TOOLS'
set -euo pipefail
r=$1
"$r/toolroot/usr/bin/fio" --version
"$r/toolroot/usr/bin/sshfs" --version
"$r/toolroot/ssh373/usr/bin/sshfs" --version
ssh -V
for tool in ssh scp python3 sha256sum tar findmnt stat df fusermount3 mountpoint ss timeout; do command -v "$tool" >/dev/null; done
CHECK_TOOLS

printf 'RUN_ROOT=%s\n' "$ROOT" | tee -a "$SESSION/run-roots.txt"
set +e
ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" "$label" "$mode" "$SERVER" "$SERVER_IP" <<'RUN_BATTERY' > "$OUT/harness-logs/$label.stdout-stderr.log" 2>&1
set -euo pipefail
cd "$1"
env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$HOME" \
  VB_SESSION_ROOT="$1" VB_LABEL="$2" VB_MODE="$3" \
  VB_METRICS="$([[ $3 == multi-write-probe ]] && echo 1 || echo 0)" \
  VB_FALLOCATE_AB="$([[ $3 == multi-write-probe ]] && echo 1 || echo 0)" \
  VB_SERVER_HOST="$4" VB_SERVER_IP="$5" \
  VB_SERVER_BIN="$1/base/vbaurfs-server" VB_CLIENT_BIN="$1/base/build/vbaurfs-client" \
  bash "$1/harness/mount-and-bench.sh"
if [[ $3 == multi-write-probe ]]; then
  python3 - "$1" "$2" <<'CHECK_PROBE'
import json,pathlib,sys
root=pathlib.Path(sys.argv[1]); label=sys.argv[2]
config=(root/'run'/label/'runtime/config.txt').read_text().splitlines()
assert 'fallocate-ab=1' in config, config
rows=[json.loads(line) for line in (root/'receipts/trial-order.jsonl').read_text().splitlines() if line]
expected=[]
for target in ('vb','ssh377x4'):
  for rep in range(1,6):
    for variant in (('keep','none') if rep%2 else ('none','keep')):
      arm=f'{target}-{variant}'
      expected.append((arm,rep))
      receipt=root/'receipts/fio'/f'multi-write-1m-x4-{arm}-r{rep}.json'
      report=json.loads(receipt.read_text())
      assert len(report['jobs'])==4, receipt
      for job in report['jobs']:
        assert job['error']==0, receipt
        assert job['write']['io_bytes']==536870912, receipt
        expected_fallocate='none' if variant=='none' else None
        assert job['job options'].get('fallocate')==expected_fallocate, (receipt,job['job options'])
assert [(row['arm'],row['rep']) for row in rows]==expected, rows
print('FALLOCATE_PROBE_ACCEPTED trials=20 variant_identities_and_alternation=exact completed_bytes=2GiB_per_trial')
CHECK_PROBE
fi
RUN_BATTERY
rc=$?
set -e
printf '%s\n' "$rc" > "$OUT/harness-logs/$label.exit-status.txt"
[[ $rc == 0 ]] || { echo "harness failed: $label rc=$rc" >&2; exit "$rc"; }
ssh -T -o BatchMode=yes "$CLIENT" "grep -qx 'cleanup_complete label=$label' '$ROOT/run/$label/cleanup.txt'"

# Verify the intended roots and their processes are no longer live. Do not
# delete any data here: a later full leg may reuse the established fixture.
for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" '/bin/bash -s' -- "$ROOT" <<'VERIFY_CLEAN'
set -euo pipefail
r=$1
bad=0
while IFS= read -r target; do
  case "$target" in "$r"|"$r"/*) printf 'live mount: %s\n' "$target" >&2; bad=1;; esac
done < <(findmnt -rn -o TARGET)
for proc in /proc/[0-9]*; do
  exe=$(readlink "$proc/exe" 2>/dev/null || true)
  case "$exe" in "$r"/*) printf 'live executable: %s %s\n' "$proc" "$exe" >&2; bad=1;; esac
done
((bad == 0))
VERIFY_CLEAN
done

if [[ $mode == mount-only ]]; then
  # The successful harness run already checked sources through every live
  # FUSE mount before its function-only return. Those mounts are now gone, so
  # record the two actual backing trees rather than reading empty mountpoints.
  ssh -T -o BatchMode=yes "$SERVER" '/bin/bash -s' -- "$ROOT" > "$OUT/provenance/export-sources.txt" <<'CHECK_EXPORT_SOURCES'
set -euo pipefail
r=$1
for name in read-a.bin read-b-r1.bin read-b-r2.bin read-b-r3.bin read-b-r4.bin read-b-r5.bin; do
  actual=$(stat -c %s "$r/export/sources/$name")
  [[ $actual == 2147483648 ]]
  printf 'source=%s bytes=%s\n' "$name" "$actual"
done
CHECK_EXPORT_SOURCES
  ssh -T -o BatchMode=yes "$CLIENT" '/bin/bash -s' -- "$ROOT" > "$OUT/provenance/local-sources.txt" <<'CHECK_LOCAL_SOURCES'
set -euo pipefail
r=$1
for name in read-a.bin read-b-r1.bin read-b-r2.bin read-b-r3.bin read-b-r4.bin read-b-r5.bin; do
  actual=$(stat -c %s "$r/mnt/local/sources/$name")
  [[ $actual == 2147483648 ]]
  printf 'source=%s bytes=%s\n' "$name" "$actual"
done
CHECK_LOCAL_SOURCES
fi

capture "$CLIENT" "$OUT/artifacts" "$label"
capture "$SERVER" "$OUT/server-artifacts" "$label"
printf '%s\n' "$ROOT" > "$OUT/run-root.txt"
if [[ $mode == full ]]; then
  python3 - "$OUT/artifacts/artifacts/$label/receipts" <<'CHECK_RESULTS'
import json
import pathlib
import sys
root = pathlib.Path(sys.argv[1])
fio = list((root / 'fio').glob('*.json'))
metadata = list((root / 'metadata').glob('*.json'))
assert len(fio) == 205, len(fio)
assert len(metadata) == 40, len(metadata)
for path in fio + metadata:
    with path.open() as stream:
        report = json.load(stream)
    for job in report.get('jobs', []):
        assert job.get('error', 0) == 0, (path, job.get('error'))
print(f'validated_fio_receipts={len(fio)}')
print(f'validated_metadata_receipts={len(metadata)}')
CHECK_RESULTS
fi
CAPTURE_FINISHED=1
printf 'COMPARISON_COMPLETE label=%s mode=%s root=%s evidence=%s\n' "$label" "$mode" "$ROOT" "$OUT"
