#!/usr/bin/env bash
# Two serialized raw 48-byte-request exchanges over the isolated lab endpoint.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
[[ $(hostname -f) == iml310* ]] || { echo 'must run on iml310' >&2; exit 2; }
root=/dev/shm/vbaurfs-redesign.WCJCCvJq
runtime=$root/run/raw-rtt-p02
binary=$runtime/raw-echo
preserve=${1:?evidence directory required}
probe_source=${2:?probe source required}
server_host=iml39.nyp-lab.ms.com
server_ip=10.253.3.139
ssh_bound=$root/harness/ssh-bound
[[ -x $binary && -f $probe_source && -x $ssh_bound ]] || exit 2
[[ ! -e $preserve ]] || { echo 'refusing to reuse evidence directory' >&2; exit 2; }
ssh -n -T "$server_host" "test -x '$binary' && test -x '$ssh_bound'"
server_ssh=
remote_pid=
cleanup() {
  local rc=$?
  trap - EXIT
  set +e
  if [[ -n $remote_pid ]]; then
    ssh -n -T "$server_host" kill -TERM "$remote_pid" >/dev/null 2>&1
    if [[ -n $server_ssh ]]; then
      timeout -k 2 25 tail --pid="$server_ssh" -f /dev/null || rc=1
      wait "$server_ssh" || rc=1
      server_ssh=
    fi
    remote_pid=
  fi
  if [[ -n $server_ssh ]]; then wait "$server_ssh"; fi
  printf 'cleanup arm=raw-rtt-p02 rc=%s\n' "$rc" > "$runtime/crosshost-cleanup.txt"
  if [[ $rc -eq 0 ]]; then
    mkdir -p "$preserve" &&
      cp "$runtime/crosshost-server.log" "$runtime/crosshost-32.csv" \
         "$runtime/crosshost-48.csv" "$runtime/crosshost-32.stderr" \
         "$runtime/crosshost-48.stderr" "$runtime/crosshost-cleanup.txt" \
         "$runtime/build-hashes.txt" "$runtime/server.pid" "$preserve/" &&
      cp "$probe_source" "$preserve/raw-echo-rtt.cpp" &&
      cp "$0" "$preserve/harness.sh" &&
      (cd "$preserve" && sha256sum -- * > SHA256SUMS) &&
      printf 'PASS raw-rtt-p02 evidence=%s\n' "$preserve" || rc=1
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

printf -v remote_command '%q ' "$ssh_bound" --stop-timeout 20 "$binary" server "$server_ip"
ssh -T "$server_host" "bash $remote_command" > "$runtime/crosshost-server.log" 2>&1 &
server_ssh=$!
for ((attempt = 0; attempt < 150; attempt++)); do
  grep -q raw_echo_ready "$runtime/crosshost-server.log" 2>/dev/null && break
  kill -0 "$server_ssh" 2>/dev/null || { cat "$runtime/crosshost-server.log" >&2; exit 1; }
  sleep 0.1
done
port=$(sed -n 's/raw_echo_ready port=//p' "$runtime/crosshost-server.log" | tail -n 1)
[[ $port =~ ^[0-9]+$ ]] || { cat "$runtime/crosshost-server.log" >&2; exit 1; }
mapfile -t found < <(ssh -n -T "$server_host" ps -eo pid=,args= |
  awk -v bin="$binary" '$2 == bin {print $1}')
[[ ${#found[@]} -eq 1 ]] || { echo 'raw server PID lookup failed' >&2; exit 1; }
candidate=${found[0]}
[[ $candidate =~ ^[0-9]+$ ]] || exit 1
owner_uid=$(ssh -n -T "$server_host" id -u)
ssh -n -T "$server_host" "awk -v uid='$owner_uid' '\$1 == \"Uid:\" { if (\$2 != uid) exit 1 }' '/proc/$candidate/status'; test \"\$(readlink -f '/proc/$candidate/exe')\" = '$binary'"
remote_pid=$candidate
printf '%s\n' "$remote_pid" > "$runtime/server.pid"
"$binary" client "$server_ip" "$port" 32 65536 \
  > "$runtime/crosshost-32.csv" 2> "$runtime/crosshost-32.stderr"
"$binary" client "$server_ip" "$port" 48 65536 \
  > "$runtime/crosshost-48.csv" 2> "$runtime/crosshost-48.stderr"
timeout -k 2 25 tail --pid="$server_ssh" -f /dev/null
wait "$server_ssh"
server_ssh=
grep -F 'raw_echo_complete requests=131072' "$runtime/crosshost-server.log"
remote_pid=
cat "$runtime/crosshost-32.csv"
cat "$runtime/crosshost-48.csv"
