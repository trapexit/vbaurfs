#!/bin/bash
# Cross-host gate for --fuse-read-threads 32 vs the default 8, same binaries.
# Plan gate: 9 measured rounds, LAN and 5 ms, every read and metadata cell,
# plus writes so a regression elsewhere shows. A same-binary placebo arm
# (vb-placebo, default flags) bounds run-to-run noise.
set -u
V=/v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs
R=$HOME/tmp/omp/vbaurfs-scorecard-runs
cd "$V" || exit 2
for n in $(env | sed -n 's/^\(VBAURFS_[^=]*\)=.*/\1/p'); do unset "$n"; done
export TMPDIR=$HOME/tmp/omp
sha256sum build/vbaurfs-client build/vbaurfs-server
echo "== read-threads-gate start $(date -u +%FT%TZ)"
timeout -s TERM -k 300 21600 python3 -B tools/scorecard.py \
  --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \
  --profile quick --rounds 9 \
  --arms 'vb,vb:name=placebo,vb:name=rt32:--fuse-read-threads=32' \
  --cells seq-read-1,seq-read-4,rand-read-4k-qd1,rand-read-4k-qd32,meta,ls-l,untar,seq-write-1,rand-write-4k-qd32 \
  --added-rtt-ms 5 --out "$R/read-threads-gate" > "$R/read-threads-gate.log" 2>&1
echo "read-threads-gate rc=$? $(date -u +%FT%TZ)"
python3 -B tools/scorecard_analyze.py --render "$R/read-threads-gate" > /dev/null 2>&1; echo "render rc=$?"
python3 -B tools/scorecard_analyze.py --verify "$R/read-threads-gate" | tail -1
