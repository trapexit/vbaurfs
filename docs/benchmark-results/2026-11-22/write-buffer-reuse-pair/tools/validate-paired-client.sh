#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
r=/dev/shm/vbaurfs-improve.bFKr9R
run_prefix=allocation
if (( $# > 1 )); then
  printf 'usage: %s [attempt-tag]\n' "$0" >&2
  exit 2
fi
if (( $# == 1 )); then
  [[ $1 =~ ^[a-z0-9][a-z0-9-]*$ ]] || {
    printf 'invalid attempt tag: %s\n' "$1" >&2
    exit 2
  }
  run_prefix+="-"$1
fi
[[ $(hostname -f) == iml310* ]]
[[ -r $r/pair-baseline-src/src/client.cpp ]]
[[ -r $r/pair-baseline-src/Makefile ]]
[[ -r $r/harness/malloc-probe.so ]]
[[ -r /usr/lib64/libatomic.so.1 ]]
g++ -dumpfullversion > "$r/pair-compiler-version.txt"
for role in baseline c01; do
  if ! make -C "$r/pair-$role-src" -j16 -B build/vbaurfs-client \
    LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread' \
    > "$r/pair-$role-build.log" 2>&1; then
    printf 'PAIRED_BUILD_FAIL %s\n' "$role" >&2
    cat "$r/pair-$role-build.log" >&2
    exit 1
  fi
  if grep -E 'warning:|error:' "$r/pair-$role-build.log"; then
    exit 1
  fi
  printf 'PAIRED_BUILD_PASS %s\n' "$role"
done
sha256sum "$r/pair-baseline-src/src/client.cpp" \
  "$r/pair-c01-src/src/client.cpp" > "$r/pair-source-files.sha256"
sha256sum "$r/pair-baseline-src/build/vbaurfs-client" \
  "$r/pair-c01-src/build/vbaurfs-client" | tee "$r/pair-client-binaries.sha256"
ssh -Tn -o BatchMode=yes iml39.nyp-lab.ms.com \
  "sha256sum '$r/control-vbaurfs-server'" > "$r/pair-server.sha256"

for role in baseline c01; do
  label="$run_prefix-$role"
  if [[ $role == baseline ]]; then
    client="$r/pair-baseline-src/build/vbaurfs-client"
  elif [[ $role == c01 ]]; then
    client="$r/pair-c01-src/build/vbaurfs-client"
  else
    printf 'unknown role: %s\n' "$role" >&2
    exit 2
  fi
  VB_CLIENT_BIN="$client" VB_SERVER_BIN="$r/control-vbaurfs-server" \
    VB_MALLOC_ALLOCATION_PROBE=1 VB_MALLOC_ALLOCATION_LIBRARY="$r/harness/malloc-probe.so" \
    VB_METRICS=1 VB_SERVER_ENV=VBAURFS_METRICS=1 VB_SERVER_EXTRA='--workers 16' \
    VB_SESSION_ROOT="$r" VB_LABEL="$label" VB_MODE=variable-write-probe \
    "$r/harness/mount-and-bench.sh"
  test -s "$r/run/$label/vb-malloc-report.txt"
  test -s "$r/artifacts/$label/receipts/vary-offset-source.json"
  test -s "$r/artifacts/$label/receipts/vary-offset-backend.json"
  printf 'ALLOCATION_COUNT %s ' "$role"
  cat "$r/run/$label/vb-malloc-report.txt"
done
python3 - "$run_prefix" <<'PY'
from pathlib import Path
import json
import sys
r=Path('/dev/shm/vbaurfs-improve.bFKr9R')
prefix=sys.argv[1]
def requests(role):
    fields=dict(item.split('=',1) for item in
                (r/'run'/f'{prefix}-{role}'/'vb-malloc-report.txt').read_text().split())
    assert fields['allocation_bytes']=='1048576', fields
    assert set(fields)=={'allocation_bytes','requests'}, fields
    return int(fields['requests'])
base=requests('baseline')
c01=requests('c01')
assert base>0 and 0<c01<base, (base,c01)
payloads=[]
for role in ('baseline','c01'):
    artifacts=r/'artifacts'/f'{prefix}-{role}'/'receipts'
    source=json.loads((artifacts/'vary-offset-source.json').read_text())
    report=json.loads((artifacts/'vary-offset-backend.json').read_text())
    assert source['operation']=='write' and report['operation']=='verify', (source,report)
    for document in (source,report):
        assert document['path']=='vary-offset.0.bin', document
        assert document['bytes']==2*1024**3, document
        assert document['chunks']==2048 and document['chunk_bytes']==1024**2, document
        assert document['seed_id']=='vbaurfs-c01-vary-offset-v1', document
        assert document['algorithm']=='SHAKE-256(SEED || uint64le(chunk index) || uint32le(chunk bytes))', document
        assert len(document['sha256'])==64 and int(document['sha256'],16)>=0, document
    assert source['sha256']==report['sha256'], (source,report)
    payloads.append(report['sha256'])
assert payloads[0]==payloads[1], payloads
metrics=(r/'run'/f'{prefix}-c01'/'client-vb-metrics.csv').read_text()
reuse_rows=[line.split(',') for line in metrics.splitlines()
            if line.startswith('counter,client.write.spare_buffer_reuses,')]
assert reuse_rows and all(len(row)>=4 for row in reuse_rows), reuse_rows
reuse_total=max(float(row[3]) for row in reuse_rows)
assert reuse_total>0, reuse_rows
print('ALLOCATION_AB_VALIDATED',{'probe':prefix,'baseline_requests':base,'c01_requests':c01,
      'reduction_percent':100*(base-c01)/base,'reuse_counter_total':reuse_total})
print('PAYLOAD_BYTE_IDENTITY_VALIDATED',{'probe':prefix,'bytes':2*1024**3,'sha256':payloads[0],
      'backend_verification':'every byte compared with the SHAKE-256 stream in both complete files'})
PY
printf 'PAIRED_ALLOCATION_VALIDATION_SCRIPT_COMPLETE\n'
