#!/bin/bash
# Final scorecard on the gated binaries. Run on iml310. One battery at a
# time; each scorecard is timeout's direct child so SIGTERM reaches it and
# its own teardown runs.
set -u
V=/v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs
R=$HOME/tmp/omp/vbaurfs-scorecard-runs
cd "$V" || exit 2
for n in $(env | sed -n 's/^\(VBAURFS_[^=]*\)=.*/\1/p'); do unset "$n"; done
export TMPDIR=$HOME/tmp/omp
sha256sum build/vbaurfs-client build/vbaurfs-server
echo "== final-a start $(date -u +%FT%TZ)"
timeout -s TERM -k 300 12600 python3 -B tools/scorecard.py \
  --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \
  --profile quick --rounds 5 --arms vb,ssh373,ssh377x4,local \
  --added-rtt-ms 1,5 --diagnostic --out "$R/final-a" > "$R/final-a.log" 2>&1
echo "final-a rc=$? $(date -u +%FT%TZ)"
echo "== final-b start $(date -u +%FT%TZ)"
timeout -s TERM -k 300 5400 python3 -B tools/scorecard.py \
  --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \
  --profile quick --rounds 5 --arms vb,ssh373,ssh377x4 \
  --cells seq-read-1,seq-read-4,rand-read-4k-qd1,rand-read-4k-qd32 \
  --export-root /var/tmp --cold-server-cache --out "$R/final-b" > "$R/final-b.log" 2>&1
echo "final-b rc=$? $(date -u +%FT%TZ)"
for d in final-a final-b; do
  python3 -B tools/scorecard_analyze.py --render "$R/$d" > /dev/null 2>&1; echo "$d render rc=$?"
  python3 -B tools/scorecard_analyze.py --verify "$R/$d" | tail -1
done
