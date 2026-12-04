#!/usr/bin/env bash
# Source-bound replay of the completed comparison with independent host tmpfs
# fixtures.  Run on the repository host; the untouched harness runs on iml310.
# Exit 0: complete, target met. Exit 20: complete, target unmet. Other nonzero:
# staging, harness, capture, or evidence-integrity failure (live roots retained).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

D=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-redesign.WCJCCvJq/vbaurfs-direct.b2juHGx7
COMPLETE=$D/complete-comparison
PARSER=$D/probe/compare_full_results.py
CLIENT=iml310.nyp-lab.ms.com
SERVER=iml39.nyp-lab.ms.com
SERVER_IP=10.253.3.139
UID_TAG=$(date -u +%Y%m%dT%H%M%SZ)-$$-$RANDOM$RANDOM
ROOT=/dev/shm/vbaurfs-direct-tmpfs-$UID_TAG
OUT=$D/probe/tmpfs-comparison-$UID_TAG
REQUIRED_BYTES=$((16 * 1024 * 1024 * 1024)) # 12 GiB fixtures + 4 GiB headroom.
CAPTURE_SUCCEEDED=0

[[ $ROOT == /dev/shm/vbaurfs-direct-tmpfs-* && $OUT == "$D"/probe/tmpfs-comparison-* ]] || {
  printf 'unsafe generated paths\n' >&2
  exit 2
}
[[ ! -e $OUT ]] || { printf 'output already exists: %s\n' "$OUT" >&2; exit 1; }
for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes -o ConnectTimeout=20 "$host" \
    "test ! -e '$ROOT'" || {
    printf 'refusing pre-existing live root on %s: %s\n' "$host" "$ROOT" >&2
    exit 1
  }
done
for path in \
  "$COMPLETE/base-source.tar" "$COMPLETE/candidate-source.tar" \
  "$COMPLETE/source-and-local-binary-hashes.sha256" \
  "$COMPLETE/remote-client-hashes.txt" "$COMPLETE/remote-server-hashes.txt" \
  "$COMPLETE/base/build/vbaurfs-client" "$COMPLETE/base/build/vbaurfs-server" \
  "$COMPLETE/base/vbaurfs-server" "$COMPLETE/candidate/build/vbaurfs-server" \
  "$COMPLETE/candidate/vbaurfs-server" \
  "$COMPLETE/harness/input-hashes.sha256" \
  "$D/probe/tmpfs-execution-harness.sha256" "$PARSER"; do
  [[ -f $path ]] || { printf 'missing source-bound input: %s\n' "$path" >&2; exit 1; }
done
[[ -x $COMPLETE/base/build/vbaurfs-client && -x $COMPLETE/base/vbaurfs-server && \
   -x $COMPLETE/candidate/vbaurfs-server && -x $COMPLETE/harness/mount-and-bench.sh && \
   -x $COMPLETE/harness/ssh-bound ]] || { printf 'source executables are not executable\n' >&2; exit 1; }

mkdir -p "$OUT/harness-logs" "$OUT/provenance/binaries/base/build" \
  "$OUT/provenance/binaries/base" "$OUT/provenance/binaries/candidate/build" \
  "$OUT/provenance/binaries/candidate"
cp "$0" "$OUT/run-tmpfs-comparison.sh"
cp "$PARSER" "$OUT/compare_full_results.py"
cp "$D/probe/tmpfs-execution-harness.sha256" "$OUT/provenance/"
cp -a "$COMPLETE/harness" "$OUT/harness"
cp -a "$COMPLETE/base-source.tar" "$COMPLETE/candidate-source.tar" \
  "$COMPLETE/source-and-local-binary-hashes.sha256" \
  "$COMPLETE/remote-client-hashes.txt" "$COMPLETE/remote-server-hashes.txt" \
  "$OUT/provenance/"
