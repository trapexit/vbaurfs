#!/usr/bin/env bash
# Run one matched 16-byte synthetic upload/download arm from iml310.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
label=${1:?arm label required}
server_bin=${2:?server binary required}
client_bin=${3:?client binary required}
preserve=${4:?evidence directory required}
[[ $label =~ ^[a-zA-Z0-9._-]+$ ]] || { echo 'unsafe label' >&2; exit 2; }
[[ $(hostname -f) == iml310* ]] || { echo 'must run on iml310' >&2; exit 2; }
server_host=iml39.nyp-lab.ms.com
server_ip=10.253.3.139
root=/dev/shm/vbaurfs-redesign.WCJCCvJq
runtime=$root/run/c1-direct-$label
ssh_bound=$root/harness/ssh-bound
server_ssh=
remote_pid=
case $server_bin in "$root"/*) ;; *) echo 'server binary outside private root' >&2; exit 2;; esac
[[ -x $client_bin && -x $ssh_bound ]] || { echo 'missing client or SSH-bound helper' >&2; exit 2; }
[[ ! -e $runtime && ! -e $preserve ]] || { echo 'refusing to reuse an attempt or evidence directory' >&2; exit 2; }
ssh -n -T "$server_host" "test ! -e '$runtime'; test -x '$server_bin'; test -x '$ssh_bound'; mkdir -p '$runtime'; chmod 700 '$runtime'"
mkdir -p "$runtime"
chmod 700 "$runtime"

finish_server() {
  if [[ -n $remote_pid ]]; then
    ssh -n -T "$server_host" kill -TERM "$remote_pid" >/dev/null 2>&1 || true
    if [[ -n $server_ssh ]]; then
      timeout -k 2 25 tail --pid="$server_ssh" -f /dev/null || return 1
      wait "$server_ssh" || return 1
      server_ssh=
    fi
    remote_pid=
  fi
}
cleanup() {
  local rc=$?
  trap - EXIT
  set +e
  if [[ -n $remote_pid ]]; then
    ssh -n -T "$server_host" kill -TERM "$remote_pid" >/dev/null 2>&1
    sleep 1
    ssh -n -T "$server_host" kill -KILL "$remote_pid" >/dev/null 2>&1
    if ! finish_server; then rc=1; fi
  fi
  if [[ -n $server_ssh ]]; then wait "$server_ssh"; fi
  rm -f -- "$runtime/token"
  ssh -n -T "$server_host" "rm -f -- '$runtime/token'" >/dev/null 2>&1
  printf 'cleanup_complete arm=%s rc=%s\n' "$label" "$rc" > "$runtime/cleanup.txt"
  if [[ $rc -eq 0 ]]; then
    mkdir -p "$preserve" &&
      cp "$runtime/config.txt" "$runtime/client-hashes.txt" "$runtime/server-hashes.txt" \
         "$runtime/server.argv" "$runtime/server.log" "$runtime/server.pid" \
         "$runtime/client-upload-metrics.csv" "$runtime/client-download-metrics.csv" \
         "$runtime/server-metrics.csv" "$runtime/synthetic-upload.log" \
         "$runtime/synthetic-download.log" "$runtime/cleanup.txt" "$preserve/" &&
      cp "$0" "$preserve/harness.sh" &&
      (cd "$preserve" && sha256sum -- * > SHA256SUMS) &&
      printf 'PASS arm=%s evidence=%s\n' "$label" "$preserve" || rc=1
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

umask 077
python3 -c 'import secrets; print(secrets.token_hex(32))' > "$runtime/token"
chmod 600 "$runtime/token"
scp -q -o BatchMode=yes "$runtime/token" "$server_host:$runtime/token"
ssh -n -T "$server_host" chmod 600 "$runtime/token"
{
  printf 'arm=%s\nserver_bin=%s\nclient_bin=%s\n' "$label" "$server_bin" "$client_bin"
  printf 'synthetic_mib=1\nsynthetic_chunk_bytes=16\nperiodic_metrics_seconds=1\n'
  printf 'worker_and_pool_options=preserved_defaults_no_explicit_override\n'
  uname -r
} > "$runtime/config.txt"
sha256sum "$client_bin" > "$runtime/client-hashes.txt"
ssh -n -T "$server_host" sha256sum "$server_bin" > "$runtime/server-hashes.txt"
printf -v port_command '%q ' python3 -c \
  'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0)); print(s.getsockname()[1]); s.close()' "$server_ip"
port=$(ssh -n -T "$server_host" "$port_command")
[[ $port =~ ^[0-9]+$ ]] || { echo 'bad server port' >&2; exit 1; }
endpoint=$server_ip:$port
server_args=(env VBAURFS_METRICS=1 "VBAURFS_METRICS_FILE=$runtime/server-metrics.csv"
             VBAURFS_METRICS_INTERVAL_SECONDS=1 "$server_bin"
             --listen "$endpoint" --export "$root/export" --auth-token-file "$runtime/token")
printf '%q ' "${server_args[@]}" > "$runtime/server.argv"; printf '\n' >> "$runtime/server.argv"
printf -v remote_command '%q ' "$ssh_bound" --stop-timeout 20 "${server_args[@]}"
ssh -T "$server_host" "bash $remote_command" > "$runtime/server.log" 2>&1 &
server_ssh=$!
for ((attempt = 0; attempt < 150; attempt++)); do
  grep -q 'vbaurfs-server exporting' "$runtime/server.log" 2>/dev/null && break
  kill -0 "$server_ssh" 2>/dev/null || { cat "$runtime/server.log" >&2; exit 1; }
  sleep 0.1
done
grep -q 'vbaurfs-server exporting' "$runtime/server.log" || { cat "$runtime/server.log" >&2; exit 1; }
mapfile -t found < <(ssh -n -T "$server_host" ps -eo pid=,args= |
  awk -v bin="$server_bin" '$2 == bin {print $1}')
[[ ${#found[@]} -eq 1 ]] || { echo "expected one server; got ${#found[@]}" >&2; exit 1; }
candidate_pid=${found[0]}
[[ $candidate_pid =~ ^[0-9]+$ ]] || { echo 'bad server pid' >&2; exit 1; }
owner_uid=$(ssh -n -T "$server_host" id -u)
[[ $owner_uid =~ ^[0-9]+$ ]] || { echo 'bad remote uid' >&2; exit 1; }
ssh -n -T "$server_host" "awk -v uid='$owner_uid' '\$1 == \"Uid:\" { if (\$2 != uid) exit 1 }' '/proc/$candidate_pid/status'; tr '\\000' ' ' < '/proc/$candidate_pid/cmdline' | grep -F -- '$runtime/token' >/dev/null"
remote_pid=$candidate_pid
printf '%s\n' "$remote_pid" > "$runtime/server.pid"

for direction in upload download; do
  timeout -k 5 55 env VBAURFS_METRICS=1 \
    "VBAURFS_METRICS_FILE=$runtime/client-$direction-metrics.csv" \
    VBAURFS_METRICS_INTERVAL_SECONDS=1 \
    "$client_bin" --server "$endpoint" --auth-token-file "$runtime/token" \
    --benchmark "$direction" --benchmark-mib 1 --benchmark-chunk 16 \
    > "$runtime/synthetic-$direction.log" 2>&1
  cat "$runtime/synthetic-$direction.log"
done
finish_server
[[ -s $runtime/client-upload-metrics.csv && -s $runtime/client-download-metrics.csv ]]
ssh -n -T "$server_host" "test -s '$runtime/server-metrics.csv'"
scp -q -o BatchMode=yes "$server_host:$runtime/server-metrics.csv" "$runtime/server-metrics.csv"

# The EXIT trap now preserves only after cleanup and token removal complete.
