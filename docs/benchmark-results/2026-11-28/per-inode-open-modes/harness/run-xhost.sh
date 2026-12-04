#!/bin/bash
# Cross-host write gate for per-inode open modes (plan 2.2 V1).
# Server iml39 (eb42eeea), client CLI (default iml310); arms: base (c1e138e8,
# gated pre-V1 client), base-placebo (same binary), cand (V1 client),
# base-fast (base + --fast-write-only, the unsafe upper bound). Nine rounds,
# arm order rotated per round. One battery at a time; per-run dirs and port.
set -u
W=$HOME/tmp/omp/v1-gate
SRV=iml39.nyp-lab.ms.com; SRV_IP=10.253.3.139; CLI=${CLI:-iml310.nyp-lab.ms.com}
SSH="ssh -T -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15"
PORT=${PORT:-24811}
SD=/dev/shm/vb-v1-$PORT-srv; CD=/dev/shm/vb-v1-$PORT-cli
ROUNDS=${ROUNDS:-9}; SEQ_MIB=${SEQ_MIB:-4096}
OUT=${OUT:-$W/xhost}
mkdir -p "$OUT"
sha256sum $W/base/vbaurfs-client $W/cand/vbaurfs-client $W/vbaurfs-server $W/xh-v1.py | tee "$OUT/pins.txt"
TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')

teardown() {
  # '[x]h-v1' so pkill cannot match this remote shell's own command line.
  $SSH $CLI "for m in \$(awk '\$2 ~ \"^$CD/\" {print \$2}' /proc/mounts); do fusermount3 -uz \"\$m\"; done; pkill -u \$(id -u) -f '[x]h-v1.py' ; rm -rf $CD" || true
  $SSH $SRV "[ -f $SD/pid ] && kill -TERM \$(cat $SD/pid) 2>/dev/null; sleep 2; [ -f $SD/pid ] && kill -KILL \$(cat $SD/pid) 2>/dev/null; cp $SD/server.log $OUT/server.log 2>/dev/null; rm -rf $SD" || true
}
trap teardown EXIT

echo "== start $(date -u +%FT%TZ) port=$PORT rounds=$ROUNDS seq_mib=$SEQ_MIB"
$SSH $SRV "uname -r; uptime" | tee "$OUT/server-host.txt"
$SSH $CLI "uname -r; uptime" | tee "$OUT/client-host.txt"
$SSH $SRV "set -e; rm -rf $SD; mkdir -p $SD/export; chmod 0711 $SD; umask 077; printf '%s\n' $TOKEN > $SD/token
  for n in \$(env | sed -n 's/^\(VBAURFS_[^=]*\)=.*/\1/p'); do unset \$n; done
  setsid nohup $W/vbaurfs-server --listen $SRV_IP:$PORT --export $SD/export --workers 16 --auth-token-file $SD/token > $SD/server.log 2>&1 < /dev/null &
  echo \$! > $SD/pid; sleep 2; kill -0 \$(cat $SD/pid); ss -ltn | grep -c :$PORT" || { echo "server start failed"; exit 3; }
$SSH $CLI "set -e; rm -rf $CD; mkdir -p $CD/work; chmod 0711 $CD; umask 077; printf '%s\n' $TOKEN > $CD/token"
ARMS='[["base","'$W'/base/vbaurfs-client",[]],["base-placebo","'$W'/base/vbaurfs-client",[]],["cand","'$W'/cand/vbaurfs-client",[]],["base-fast","'$W'/base/vbaurfs-client",["--fast-write-only"]]]'
$SSH $CLI "for n in \$(env | sed -n 's/^\(VBAURFS_[^=]*\)=.*/\1/p'); do unset \$n; done; cd $CD && timeout -s TERM -k 60 5400 python3 -B $W/xh-v1.py '$ARMS' $SRV_IP:$PORT $CD/token $CD/work $ROUNDS $SEQ_MIB" > "$OUT/results.jsonl" 2> "$OUT/client.err"
echo "battery rc=$? $(date -u +%FT%TZ)"
$SSH $CLI "cp $CD/work/client-*.log $CD/work/metrics-*.csv $OUT/ 2>/dev/null; true"
teardown
trap - EXIT
for h in $SRV $CLI; do echo "== clean $h"; $SSH $h "pgrep -af '[v]baurfs-(server|client)|[x]h-v1'; grep -c vb-v1-$PORT /proc/mounts; ls -d /dev/shm/vb-v1-* 2>/dev/null; echo end"; done