for log in base-build.log base-libfuse-build.log candidate-build.log candidate-libfuse-build.log; do
  [[ ! -f $COMPLETE/$log ]] || cp -a "$COMPLETE/$log" "$OUT/provenance/"
done
cp -a "$COMPLETE/base/build/vbaurfs-client" "$COMPLETE/base/build/vbaurfs-server" \
  "$OUT/provenance/binaries/base/build/"
cp -a "$COMPLETE/base/vbaurfs-server" "$OUT/provenance/binaries/base/"
cp -a "$COMPLETE/candidate/build/vbaurfs-server" "$OUT/provenance/binaries/candidate/build/"
cp -a "$COMPLETE/candidate/vbaurfs-server" "$OUT/provenance/binaries/candidate/"
(
  cd "$COMPLETE"
  sha256sum base/build/vbaurfs-client base/build/vbaurfs-server base/vbaurfs-server \
    candidate/build/vbaurfs-server candidate/vbaurfs-server \
    base-source.tar candidate-source.tar
  find harness toolroot -type f -print0 | sort -z | xargs -0 sha256sum
) > "$OUT/provenance/original-input-hashes.sha256"
awk '{print $2, $1}' "$OUT/provenance/original-input-hashes.sha256" \
  > "$OUT/provenance/original-hashes-by-path.txt"

