#!/usr/bin/env bash
set -euo pipefail
session=${TMPDIR:?}/vbaurfs-next.ByIBvM
source_file=/v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs/src/connection_pool.cpp
source_manifest=$session/loadgate-prep/delivery-sha256.txt
expected_transport=$(python3 - "$source_manifest" "$source_file" <<'PY_DELIVERY_PIN'
from pathlib import Path
import sys
rows = [line.split(maxsplit=1)
        for line in Path(sys.argv[1]).read_text().splitlines() if line.strip()]
matches = [digest for digest, path in rows if path == sys.argv[2]]
assert len(matches) == 1, rows
digest = matches[0]
assert len(digest) == 64 and all(c in '0123456789abcdef' for c in digest)
print(digest)
PY_DELIVERY_PIN
)
[[ $(sha256sum "$source_file" | cut -d' ' -f1) == "$expected_transport" ]]
timeout -k 4 1500 ssh -o BatchMode=yes iml310.nyp-lab.ms.com bash -s -- "$expected_transport" <<'REMOTE_PRODUCT_BUILD' 2>&1 | tee "$session/candidate-loadgate-controlled-v3-build.log"
set -euo pipefail
expected_transport=$1
root=/dev/shm/vbaurfs-next.ByIBvM
name=candidate-loadgate-controlled-v3
cd "$root/$name"
printf 'expected_transport=%s\n' "$expected_transport"
printf 'received_transport=%s\n'
sha256sum src/connection_pool.cpp
[[ $(sha256sum src/connection_pool.cpp | cut -d' ' -f1) == "$expected_transport" ]] || {
  printf 'transport-source identity mismatch\n' >&2
  exit 1
}
printf 'compiler=%s\n' "$(command -v g++)"
g++ --version | head -n1
printf 'compiler_static_libatomic_query=%s\n' "$(g++ -print-file-name=libatomic.a)"
[[ -r /usr/lib64/libatomic.so.1 ]]
printf 'link_override=/usr/lib64/libatomic.so.1 -lrt -pthread\n'
make -B -j16 all LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread'
sha256sum build/vbaurfs-client build/vbaurfs-server src/connection_pool.cpp
REMOTE_PRODUCT_BUILD
