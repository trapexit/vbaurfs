#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
 printf 'usage: %s full|metadata-probe|metadata-probe-cache1|multi-write-probe LABEL\n' "$0" >&2
 exit 2
fi
MODE=$1
LABEL=$2
RUN_MODE=$MODE
case "$MODE" in
 full|metadata-probe|multi-write-probe) ;;
 metadata-probe-cache1) RUN_MODE=metadata-probe ;;
 *) printf 'unsupported mode: %s\n' "$MODE" >&2; exit 2 ;;
esac
[[ $LABEL =~ ^[a-zA-Z0-9._-]+$ ]] || { printf 'unsafe label: %s\n' "$LABEL" >&2; exit 2; }

ROOT=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-perf.dGC8pEjy
R=/dev/shm/vbaurfs-perf.dGC8pEjy
CLIENT=iml310.nyp-lab.ms.com
SERVER=iml39.nyp-lab.ms.com
CLIENT_BIN=${CASE_CLIENT_BIN:-$R/source/V15R/build/vbaurfs-client}
SERVER_BIN=${CASE_SERVER_BIN:-$R/servers/V15R/vbaurfs-server}
OUT=$ROOT/results/$LABEL

if ! mkdir "$OUT"; then
  printf 'output already exists: %s\n' "$OUT" >&2
  exit 2
fi
mkdir "$OUT/input"
cp "$ROOT/harness/mount-and-bench.sh" "$OUT/input/"
cp "$ROOT/instrumentation-open/run-battery.sh" "$OUT/input/run-fuse-battery.sh"
cp /v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs/tools/networkfs-metadata.py "$OUT/input/"
if [[ -n ${CASE_RECEIPTS_DIR:-} ]]; then
  cp "$CASE_RECEIPTS_DIR"/{client-build.log,client-build-initial-lto-mismatch.log,server-build.log,source-file-hashes.sha256,source-archive.sha256,loopback-verification.json} "$OUT/input/"
else
  cp /dev/shm/vbaurfs-perf.dGC8pEjy/build-logs/v15-lock-repair-check.log "$OUT/input/"
  cp "$ROOT/source-bind/v15-repaired-source.sha256" "$OUT/input/"
fi
if [[ $MODE == metadata-probe || $MODE == metadata-probe-cache1 ]]; then
  cp "$ROOT/harness/create-attrs-probe.py" "$OUT/input/"
