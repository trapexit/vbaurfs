#!/usr/bin/env bash
# Private raw-wire probe harness; runs on the local dev host.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
BASE=$(cat "${TMPDIR}/vbaurfs-current-perf-next.session")
R=$(cat "$BASE/remote-root")
HOST=iml39.nyp-lab.ms.com
OUT=$BASE/evidence/publication
mkdir -p "$OUT"
case $R in /dev/shm/vbaurfs-opt-[A-Za-z0-9]*) ;; *) exit 2 ;; esac
umask 077
TOKEN=$OUT/auth-token
python3 -c 'import secrets,sys; path=sys.argv[1]; import os; fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600); os.write(fd,secrets.token_hex(32).encode()+b"\n"); os.close(fd)' "$TOKEN"
chmod 600 "$TOKEN"
server_ssh=
remote_pid=
server_bin=
cleanup() {
  rc=$?
  if [[ -n $server_bin ]]; then
    if [[ ! $remote_pid =~ ^[1-9][0-9]*$ ]]; then
      remote_pid=$(ssh -n -T -o BatchMode=yes "$HOST" "ps -u \"\$(id -u)\" -o pid=,args= | awk -v bin='$server_bin' -v export='$R/live/publication-probe/export' '\$1 ~ /^[0-9]+\$/ && index(\$0, bin \" \") && index(\$0, export \" \") {print \$1; exit}'" </dev/null 2>/dev/null) || remote_pid=
    fi
  fi
  if [[ $remote_pid =~ ^[1-9][0-9]*$ ]]; then
    actual=$(ssh -n -T -o BatchMode=yes "$HOST" "readlink '/proc/$remote_pid/exe' 2>/dev/null || :" </dev/null) || actual=
    if [[ $actual == "$server_bin" ]]; then
      ssh -n -T -o BatchMode=yes "$HOST" "kill -INT '$remote_pid' 2>/dev/null || :" </dev/null || :
    fi
  fi
  if [[ $server_ssh =~ ^[1-9][0-9]*$ ]]; then
    for unused in $(seq 1 50); do
      kill -0 "$server_ssh" 2>/dev/null || break
      sleep 0.1
    done
    kill "$server_ssh" 2>/dev/null || :
    wait "$server_ssh" 2>/dev/null || :
  fi
  if [[ -n $R ]]; then
    ssh -n -T -o BatchMode=yes "$HOST" "rm -rf -- '$R/live/publication-probe'" </dev/null || :
    ssh -n -T -o BatchMode=yes iml310.nyp-lab.ms.com "rm -f -- '$R/response-publication-probe.py' '$R/publication-probe-token'" </dev/null || :
  fi
  rm -f -- "$TOKEN"
  exit "$rc"
}
trap cleanup EXIT
for kind in late early; do
  remote_pid=
  server_bin=$R/probe-$kind/build/vbaurfs-server
  ssh -n -T -o BatchMode=yes "$HOST" "sha256sum '$server_bin'; test -x '$server_bin'" </dev/null > "$OUT/$kind-binary.txt"
  echo "=== $kind ==="
  cmd="ssh -n -T -o BatchMode=yes '$HOST' \"python3 -u '$BASE/response-publication-probe.py'\""
  : # The helper is staged below, so no absolute NFS path is needed remotely.
  server_ip=$(ssh -n -T -o BatchMode=yes "$HOST" "getent ahostsv4 '$HOST' | awk 'NR == 1 {print \$1}'" </dev/null)
  [[ $server_ip =~ ^[0-9.]+$ ]]
  ssh -n -T -o BatchMode=yes "$HOST" "mkdir -p '$R/live/publication-probe/export'; chmod 700 '$R/live/publication-probe'; rm -f '$R/live/publication-probe/token'" </dev/null
  scp -q -o BatchMode=yes "$TOKEN" "$HOST:$R/live/publication-probe/token"
  ssh -n -T -o BatchMode=yes "$HOST" "chmod 600 '$R/live/publication-probe/token'" </dev/null
  port=$(ssh -n -T -o BatchMode=yes "$HOST" "python3 -c 'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()' '$server_ip'" </dev/null)
  [[ $port =~ ^[1-9][0-9]*$ ]]
  printf '%s %s\n' "$server_ip" "$port" > "$OUT/$kind-endpoint.txt"
  ssh -T -o BatchMode=yes "$HOST" "'$server_bin' --listen '$server_ip:$port' --export '$R/live/publication-probe/export' --auth-token-file '$R/live/publication-probe/token' --workers 4" > "$OUT/$kind-server.log" 2>&1 &
  server_ssh=$!
  for unused in $(seq 1 150); do
    grep -q 'vbaurfs-server exporting' "$OUT/$kind-server.log" && break
    kill -0 "$server_ssh" 2>/dev/null || break
    sleep 0.1
  done
  if ! grep -q 'vbaurfs-server exporting' "$OUT/$kind-server.log"; then
    cat "$OUT/$kind-server.log" >&2
    exit 1
  fi
  mapfile -t pids < <(ssh -n -T -o BatchMode=yes "$HOST" "ps -u \"\$(id -u)\" -o pid=,args= | awk -v bin='$server_bin' '\$2 == bin {print \$1}'" </dev/null)
  [[ ${#pids[@]} == 1 && ${pids[0]} =~ ^[1-9][0-9]*$ ]]
  remote_pid=${pids[0]}
  scp -q -o BatchMode=yes "$BASE/response-publication-probe.py" "iml310.nyp-lab.ms.com:$R/response-publication-probe.py"
  scp -q -o BatchMode=yes "$TOKEN" "iml310.nyp-lab.ms.com:$R/publication-probe-token"
  ssh -n -T -o BatchMode=yes iml310.nyp-lab.ms.com "chmod 600 '$R/publication-probe-token'" </dev/null
  ssh -n -T -o BatchMode=yes iml310.nyp-lab.ms.com "python3 -u '$R/response-publication-probe.py' '$server_ip' '$port' '$R/publication-probe-token' '$kind'" </dev/null > "$OUT/$kind-probe.log" 2>&1
  cat "$OUT/$kind-probe.log"
  ssh -n -T -o BatchMode=yes iml310.nyp-lab.ms.com "rm -f -- '$R/response-publication-probe.py'" </dev/null
  [[ $remote_pid =~ ^[1-9][0-9]*$ ]]
  actual=$(ssh -n -T -o BatchMode=yes "$HOST" "readlink '/proc/$remote_pid/exe'" </dev/null)
  [[ $actual == "$server_bin" ]]
  ssh -n -T -o BatchMode=yes "$HOST" "kill -INT '$remote_pid'" </dev/null
  wait "$server_ssh"
  server_ssh=
  remote_pid=
done
printf 'PUBLICATION_PROBE_PASS\n'
