#!/usr/bin/env bash
set -euo pipefail
umask 077

CLIENT=iml310.nyp-lab.ms.com
SERVER=iml39.nyp-lab.ms.com
ROOT=/dev/shm/vbaurfs-fresh-sshfs.Y4I3IMc4
LOCAL=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-fresh-sshfs.W4035v
COMMIT=2206802faff498577bf7a0dddc5e817b6339a5db
OUT=$LOCAL/measured
DEST=$PWD/docs/benchmark-results/2026-11-21/2206802f-sshfs-W4035v
STAGE=$LOCAL/harness-inputs
CURRENT_STAGE=initialization
RESUME_SELECTIVE=${VBAURFS_RESUME_SELECTIVE:-0}
[[ $RESUME_SELECTIVE == 0 || $RESUME_SELECTIVE == 1 ]] || exit 2

[[ $ROOT == /dev/shm/vbaurfs-fresh-sshfs.* && $ROOT != *..* ]] || exit 2
[[ $LOCAL == /v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-fresh-sshfs.* ]] || exit 2
[[ $COMMIT =~ ^[0-9a-f]{40}$ ]] || exit 2
[[ -d $PWD/src && -d $PWD/docs/benchmark-results/2026-11-21 ]] || exit 2
[[ ! -e $DEST ]] || { printf 'destination already exists: %s\n' "$DEST" >&2; exit 2; }
if [[ $RESUME_SELECTIVE == 0 ]]; then
  mkdir "$OUT" "$OUT/artifacts" "$OUT/harness-logs" "$OUT/provenance" "$OUT/analysis"
fi

check_owned_executable() {
  local host=$1 path=$2 output
  output=$(ssh -T -o BatchMode=yes "$host" "bash -s -- '$ROOT' '$path'" <<'CHECK'
set -euo pipefail
r=$1
expected=$2
ps -eo pid=,uid=,args= | awk -v uid="$(id -u)" -v program="$r/$expected" \
  '$2 == uid && $3 == program {print $1}'
CHECK
)
  if [[ -n $output ]]; then
    printf 'unexpected active private executable on %s: %s (%s)\n' "$host" "$path" "$output" >&2
    return 1
  fi
}

