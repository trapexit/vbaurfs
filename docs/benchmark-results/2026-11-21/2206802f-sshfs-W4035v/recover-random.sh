#!/usr/bin/env bash
set -euo pipefail
umask 077

L=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-fresh-sshfs.W4035v
ROOT=/dev/shm/vbaurfs-fresh-sshfs.Y4I3IMc4
CLIENT=iml310.nyp-lab.ms.com
SERVER=iml39.nyp-lab.ms.com
COMMIT=2206802faff498577bf7a0dddc5e817b6339a5db
ART=$L/measured/artifacts/random-write
OUT=$L/measured
HELPER=$L/harness-inputs/reference-harness/verify_random_writes.py
DEST=$PWD/docs/benchmark-results/2026-11-21/2206802f-sshfs-W4035v
STAGING=$DEST.pending

[[ $ROOT == /dev/shm/vbaurfs-fresh-sshfs.* && $ROOT != *..* ]]
[[ -d $ART/receipts/fio && -f $ART/runtime/cleanup.txt ]]
[[ -d $PWD/src && -d $PWD/docs/benchmark-results/2026-11-21 ]]
grep -qx 'cleanup_complete label=random-write' "$ART/runtime/cleanup.txt"
[[ ! -e $ART/provenance.json && ! -e $ART/runtime/post-measurement-recovery.txt ]]
[[ ! -e $OUT/provenance/random-write.json && ! -e $DEST && ! -e $STAGING ]]
[[ -s $OUT/provenance/full.json && -s $HELPER ]]
[[ $(find "$ART/receipts/fio" -type f -name '*.json' | wc -l) == 30 ]]
engine=$(awk -F= '$1 == "qd32_engine" {print $2}' "$ART/receipts/qd32-engine.txt")
python3 - "$OUT/provenance/full.json" "$COMMIT" "$ROOT" "$engine" <<'PY'
import json
import sys
with open(sys.argv[1]) as f:
    source = json.load(f)
assert source["source_commit"] == sys.argv[2]
assert source["session_root"] == sys.argv[3]
assert source["async_io_engine"] == sys.argv[4]
for name in ("vbaurfs_client_sha256", "vbaurfs_server_sha256", "source_archive_sha256"):
    value = source[name]
    assert isinstance(value, str) and len(value) == 64
    assert all(c in "0123456789abcdef" for c in value)
PY
expected_client=$(jq -er '.vbaurfs_client_sha256' "$OUT/provenance/full.json")
expected_server=$(jq -er '.vbaurfs_server_sha256' "$OUT/provenance/full.json")
actual_client=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$ROOT/bin/vbaurfs-client'" | awk '{print $1}')
actual_server=$(ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/bin/vbaurfs-server'" | awk '{print $1}')
[[ $actual_client == "$expected_client" && $actual_server == "$expected_server" ]]
cp "$OUT/provenance/full.json" "$OUT/provenance/random-write.json"
cp "$OUT/provenance/random-write.json" "$ART/provenance.json"
cp "$HELPER" "$ART/runtime/verify_random_writes.py"
cat > "$ART/runtime/post-measurement-recovery.txt" <<'NOTE'
The original reference run completed 30 FIO jobs with zero failed jobs and
finished its mount/server cleanup. Its post-measurement packaging then failed
because verify_only_qd1.py was missing. That retained helper was also for a
9-repetition QD1-only experiment, not this 5-repetition QD1-plus-QD32 study.
The original raw measurement receipts were captured before this recovery.
No FIO job was rerun during recovery. verify_random_writes.py and analyze.py
validate the preserved receipts. This file and the validator/provenance files
were added after measurement; measured FIO results were not changed.
NOTE
bash -n "$L/harness-inputs/reference-harness/mount-and-bench.sh"
python3 "$HELPER" "$ART" --include-uncached > "$OUT/analysis/random-write-reference-validation.log"
python3 "$L/analyze.py" "$ART" --mode random-write --commit "$COMMIT" --negative-control > "$OUT/analysis/random-write.log"
if find "$OUT/artifacts" -type f \( -name token -o -name '*.pem' -o -name '*.key' \) -print -quit | grep -q .; then
  printf 'credential-shaped file reached publication inputs\n' >&2
  exit 1
fi
tar -C "$L/harness-inputs/reference-harness" -cf "$OUT/provenance/random-write-validation-tools.tar" \
  mount-and-bench.sh verify_random_writes.py

for host in "$CLIENT" "$SERVER"; do
  role=client
  [[ $host == "$CLIENT" ]] || role=server
  ssh -T -o BatchMode=yes "$host" "bash -s -- '$ROOT' '$role'" <<'CLEAN'
set -euo pipefail
r=$1
role=$2
[[ $r == /dev/shm/vbaurfs-fresh-sshfs.* && $r != *..* ]]
if [[ $role == client ]]; then
  for arm in vb vb-uncached ssh373 ssh377 ssh377x4 ssh377-uncached ssh373x4; do
    if mountpoint -q "$r/mnt/$arm"; then
      printf 'still mounted: %s/mnt/%s\n' "$r" "$arm" >&2
      exit 1
    fi
  done
fi
if ps -eo pid=,uid=,args= | awk -v uid="$(id -u)" -v p="$r/bin/vbaurfs-$role" \
    '$2 == uid && $3 == p {print $1}' | grep -q .; then
  printf 'owned private executable is still active: %s\n' "$role" >&2
  exit 1
fi
rm -f -- "$r"/run/*/token
rm -rf --one-file-system -- "$r"
[[ ! -e $r ]]
CLEAN
done

mkdir "$STAGING"
cp -a "$OUT/artifacts" "$OUT/analysis" "$OUT/provenance" "$OUT/harness-logs" "$STAGING/"
cp "$L/analyze.py" "$L/run-session.sh" "$L/recover-random.sh" "$STAGING/"
mv "$STAGING" "$DEST"
printf 'PHASE_RANDOM-WRITE_DONE\nPUBLISHED=%s\nCLEANUP_OK\n' "$DEST"