# Authentication material is deliberately excluded from every capture. The
# untouched harness also removes live tokens before creating its artifacts.
capture_host() {
  local host=$1 destination=$2 extra=${3:-}
  mkdir -p "$destination"
  ssh -T -o BatchMode=yes -o ConnectTimeout=20 "$host" \
    "test -d '$ROOT/run' && tar -C '$ROOT' \
       --exclude=token --exclude='*/token' --exclude='*.pem' --exclude='*.key' \
       --exclude='id_rsa*' --exclude='id_ed25519*' \
       -cf - run $extra" | tar -C "$destination" -xf -
}
capture() {
  local client_extra=
  ssh -T -o BatchMode=yes -o ConnectTimeout=20 "$CLIENT" \
    "test ! -d '$ROOT/artifacts' || printf present" | grep -q present && client_extra=artifacts
  ssh -T -o BatchMode=yes -o ConnectTimeout=20 "$CLIENT" \
    "test ! -d '$ROOT/logs' || printf present" | grep -q present && client_extra="$client_extra logs"
  capture_host "$CLIENT" "$OUT" "$client_extra"
  capture_host "$SERVER" "$OUT/server"
  # An early failure can leave a token only in live ROOT/run; tar never copies it.
  if find "$OUT" -type f \( -name token -o -name '*.pem' -o -name '*.key' \
       -o -name 'id_rsa*' -o -name 'id_ed25519*' \) -print -quit | grep -q .; then
    printf 'credential-shaped file reached output; refusing preservation\n' >&2
    return 1
  fi
}
on_exit() {
  local rc=$?
  trap - EXIT
  if ((CAPTURE_SUCCEEDED == 0)) && [[ -d $OUT ]]; then
    set +e
    capture
    printf 'evidence retained at %s; live roots retained at %s on both hosts\n' \
      "$OUT" "$ROOT" >&2
    set -e
  fi
  printf '%s\n' "$rc" > "$OUT/exit-status.txt"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Validate the source binaries against the original-run manifest rather than
# merely creating a new self-consistent manifest from today's files.
sha256sum -c "$COMPLETE/source-and-local-binary-hashes.sha256" \
  > "$OUT/provenance/original-binary-manifest-check.txt"
: > "$OUT/provenance/original-remote-manifest-check.txt"
for manifest in remote-client-hashes.txt remote-server-hashes.txt; do
  while read -r expected original_path; do
    path=${original_path#"$COMPLETE"/}
    [[ $path != "$original_path" && ( $path == base/* || $path == candidate/* ) ]] || {
      printf 'unexpected path in original %s: %s\n' "$manifest" "$original_path" >&2
      exit 1
    }
    actual=$(awk -v p="$path" '$1 == p {print $2}' \
      "$OUT/provenance/original-hashes-by-path.txt")
    [[ $actual == "$expected" ]] || {
      printf 'original remote manifest/source mismatch: %s %s\n' "$manifest" "$path" >&2
      exit 1
    }
    printf '%s %s verified=true\n' "$manifest" "$path" \
      >> "$OUT/provenance/original-remote-manifest-check.txt"
  done < "$COMPLETE/$manifest"
done
# input-hashes.sha256 predates the last mount/fuse-battery edits and is kept
# as a legacy receipt. These frozen values match the canonical current inputs;
# also verify the executed mount script and its receipt in BOTH original arms.
: > "$OUT/provenance/execution-harness-hash-check.txt"
while read -r expected name; do
  actual=$(sha256sum "$COMPLETE/harness/$name" | awk '{print $1}')
  [[ $actual == "$expected" ]] || {
    printf 'frozen harness differs from execution-bound manifest: %s\n' "$name" >&2
    exit 1
  }
  printf '%s  %s\n' "$actual" "$name" >> "$OUT/provenance/execution-harness-hash-check.txt"
done < "$D/probe/tmpfs-execution-harness.sha256"
for label in baseline15-full direct01-full; do
  receipt=$COMPLETE/artifacts/$label/runtime
  expected=$(awk '$2 == "harness/mount-and-bench.sh" {print $1}' "$receipt/harness.sha256")
  [[ $expected =~ ^[0-9a-f]{64}$ ]]
  echo "$expected  mount-and-bench.sh" | grep -Fxf - "$D/probe/tmpfs-execution-harness.sha256"
  cmp "$COMPLETE/harness/mount-and-bench.sh" "$receipt/mount-and-bench.sh"
  actual=$(sha256sum "$COMPLETE/harness/mount-and-bench.sh" | awk '{print $1}')
  [[ $actual == "$expected" ]] || {
    printf 'replay mount script differs from %s execution receipt\n' "$label" >&2
    exit 1
  }
  printf '%s original=%s sha256=%s verified=true\n' \
    "$label" "$receipt/mount-and-bench.sh" "$actual" \
    >> "$OUT/provenance/original-execution-mount-check.txt"
done

# Stage exactly the original harness/toolroot and three client binaries. The
# server receives exactly its two server binaries. Nothing is rebuilt.
ssh -T -o BatchMode=yes "$CLIENT" \
  "set -e; mkdir -p '$ROOT/base/build' '$ROOT/candidate' '$ROOT/run' '$ROOT/export' '$ROOT/mnt/local'"
tar -C "$COMPLETE" -cf - harness toolroot | \
  ssh -T -o BatchMode=yes "$CLIENT" "tar -C '$ROOT' -xf -"
tar -C "$COMPLETE" -cf - base/build/vbaurfs-client base/vbaurfs-server candidate/vbaurfs-server | \
  ssh -T -o BatchMode=yes "$CLIENT" "tar -C '$ROOT' -xf -"
ssh -T -o BatchMode=yes "$SERVER" \
  "set -e; mkdir -p '$ROOT/base' '$ROOT/candidate' '$ROOT/run' '$ROOT/export'"
tar -C "$COMPLETE" -cf - base/vbaurfs-server candidate/vbaurfs-server | \
  ssh -T -o BatchMode=yes "$SERVER" "tar -C '$ROOT' -xf -"

: > "$OUT/provenance/client-staged-hashes.txt"
: > "$OUT/provenance/server-staged-hashes.txt"
for path in base/build/vbaurfs-client base/vbaurfs-server candidate/vbaurfs-server; do
  expected=$(awk -v p="$path" '$1 == p {print $2}' "$OUT/provenance/original-hashes-by-path.txt")
  [[ $expected =~ ^[0-9a-f]{64}$ ]] || { printf 'no expected hash for %s\n' "$path" >&2; exit 1; }
  actual=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$ROOT/$path'" | awk '{print $1}')
  [[ $actual == "$expected" ]] || { printf 'client binary hash mismatch: %s\n' "$path" >&2; exit 1; }
  printf '%s  %s\n' "$actual" "$path" >> "$OUT/provenance/client-staged-hashes.txt"
done
for path in base/vbaurfs-server candidate/vbaurfs-server; do
  expected=$(awk -v p="$path" '$1 == p {print $2}' "$OUT/provenance/original-hashes-by-path.txt")
  actual=$(ssh -T -o BatchMode=yes "$SERVER" "sha256sum '$ROOT/$path'" | awk '{print $1}')
  [[ $actual == "$expected" ]] || { printf 'server binary hash mismatch: %s\n' "$path" >&2; exit 1; }
  printf '%s  %s\n' "$actual" "$path" >> "$OUT/provenance/server-staged-hashes.txt"
done
# Prove the staged script payload also remained byte-identical.
(
  cd "$COMPLETE"
  find harness toolroot -type f -print0 | sort -z | xargs -0 sha256sum
) > "$OUT/provenance/original-script-tool-hashes.txt"
ssh -T -o BatchMode=yes "$CLIENT" \
  "cd '$ROOT' && find harness toolroot -type f -print0 | sort -z | xargs -0 sha256sum" \
  > "$OUT/provenance/staged-script-tool-hashes.txt"
cmp "$OUT/provenance/original-script-tool-hashes.txt" "$OUT/provenance/staged-script-tool-hashes.txt"
while read -r expected name; do
  actual=$(ssh -T -o BatchMode=yes "$CLIENT" "sha256sum '$ROOT/harness/$name'" | awk '{print $1}')
  [[ $actual == "$expected" ]] || {
    printf 'staged harness differs from canonical manifest: %s\n' "$name" >&2
    exit 1
  }
done < "$OUT/provenance/execution-harness-hash-check.txt"

# Tool presence is checked before any fixture allocation. Private fusermount3
# is never put in PATH; the harness uses the root-owned system helper instead.
ssh -T -o BatchMode=yes "$CLIENT" "set -euo pipefail
r='$ROOT'
test -x \"\$r/harness/mount-and-bench.sh\"
test -x \"\$r/harness/ssh-bound\"
test -x \"\$r/toolroot/usr/bin/fio\"
test -f \"\$r/toolroot/usr/lib64/fio/fio-libaio.so\"
test -f \"\$r/toolroot/networkfs-metadata.py\"
test -f \"\$r/toolroot/vbaurfs-metadata-timed.py\"
test -x \"\$r/toolroot/ssh373/usr/bin/sshfs\"
\"\$r/toolroot/usr/bin/sshfs\" --version | grep -q 'SSHFS version 3.7.7'
\"\$r/toolroot/ssh373/usr/bin/sshfs\" --version | grep -q 'SSHFS version 3.7.3'
for tool in ssh scp python3 sha256sum tar findmnt stat df fusermount3 mountpoint ss timeout; do command -v \"\$tool\" >/dev/null; done
"

# Require 16 GiB available in each tmpfs and in MemAvailable: the six 2 GiB
# zero files remain full-sized on server and client, with 4 GiB work headroom.
for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" "set -euo pipefail
r='$ROOT'
required='$REQUIRED_BYTES'
[[ \$(stat -f -c %T \"\$r\") == tmpfs ]]
[[ \$(stat -f -c %T \"\$r/export\") == tmpfs ]]
[[ \$(stat -f -c %T \"\$r/run\") == tmpfs ]]
[[ \$(findmnt -T \"\$r/export\" -n -o FSTYPE) == tmpfs ]]
[[ \$(findmnt -T \"\$r/run\" -n -o FSTYPE) == tmpfs ]]
avail=\$(df -B1 --output=avail \"\$r\" | awk 'NR == 2 {print \$1}')
mem=\$(awk '/^MemAvailable:/ {print \$2 * 1024}' /proc/meminfo)
[[ \$avail =~ ^[0-9]+$ && \$mem =~ ^[0-9]+$ ]]
((avail >= required && mem >= required))
printf 'host=%s\nroot=%s\nfilesystem=%s\ntmpfs_available_bytes=%s\nmem_available_bytes=%s\nrequired_bytes=%s\n' \
  \"\$(hostname -f)\" \"\$r\" \"\$(findmnt -T \"\$r\" -n -o SOURCE,FSTYPE)\" \"\$avail\" \"\$mem\" \"\$required\"
" > "$OUT/provenance/$host.storage.txt"
  cat "$OUT/provenance/$host.storage.txt"
done
# Client-local control data includes both runtime/run receipts and its local
# zero-filled source tree, not just the root directory.
ssh -T -o BatchMode=yes "$CLIENT" "set -e
[[ \$(stat -f -c %T '$ROOT/mnt/local') == tmpfs ]]
[[ \$(findmnt -T '$ROOT/mnt/local' -n -o FSTYPE) == tmpfs ]]
printf 'client_local_control=%s\nclient_local_fstype=tmpfs\n' '$ROOT/run'
printf 'server_export=%s\nserver_export_fstype=tmpfs\n' '$ROOT/export'
printf 'note=identical literal ROOT denotes independent tmpfs instances on iml310 and iml39\n'
" > "$OUT/provenance/storage-layout.txt"
cat "$OUT/provenance/storage-layout.txt"

run_full() {
  local label=$1 server_path=$2 rc
  printf 'running untouched harness: %s\n' "$label"
  set +e
  ssh -T -o BatchMode=yes "$CLIENT" \
    "cd '$ROOT' && env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME='$HOME' \
      VB_SESSION_ROOT='$ROOT' VB_LABEL='$label' VB_MODE=full VB_METRICS=0 \
      VB_SERVER_HOST='$SERVER' VB_SERVER_IP='$SERVER_IP' \
      VB_SERVER_BIN='$ROOT/$server_path' VB_CLIENT_BIN='$ROOT/base/build/vbaurfs-client' \
      bash '$ROOT/harness/mount-and-bench.sh'" \
    > "$OUT/harness-logs/$label.stdout-stderr.log" 2>&1
  rc=$?
  set -e
  printf '%s\n' "$rc" > "$OUT/harness-logs/$label.exit-status.txt"
  # cleanup.txt is the post-teardown authority; artifacts/runtime is earlier.
  ssh -T -o BatchMode=yes "$CLIENT" \
    "grep -qx 'cleanup_complete label=$label' '$ROOT/run/$label/cleanup.txt'" || {
    printf 'harness cleanup not complete for %s (rc=%s); evidence retained\n' "$label" "$rc" >&2
    return 1
  }
  ((rc == 0)) || { printf 'harness failed for %s (rc=%s)\n' "$label" "$rc" >&2; return 1; }
  capture
  [[ -d $OUT/artifacts/$label/receipts/fio && -d $OUT/artifacts/$label/receipts/metadata ]] || {
    printf 'captured receipts missing for %s\n' "$label" >&2
    return 1
  }
  check_libaio_binding "$label"
}

# This original plugin has DT_RPATH, not DT_RUNPATH: LD_LIBRARY_PATH cannot
# override its location. Preserve the plugin and prove its explicit dependency
# remains byte-identical to the staged copy before and after every benchmark.
check_libaio_binding() {
  local label=$1
  ssh -T -o BatchMode=yes "$CLIENT" "set -euo pipefail
plugin='$ROOT/toolroot/usr/lib64/fio/fio-libaio.so'
staged='$ROOT/toolroot/usr/lib64/libaio.so.1'
rpath=/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64
readelf -d \"\$plugin\" | grep -Fq 'Library rpath: ['\"\$rpath\"']'
resolved=\$(ldd \"\$plugin\" | awk '\$1 == \"libaio.so.1\" {print \$3}')
[[ \$resolved == \"\$rpath/libaio.so.1\" ]]
cmp \"\$resolved\" \"\$staged\"
printf 'label=%s\nplugin=%s\nstaged_library=%s\nresolved_library=%s\nreal_library=%s\nresolved_sha256=%s\nstaged_sha256=%s\n' \
  '$label' \"\$plugin\" \"\$staged\" \"\$resolved\" \"\$(readlink -f \"\$resolved\")\" \
  \"\$(sha256sum \"\$resolved\" | awk '{print \$1}')\" \
  \"\$(sha256sum \"\$staged\" | awk '{print \$1}')\"
" > "$OUT/provenance/libaio-binding-$label.txt"
  cat "$OUT/provenance/libaio-binding-$label.txt"
}

check_libaio_binding preflight

run_engagement() {
  local rc
  printf 'running untouched candidate engagement probe\n'
  set +e
  ssh -T -o BatchMode=yes "$CLIENT" \
    "cd '$ROOT' && env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME='$HOME' \
      VB_SESSION_ROOT='$ROOT' VB_LABEL=direct01-engage VB_MODE=metadata-probe \
      VB_METRICS=1 VB_METADATA_ARMS=vb VB_METADATA_REPS=1 \
      VB_SERVER_HOST='$SERVER' VB_SERVER_IP='$SERVER_IP' \
      VB_SERVER_BIN='$ROOT/candidate/vbaurfs-server' \
      VB_CLIENT_BIN='$ROOT/base/build/vbaurfs-client' \
      bash '$ROOT/harness/mount-and-bench.sh'" \
    > "$OUT/harness-logs/direct01-engage.stdout-stderr.log" 2>&1
  rc=$?
  set -e
  printf '%s\n' "$rc" > "$OUT/harness-logs/direct01-engage.exit-status.txt"
  ssh -T -o BatchMode=yes "$CLIENT" \
    "grep -qx 'cleanup_complete label=direct01-engage' '$ROOT/run/direct01-engage/cleanup.txt'" || {
    printf 'engagement cleanup not complete (rc=%s); evidence retained\n' "$rc" >&2
    return 1
  }
  ((rc == 0)) || { printf 'engagement harness failed (rc=%s)\n' "$rc" >&2; return 1; }
  capture
  [[ -s $OUT/artifacts/direct01-engage/server-metrics.csv && \
     -s $OUT/artifacts/direct01-engage/receipts/metadata/vb-r1.json ]] || {
    printf 'engagement metrics or metadata receipt missing\n' >&2
    return 1
  }
  check_libaio_binding direct01-engage
}

# Fresh proof binds the exact staged candidate server to the direct-frame path.
# Metrics remain confined to this diagnostic leg; each full performance replay
# below is explicitly VB_METRICS=0.
run_engagement
run_full baseline15-full base/vbaurfs-server
run_full direct01-full candidate/vbaurfs-server

# The harness's per-leg runtime receipts include client hashes collected on
# iml310 and server hashes returned by iml39. Check those captured records in
# addition to the independent two-host preflight queries above.
: > "$OUT/provenance/captured-runtime-binary-hash-check.txt"
for label in direct01-engage baseline15-full direct01-full; do
  expected=$(awk '$2 == "base/build/vbaurfs-client" {print $1}' \
    "$OUT/provenance/client-staged-hashes.txt")
  actual=$(awk -v p="$ROOT/base/build/vbaurfs-client" '$2 == p {print $1}' \
    "$OUT/artifacts/$label/runtime/client-hashes.txt")
  [[ $actual == "$expected" ]] || {
    printf 'captured iml310 client hash mismatch for %s\n' "$label" >&2
    exit 1
  }
  server_path=base/vbaurfs-server
  [[ $label == baseline15-full ]] || server_path=candidate/vbaurfs-server
  expected=$(awk -v p="$server_path" '$2 == p {print $1}' \
    "$OUT/provenance/server-staged-hashes.txt")
  actual=$(awk -v p="$ROOT/$server_path" '$2 == p {print $1}' \
    "$OUT/artifacts/$label/runtime/server-hashes.txt")
  [[ $actual == "$expected" ]] || {
    printf 'captured iml39 server hash mismatch for %s\n' "$label" >&2
    exit 1
  }
  printf '%s client=iml310:%s server=iml39:%s verified=true\n' \
    "$label" "$ROOT/base/build/vbaurfs-client" "$ROOT/$server_path" \
    >> "$OUT/provenance/captured-runtime-binary-hash-check.txt"
done

mkdir -p "$OUT/analysis"
set +e
python3 "$OUT/compare_full_results.py" "$OUT" \
  > "$OUT/analysis/compare.stdout.txt" 2> "$OUT/analysis/compare.stderr.txt"
parse_rc=$?
set -e
printf '%s\n' "$parse_rc" > "$OUT/analysis/compare.exit-status.txt"
cat "$OUT/analysis/compare.stdout.txt"
[[ ! -s $OUT/analysis/compare.stderr.txt ]] || cat "$OUT/analysis/compare.stderr.txt" >&2
[[ $parse_rc == 0 || $parse_rc == 1 ]] || {
  printf 'comparison result validation failed (rc=%s); roots retained\n' "$parse_rc" >&2
  exit 1
}
[[ -s $OUT/analysis/comparison.json && -s $OUT/analysis/comparison.md ]] || {
  printf 'parser did not preserve both comparison outputs\n' >&2
  exit 1
}
python3 - "$OUT/analysis/comparison.json" <<'PY'
import json
import sys
with open(sys.argv[1]) as stream:
    report = json.load(stream)
assert report['repetitions'] == 5
assert report['metric_count'] == 17
assert len(report['table']) == 17
for row in report['table']:
    assert len(row['baseline_values']) == len(row['candidate_values']) == 5
PY
capture
if find "$OUT" -type f \( -name token -o -name '*.pem' -o -name '*.key' \
     -o -name 'id_rsa*' -o -name 'id_ed25519*' \) -print -quit | grep -q .; then
  printf 'credential exclusion failed\n' >&2
  exit 1
fi

# No generated export, mount, or source data enters the archive: capture_host
# copies only run/ and artifacts/logs, never ROOT/export or ROOT/mnt.
# Before deleting a fresh root, prove that no mounted target or executable from
# beneath that exact root survives on its host. Any ambiguity retains the root.
for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" "set -euo pipefail
r='$ROOT'
bad=0
while IFS= read -r target; do
  case \"\$target\" in \"\$r\"|\"\$r\"/*) printf 'live mount: %s\n' \"\$target\" >&2; bad=1;; esac
done < <(findmnt -rn -o TARGET)
for proc in /proc/[0-9]*; do
  exe=\$(readlink \"\$proc/exe\" 2>/dev/null || true)
  case \"\$exe\" in \"\$r\"/*) printf 'live executable: %s %s\n' \"\$proc\" \"\$exe\" >&2; bad=1;; esac
done
((bad == 0))
"
done
CAPTURE_SUCCEEDED=1
for host in "$CLIENT" "$SERVER"; do
  ssh -T -o BatchMode=yes "$host" "rm -rf --one-file-system -- '$ROOT' && test ! -e '$ROOT'"
done

if ((parse_rc == 1)); then
  printf 'complete replay preserved; original 17-metric target was not met\n' >&2
  exit 20
fi
printf 'complete replay preserved; original 17-metric target was met\n'
