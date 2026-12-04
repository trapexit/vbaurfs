#!/usr/bin/env bash
# Remove only resources created under this experiment's unique private root.
set -u
r=/dev/shm/vbaurfs-improve.bFKr9R
status=0

pids() {
  local host=$1 kind=$2
  ssh -T -o BatchMode=yes -o ConnectTimeout=5 "$host" "ROOT='$r' KIND='$kind' bash -s" <<'REMOTE'
ps -eo pid=,comm=,args= | awk -v root="${ROOT}/" -v kind="${KIND}" '
  ((kind == "clients" && $2 == "vbaurfs-client") ||
   (kind == "server" && $2 == "vbaurfs-server") ||
   (kind == "aux" && $2 ~ /^(ssh|sshfs|fio|python.*)$/) ||
   (kind == "all" && $2 ~ /^(vbaurfs-(client|server)|ssh|sshfs|fio|python.*)$/)) &&
  index($0, root) > 0 {print $1}'
REMOTE
}

mounts() {
  local host=$1
  ssh -T -o BatchMode=yes -o ConnectTimeout=5 "$host" "ROOT='$r' bash -s" <<'REMOTE'
awk -v root="${ROOT}/mnt/" 'index($5,root) == 1 {print $5}' /proc/self/mountinfo
REMOTE
}

signal_pids() {
  local host=$1 signal=$2 ids=$3 pid rc
  [[ -n $ids ]] || return 0
  for pid in $ids; do
    if [[ ! $pid =~ ^[0-9]+$ ]]; then
      printf 'INVALID_PID host=%s text=%q\n' "$host" "$pid"
      status=1
      continue
    fi
    ssh -T -o BatchMode=yes "$host" "kill -'$signal' '$pid'"
    rc=$?
    printf 'SIGNAL host=%s pid=%s signal=%s rc=%s\n' "$host" "$pid" "$signal" "$rc"
  done
}

for host in iml310.nyp-lab.ms.com iml39.nyp-lab.ms.com; do
  printf 'CLEANUP_BEGIN %s\n' "$host"
  before=$(pids "$host" all) || status=1
  printf 'OWNED_PROCESSES_BEFORE %s\n%s\n' "$host" "${before:-<none>}"
  if [[ $host == iml310.nyp-lab.ms.com ]]; then
    initial_mounts=$(mounts "$host") || status=1
    mapfile -t points <<< "$initial_mounts"
    printf 'MOUNTS_BEFORE %s\n%s\n' "$host" "$(printf '%s\n' "${points[@]}")"
    for point in "${points[@]}"; do
      [[ -n $point ]] || continue
      ssh -T -o BatchMode=yes "$host" "fusermount3 -u '$point'" || status=1
    done
    signal_pids "$host" TERM "$(pids "$host" clients)"
    remaining_mounts=$(mounts "$host") || status=1
    mapfile -t points <<< "$remaining_mounts"
    for point in "${points[@]}"; do
      [[ -n $point ]] || continue
      ssh -T -o BatchMode=yes "$host" "fusermount3 -u '$point'" || status=1
    done
  else
    signal_pids "$host" TERM "$(pids "$host" server)"
  fi
  # Stop only this private root's orphaned transport/probe jobs, if any remain.
  signal_pids "$host" TERM "$(pids "$host" aux)"
  still=$(pids "$host" all) || status=1
  if [[ -n $still ]]; then
    printf 'TERMINATION_PENDING %s pids=%s\n' "$host" "${still//$'\n'/,}"
    signal_pids "$host" KILL "$still"
  fi
  now=$(pids "$host" all) || status=1
  if [[ -n $now ]]; then
    printf 'OWNED_PROCESSES_REMAIN %s pids=%s\n' "$host" "${now//$'\n'/,}"
    status=1
  fi
  left_mounts=$(mounts "$host") || status=1
  mapfile -t points <<< "$left_mounts"
  for point in "${points[@]}"; do
    [[ -n $point ]] || continue
    ssh -T -o BatchMode=yes "$host" "fusermount3 -uz '$point'" || status=1
  done
  final_mounts=$(mounts "$host") || status=1
  if [[ -n $final_mounts ]]; then
    printf 'MOUNTS_REMAIN %s\n%s\n' "$host" "$final_mounts"
    status=1
  fi
  ssh -T -o BatchMode=yes "$host" \
    "if [[ -L '$r' ]]; then printf 'UNEXPECTED_ROOT_SYMLINK\n' >&2; exit 2; fi; if [[ -e '$r' ]]; then rm -rf --one-file-system -- '$r'; fi; test ! -e '$r'" || status=1
  printf 'OWNED_ROOT_ABSENT %s\n' "$host"
done

if [[ $status -eq 0 ]]; then
  printf 'LAB_CLEANUP_OK both_hosts_owned_root_absent\n'
else
  printf 'LAB_CLEANUP_INCOMPLETE status=%s\n' "$status" >&2
fi
exit "$status"