stop_owned() {
  local host=$1 role=$2 failures=0 pid path
  if [[ $role == client ]]; then
    ssh -T -o BatchMode=yes -o ConnectTimeout=15 "$host" "bash -s -- '$ROOT'" <<'STOPCLIENT' || failures=1
set -u
r=$1
failed=0
for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached ssh373x4; do
  if mountpoint -q "$r/mnt/$arm"; then
    timeout -k 2 15 fusermount3 -u "$r/mnt/$arm" || failed=1
  fi
done
for pidfile in "$r"/run/*/{vb,vb-uncached,ssh373,ssh377,ssh377x4,ssh377-uncached}.pid; do
  [[ -f $pidfile ]] || continue
  pid=$(cat "$pidfile")
  [[ $pid =~ ^[0-9]+$ ]] || { failed=1; continue; }
  if [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-client" ]]; then
    kill -TERM "$pid" 2>/dev/null || :
    for n in $(seq 1 100); do
      [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-client" ]] || break
      sleep 0.1
    done
    if [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-client" ]]; then
      kill -KILL "$pid" 2>/dev/null || failed=1
    fi
  fi
done
for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached ssh373x4; do
  mountpoint -q "$r/mnt/$arm" && failed=1
  if ps -eo pid=,uid=,args= | awk -v uid="$(id -u)" -v p="$r/bin/vbaurfs-client" \
       '$2 == uid && $3 == p {print $1}' | grep -q .; then
    failed=1
  fi
done
rm -f -- "$r"/run/*/token
exit "$failed"
STOPCLIENT
  else
    ssh -T -o BatchMode=yes -o ConnectTimeout=15 "$host" "bash -s -- '$ROOT'" <<'STOPSERVER' || failures=1
set -u
r=$1
failed=0
mapfile -t pids < <(ps -eo pid=,uid=,args= | awk -v uid="$(id -u)" -v p="$r/bin/vbaurfs-server" \
  '$2 == uid && $3 == p {print $1}')
for pid in "${pids[@]}"; do
  [[ $pid =~ ^[0-9]+$ ]] || { failed=1; continue; }
  [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-server" ]] || continue
  kill -TERM "$pid" 2>/dev/null || :
done
for n in $(seq 1 200); do
  remaining=0
  for pid in "${pids[@]}"; do
    [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-server" ]] && remaining=$((remaining+1)) || :
  done
  ((remaining == 0)) && break
  sleep 0.1
done
for pid in "${pids[@]}"; do
  if [[ $(readlink "/proc/$pid/exe" 2>/dev/null) == "$r/bin/vbaurfs-server" ]]; then
    kill -KILL "$pid" 2>/dev/null || failed=1
  fi
done
if ps -eo pid=,uid=,args= | awk -v uid="$(id -u)" -v p="$r/bin/vbaurfs-server" \
     '$2 == uid && $3 == p {print $1}' | grep -q .; then
  failed=1
fi
rm -f -- "$r"/run/*/token
exit "$failed"
STOPSERVER
  fi
  return "$failures"
}

cleanup_on_exit() {
  local rc=$?
  trap - EXIT
  if ((rc != 0)); then printf 'FAILED_STAGE=%s rc=%s\n' "$CURRENT_STAGE" "$rc" >&2; fi
  set +e
  stop_owned "$CLIENT" client
  stop_owned "$SERVER" server
  exit "$rc"
}
trap cleanup_on_exit EXIT
trap 'exit 130' INT

# Package only this run's experiment code and exact binaries, not old runtimes.
if [[ $RESUME_SELECTIVE == 0 ]]; then
  cp docs/benchmark-results/2026-11-21/write-path-reference/tools/fio "$STAGE/toolroot/usr/bin/fio"
  cp docs/benchmark-results/2026-11-21/write-path-reference/tools/sshfs "$STAGE/toolroot/usr/bin/sshfs"
  cp docs/benchmark-results/2026-11-21/write-path-reference/tools/networkfs-microprobe "$STAGE/toolroot/usr/bin/networkfs-microprobe"
  chmod 700 "$STAGE/toolroot/usr/bin/fio" "$STAGE/toolroot/usr/bin/sshfs" \
    "$STAGE/toolroot/usr/bin/networkfs-microprobe" \
    "$STAGE/toolroot/ssh373/usr/bin/sshfs" "$STAGE/toolroot/"*.py
  for script in "$STAGE/harness/"*.sh "$STAGE/harness/ssh-bound" \
                "$STAGE/reference-harness/"*.sh "$STAGE/reference-harness/ssh-bound"; do
    bash -n "$script"
    chmod 700 "$script"
  done
  tar -C "$STAGE" -cf "$OUT/provenance/harness-inputs.tar" harness reference-harness toolroot
  scp -q -o BatchMode=yes "$OUT/provenance/harness-inputs.tar" "$CLIENT:$ROOT/harness-inputs.tar"
  scp -q -o BatchMode=yes "$LOCAL/head-$COMMIT.tar" "$CLIENT:$ROOT/source-head.tar"
  scp -q -o BatchMode=yes "$LOCAL/head-$COMMIT.tar" "$SERVER:$ROOT/source-head.tar"
  CURRENT_STAGE=tool-staging
  ssh -T -o BatchMode=yes "$CLIENT" "bash -s -- '$ROOT'" > "$OUT/provenance/tool-identities.txt" <<'REMOTE'
set -euo pipefail
r=$1
mkdir -m 700 -p "$r/harness" "$r/reference-harness"
tar -xf "$r/harness-inputs.tar" -C "$r"
rm "$r/harness-inputs.tar"
[[ $($r/toolroot/usr/bin/fio --version) == fio-3.35 ]]
$r/toolroot/usr/bin/sshfs --version | grep -q 'SSHFS version 3.7.7'
$r/toolroot/ssh373/usr/bin/sshfs --version | grep -q 'SSHFS version 3.7.3'
cmp "$r/toolroot/networkfs-metadata.py" "$r/toolroot/vbaurfs-metadata-timed.py"
sha256sum "$r/bin/vbaurfs-client" "$r/source-head.tar" "$r/toolroot/usr/bin/fio" \
  "$r/toolroot/usr/bin/sshfs" "$r/toolroot/ssh373/usr/bin/sshfs" \
  "$r/toolroot/networkfs-metadata.py" "$r/toolroot/vbaurfs-metadata-timed.py" \
  "$r/toolroot/usr/bin/networkfs-microprobe"
$r/bin/vbaurfs-client --version
sshfs_default=$("$r/toolroot/usr/bin/sshfs" --version 2>&1 | grep 'FUSE library version')
printf 'sshfs_default_%s\n' "$sshfs_default"
REMOTE
  ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/bin/vbaurfs-server' '$ROOT/source-head.tar'" > "$OUT/provenance/server-identity.txt"
  scp -q -o BatchMode=yes "$SERVER:$ROOT/receipts/build.log" "$OUT/provenance/server-build.log"
  scp -q -o BatchMode=yes "$SERVER:$ROOT/receipts/compiler-version.txt" "$OUT/provenance/compiler-version.txt"
  scp -q -o BatchMode=yes "$CLIENT:$ROOT/posix-aio-read.json" "$OUT/provenance/async-read-probe.json"
  scp -q -o BatchMode=yes "$CLIENT:$ROOT/posix-aio-write.json" "$OUT/provenance/async-write-probe.json"
  ssh -T -o BatchMode=yes "$CLIENT" "bash -s -- '$ROOT'" <<'REMOTE'
set -euo pipefail
# Harnesses must load functions without measuring a second battery inside the mount driver.
grep -q 'VBAURFS_FUNCTIONS_ONLY' "$1/harness/run-fuse-battery.sh"
grep -q 'VBAURFS_FUNCTIONS_ONLY' "$1/reference-harness/run-fuse-battery.sh"
python3 - "$1" <<'PY'
import json
import sys
from pathlib import Path
r = Path(sys.argv[1])
for name, direction in [('async-read-probe', 'read'), ('async-write-probe', 'write')]:
    data = json.loads((r / ('posix-aio-' + name.split('-')[1] + '.json')).read_text())
    assert len(data['jobs']) == 1
    job = data['jobs'][0]
    assert job['error'] == 0
    assert job[direction]['total_ios'] == 16
    assert job[direction]['io_bytes'] == 65536
    assert job['job options']['iodepth'] == '32'
print('async_probe_validated=true')
PY
REMOTE

  prepare_fixture() {
    local host=$1 directory
    CURRENT_STAGE="fixture-$host"
    ssh -T -o BatchMode=yes "$host" "bash -s -- '$ROOT'" > "$OUT/provenance/$host.storage.txt" <<'REMOTE'
set -euo pipefail
r=$1
required=$((16 * 1024 * 1024 * 1024))
[[ $(stat -f -c %T "$r") == tmpfs ]]
mkdir -m 700 -p "$r/export/sources" "$r/export/work" "$r/mnt/local/sources" "$r/run"
[[ $(stat -f -c %T "$r/export") == tmpfs ]]
[[ $(stat -f -c %T "$r/mnt/local") == tmpfs ]]
source_names=(read-a.bin read-b-r{1..5}.bin)
for name in "${source_names[@]}"; do
  directory="$r/export/sources"
  if [[ $(hostname -f) == iml310* ]]; then
    directory="$r/mnt/local/sources"
  fi
  path="$directory/$name"
  if [[ ! -f $path ]]; then
    dd if=/dev/zero of="$path" bs=1M count=2048 status=none
  fi
  chmod 600 "$path"
  [[ $(stat -c %s "$path") == 2147483648 ]]
done
available=$(df -B1 --output=avail "$r" | awk 'NR == 2 {print $1}')
mem=$(awk '/^MemAvailable:/ {print $2 * 1024}' /proc/meminfo)
((available >= required && mem >= required))
printf 'host=%s\nfilesystem=tmpfs\navailable_bytes=%s\nmem_available_bytes=%s\n' \
  "$(hostname -f)" "$available" "$mem"
sha256sum "$r/source-head.tar"
REMOTE
    [[ $host == "$SERVER" ]] && directory="$ROOT/export" || directory="$ROOT/mnt/local"
    ssh -T -o BatchMode=yes "$host" "[[ \$(findmnt -T '$directory' -n -o FSTYPE) == tmpfs ]]"
  }
  prepare_fixture "$SERVER"
  prepare_fixture "$CLIENT"
  check_owned_executable "$SERVER" bin/vbaurfs-server
  check_owned_executable "$CLIENT" bin/vbaurfs-client
else
  # Reuse only a full measurement whose complete raw receipts already validated.
  CURRENT_STAGE=resume-selective-preflight
  [[ -s $OUT/artifacts/full/provenance.json ]]
  [[ -s $OUT/artifacts/full/analysis/results.json ]]
  [[ -s $OUT/provenance/compiler-version.txt && -s $LOCAL/head-$COMMIT.tar ]]
  python3 - "$OUT/artifacts/full" "$COMMIT" "$ROOT" <<'PY'
import json
import re
import sys
from pathlib import Path
root = Path(sys.argv[1])
identity = json.loads((root / 'provenance.json').read_text())
report = json.loads((root / 'analysis/results.json').read_text())
assert identity['source_commit'] == sys.argv[2]
assert identity['session_root'] == sys.argv[3]
assert report['mode'] == 'full'
assert report['source'] == identity
assert len(report['comparisons']) == 17
checks = report['measurement_validation']
assert checks['fio_receipt_count'] == 205
assert checks['metadata_receipt_count'] == 40
assert checks['trial_order_count'] == 240
for role in ('vbaurfs_client_sha256', 'vbaurfs_server_sha256'):
    assert re.fullmatch(r'[0-9a-f]{64}', identity[role])
PY
  check_owned_executable "$SERVER" bin/vbaurfs-server
  check_owned_executable "$CLIENT" bin/vbaurfs-client
  full_client_sha=$(jq -r '.vbaurfs_client_sha256' "$OUT/artifacts/full/provenance.json")
  full_server_sha=$(jq -r '.vbaurfs_server_sha256' "$OUT/artifacts/full/provenance.json")
  current_client_sha=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$ROOT/bin/vbaurfs-client'" | awk '{print $1}')
  current_server_sha=$(ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/bin/vbaurfs-server'" | awk '{print $1}')
  [[ $current_client_sha == "$full_client_sha" && $current_server_sha == "$full_server_sha" ]]
  ssh -T -o BatchMode=yes "$CLIENT" "bash -s -- '$ROOT'" <<'READY'
set -euo pipefail
r=$1
[[ -d $r/harness && ! -e $r/harness-used-full && -d $r/reference-harness ]]
for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached ssh373x4; do
  if mountpoint -q "$r/mnt/$arm"; then
    printf 'resume refused: still mounted: %s\n' "$r/mnt/$arm" >&2
    exit 1
  fi
done
READY
  printf 'RESUME_SELECTIVE_PREFLIGHT_OK\n'
fi

run_phase() {
  local label=$1 phase=$2 rc=0 engine archive_sha client_sha server_sha compiler
  CURRENT_STAGE="measure-$label"
  if [[ $phase == full ]]; then
    ssh -T -o BatchMode=yes "$CLIENT" "cd '$ROOT' && env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME='$HOME' \
      VB_SESSION_ROOT='$ROOT' VB_LABEL='$label' VB_MODE=full VB_METRICS=0 \
      VB_SERVER_HOST='$SERVER' VB_SERVER_IP=10.253.3.139 \
      VB_SERVER_BIN='$ROOT/bin/vbaurfs-server' VB_CLIENT_BIN='$ROOT/bin/vbaurfs-client' \
      bash '$ROOT/harness/mount-and-bench.sh'" > "$OUT/harness-logs/$label.log" 2>&1 || rc=$?
  else
    ssh -T -o BatchMode=yes "$CLIENT" "cd '$ROOT' && env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME='$HOME' \
      VB_SESSION_ROOT='$ROOT' VB_LABEL='$label' VB_MODE=discovery VB_METRICS=0 \
      VB_DISCOVERY_ARMS='vb ssh377 ssh377-uncached' VB_DISCOVERY_REPS=5 VB_DISCOVERY_RUNTIME=5 \
      VB_SERVER_HOST='$SERVER' VB_SERVER_IP=10.253.3.139 \
      VB_SERVER_BIN='$ROOT/bin/vbaurfs-server' VB_CLIENT_BIN='$ROOT/bin/vbaurfs-client' \
      bash '$ROOT/harness/mount-and-bench.sh'" > "$OUT/harness-logs/$label.log" 2>&1 || rc=$?
  fi
  printf '%s\n' "$rc" > "$OUT/harness-logs/$label.exit-status.txt"
  stop_owned "$SERVER" server
  if ((rc != 0)) || ! ssh -T -o BatchMode=yes "$CLIENT" "grep -qx 'cleanup_complete label=$label' '$ROOT/run/$label/cleanup.txt'"; then
    printf 'phase failure: %s rc=%s\n' "$label" "$rc" >&2
    tail -n 50 "$OUT/harness-logs/$label.log" >&2 || :
    return 1
  fi
  engine=$(ssh -T -o BatchMode=yes "$CLIENT" "awk -F= '\$1 == \"qd32_engine\" {print \$2}' '$ROOT/artifacts/$label/receipts/qd32-engine.txt'")
  [[ $engine =~ ^[A-Za-z0-9_.-]+$ ]]
  archive_sha=$(sha256sum "$LOCAL/head-$COMMIT.tar" | awk '{print $1}')
  client_sha=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$ROOT/bin/vbaurfs-client'" | awk '{print $1}')
  server_sha=$(ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/bin/vbaurfs-server'" | awk '{print $1}')
  compiler=$(cat "$OUT/provenance/compiler-version.txt")
  jq -n --arg commit "$COMMIT" --arg archive "$archive_sha" --arg root "$ROOT" \
    --arg client "$client_sha" --arg server "$server_sha" --arg engine "$engine" \
    --arg compiler "$compiler" '{
      schema:1, source_commit:$commit, source_archive_sha256:$archive,
      session_root:$root, vbaurfs_client_sha256:$client, vbaurfs_server_sha256:$server,
      async_io_engine:$engine, cxx_version:$compiler,
      measurement_scope:"latest committed source at study launch; working-tree-only changes excluded"
    }' > "$OUT/provenance/$label.json"
  scp -q -o BatchMode=yes "$OUT/provenance/$label.json" "$CLIENT:$ROOT/artifacts/$label/provenance.json"
  CURRENT_STAGE="capture-$label"
  ssh -T -o BatchMode=yes "$CLIENT" "tar -C '$ROOT/artifacts' --exclude=token --exclude='*/token' --exclude='*.pem' --exclude='*.key' -cf - '$label'" \
    | tar -C "$OUT/artifacts" -xf -
  if find "$OUT/artifacts/$label" -type f \( -name token -o -name '*.pem' -o -name '*.key' \) -print -quit | grep -q .; then
    printf 'credential-shaped file reached output for %s\n' "$label" >&2
    return 1
  fi
  CURRENT_STAGE="validate-$label"
  python3 "$LOCAL/analyze.py" "$OUT/artifacts/$label" --mode "$([[ $phase == full ]] && printf full || printf random-write)" \
    --commit "$COMMIT" --negative-control > "$OUT/analysis/$label.log"
  printf 'PHASE_%s_DONE\n' "$phase" | tr '[:lower:]' '[:upper:]'
}

if [[ $RESUME_SELECTIVE == 0 ]]; then
  run_phase full full
fi
ssh -T -o BatchMode=yes "$CLIENT" "mv '$ROOT/harness' '$ROOT/harness-used-full'; mkdir '$ROOT/harness'; cp '$ROOT/reference-harness/'* '$ROOT/harness/'"
run_phase random-write random-write
CURRENT_STAGE=publish
mkdir "$DEST"
cp -a "$OUT/artifacts" "$OUT/analysis" "$OUT/provenance" "$OUT/harness-logs" "$DEST/"
cp "$LOCAL/analyze.py" "$LOCAL/run-session.sh" "$DEST/"
printf 'archive=%s\n' "$DEST" > "$OUT/published-path.txt"
CURRENT_STAGE=embedded-cleanup
stop_owned "$CLIENT" client
stop_owned "$SERVER" server
ssh -T -o BatchMode=yes "$CLIENT" "rm -rf --one-file-system -- '$ROOT' && [[ ! -e '$ROOT' ]]"
ssh -T -o BatchMode=yes "$SERVER" "rm -rf --one-file-system -- '$ROOT' && [[ ! -e '$ROOT' ]]"
printf 'CLEANUP_OK\n'
