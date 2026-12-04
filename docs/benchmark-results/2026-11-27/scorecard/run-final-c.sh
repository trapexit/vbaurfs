#!/bin/bash
# 20 ms added-RTT arms on the same gated binaries (plan 0.3 lists 1, 5 and
# 20 ms; final-a covered 1 and 5). Base arms are included so every ratio is
# within one run. scorecard.py is timeout's direct child.
set -u
V=/v/campus/vi/appl/msml/workspace/data/musumeci/dev/vbaurfs
R=$HOME/tmp/omp/vbaurfs-scorecard-runs
cd "$V" || exit 2
for n in $(env | sed -n 's/^\(VBAURFS_[^=]*\)=.*/\1/p'); do unset "$n"; done
export TMPDIR=$HOME/tmp/omp
sha256sum build/vbaurfs-client build/vbaurfs-server
echo "== final-c start $(date -u +%FT%TZ)"
timeout -s TERM -k 300 21600 python3 -B tools/scorecard.py \
  --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \
  --profile quick --rounds 5 --arms vb,ssh373,ssh377x4 \
  --added-rtt-ms 20 --out "$R/final-c" > "$R/final-c.log" 2>&1
echo "final-c rc=$? $(date -u +%FT%TZ)"
python3 -B tools/scorecard_analyze.py --render "$R/final-c" > /dev/null 2>&1; echo "final-c render rc=$?"
python3 -B tools/scorecard_analyze.py --verify "$R/final-c" | tail -1