fi
sha256sum "$OUT/input"/* > "$OUT/input/local-files.sha256"

check_executable() {
  local host=$1 path=$2
  if ! ssh -T -o BatchMode=yes "$host" "test -x '$path'" </dev/null; then
    printf 'missing or non-executable: %s:%s\n' "$host" "$path" >&2
    exit 2
  fi
}
check_executable "$CLIENT" "$CLIENT_BIN"
check_executable "$CLIENT" "$R/harness/mount-and-bench.sh"
check_executable "$CLIENT" "$R/harness/run-fuse-battery.sh"
check_executable "$SERVER" "$SERVER_BIN"
if ssh -T -o BatchMode=yes "$CLIENT" \
  "pgrep -f '^bash $R/harness/mount-and-bench[.]sh$'" </dev/null >/dev/null; then
  printf 'another private comparison harness is still active\n' >&2
  exit 2
fi
deployments=(
  'mount-and-bench.sh:harness/mount-and-bench.sh'
  'run-fuse-battery.sh:harness/run-fuse-battery.sh'
  'networkfs-metadata.py:toolroot/vbaurfs-metadata-timed.py'
)
if [[ $MODE == metadata-probe || $MODE == metadata-probe-cache1 ]]; then
  deployments+=('create-attrs-probe.py:harness/create-attrs-probe.py')
fi
: > "$OUT/input/deployed-files.sha256"
for deployment in "${deployments[@]}"; do
  input_file=${deployment%%:*}
  remote_file=$R/${deployment#*:}
  scp -q -o BatchMode=yes "$OUT/input/$input_file" "$CLIENT:$remote_file"
  ssh -T -o BatchMode=yes "$CLIENT" "chmod 700 '$remote_file'" </dev/null
  input_hash=$(sha256sum "$OUT/input/$input_file" | awk '{print $1}')
  remote_hash=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$remote_file'" </dev/null | awk '{print $1}')
  if [[ $input_hash != "$remote_hash" ]]; then
    printf 'deployed harness mismatch: %s != %s\n' "$input_file" "$remote_file" >&2
    exit 2
  fi
  printf '%s  %s\n' "$remote_hash" "$remote_file" >> "$OUT/input/deployed-files.sha256"
done
if ssh -T -o BatchMode=yes "$CLIENT" \
  "test -e '$R/run/$LABEL' || test -e '$R/artifacts/$LABEL'" </dev/null; then
  printf 'runtime directory already exists for label: %s\n' "$LABEL" >&2
  exit 2
fi
for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached; do
  if ssh -T -o BatchMode=yes "$CLIENT" "mountpoint -q '$R/mnt/$arm'" </dev/null; then
    printf 'already mounted: %s\n' "$R/mnt/$arm" >&2
    exit 2
  fi
done
ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$CLIENT_BIN' '$R/harness/mount-and-bench.sh' '$R/harness/run-fuse-battery.sh' '$R/toolroot/vbaurfs-metadata-timed.py'" </dev/null > "$OUT/input/lab-files.sha256"
ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$SERVER_BIN'" </dev/null >> "$OUT/input/lab-files.sha256"

extra=()
if [[ $MODE == multi-write-probe ]]; then
  case ${CASE_FALLOCATE_AB:-0} in
    0|1) ;;
    *) printf 'CASE_FALLOCATE_AB must be 0 or 1\n' >&2; exit 2;;
  esac
  extra+=(env VB_METRICS=1 VBAURFS_METRICS_INTERVAL_SECONDS=1 VB_FALLOCATE_AB="${CASE_FALLOCATE_AB:-0}")
fi
if [[ $MODE == metadata-probe || $MODE == metadata-probe-cache1 ]]; then
  extra+=(env VB_METRICS=1 VB_METADATA_EXTENDED=1 VB_METADATA_REPS="${CASE_METADATA_REPS:-10}" VB_ATTRIBUTES_PROBE=1)
  if [[ -n ${CASE_METADATA_ARMS:-} ]]; then
    extra+=("VB_METADATA_ARMS=$CASE_METADATA_ARMS")
  fi
  if [[ -n ${CASE_METRICS_INTERVAL_SECONDS:-} ]]; then
    [[ $CASE_METRICS_INTERVAL_SECONDS =~ ^[1-9][0-9]*$ ]] || { printf 'CASE_METRICS_INTERVAL_SECONDS must be positive\n' >&2; exit 2; }
    extra+=("VBAURFS_METRICS_INTERVAL_SECONDS=$CASE_METRICS_INTERVAL_SECONDS")
  fi
fi
if [[ $MODE == metadata-probe && -n ${CASE_CLIENT_EXTRA:-} ]]; then
  extra+=(env VB_CLIENT_EXTRA="$CASE_CLIENT_EXTRA")
fi
if [[ $MODE == metadata-probe-cache1 ]]; then
  extra+=(env VB_CLIENT_EXTRA="--metadata-cache-timeout 1")
fi
printf -v remote '%q ' "${extra[@]}" env VB_SESSION_ROOT="$R" VB_LABEL="$LABEL" \
  VB_MODE="$RUN_MODE" VB_SERVER_BIN="$SERVER_BIN" VB_CLIENT_BIN="$CLIENT_BIN" \
  bash "$R/harness/mount-and-bench.sh"
printf 'mode=%s\nlabel=%s\nclient=%s\nserver=%s\nclient-bin=%s\nserver-bin=%s\n' \
  "$MODE" "$LABEL" "$CLIENT" "$SERVER" "$CLIENT_BIN" "$SERVER_BIN" > "$OUT/launch.txt"
if [[ $MODE == multi-write-probe ]]; then
  printf 'fallocate-ab=%s\n' "${CASE_FALLOCATE_AB:-0}" >> "$OUT/launch.txt"
fi
set +e
ssh -T -o BatchMode=yes "$CLIENT" "$remote" > "$OUT/driver.log" 2>&1
status=$?
set -e
printf '%s\n' "$status" > "$OUT/driver.status"
if [[ $status -eq 0 && $MODE != mount-only && $MODE != fused-open-probe ]]; then
  fetch_status=0
  scp -q -r -o BatchMode=yes "$CLIENT:$R/artifacts/$LABEL" "$OUT/raw" || fetch_status=$?
  printf '%s\n' "$fetch_status" > "$OUT/artifact.status"
  if [[ $fetch_status -ne 0 ]]; then
    printf 'artifact fetch failed: status=%d remote=%s\n' "$fetch_status" "$CLIENT:$R/artifacts/$LABEL" >&2
    exit "$fetch_status"
  fi
fi
cat "$OUT/driver.log"
exit "$status"
