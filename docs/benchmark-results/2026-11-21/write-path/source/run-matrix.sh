#!/usr/bin/env bash
# On-host, no-stdin benchmark driver. Arguments are private-root and label.
set -euo pipefail
r="${1:?private root required}"
label="${2:?label required}"
[[ $r == /dev/shm/vbaurfs-sshfs-opt.* ]]
[[ $label =~ ^[a-zA-Z0-9._-]+$ ]]
cd "$r"
while IFS='=' read -r name _; do
  case "$name" in VBAURFS_*|VB_*) unset "$name" ;; esac
done < <(env)
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export LC_ALL=C
export VB_SESSION_ROOT="$r"
export VB_LABEL="$label"
export VB_MODE=full
export VB_METRICS=0
export VB_SERVER_BIN="$r/base/build/vbaurfs-server"
export VB_CLIENT_BIN="$r/base/build/vbaurfs-client"
export VB_SSHFS_BIN="$r/toolroot/usr/bin/sshfs"
export SSH373_BIN="$r/toolroot/ssh373/usr/bin/sshfs"
export VBAURFS_META_FILES=2000
export VBAURFS_META_DIRS=40
actual=$(sha256sum worktree-source.tar.gz | awk '{print $1}')
test "$actual" = 0a692ec59367c93846a69410c61d0881f7d66408ba6dcb8871f0fdf01623fae7
printf 'MATRIX_BEGIN label=%s source=%s mode=%s\n' "$label" "$actual" "$VB_MODE"
sha256sum "$VB_SERVER_BIN" "$VB_CLIENT_BIN" "$VB_SSHFS_BIN" "$SSH373_BIN"
for binary in "$VB_SERVER_BIN" "$VB_CLIENT_BIN" "$VB_SSHFS_BIN" "$SSH373_BIN" "$r/harness/mount-and-bench.sh"; do
  test -f "$binary"
done
if ps -C vbaurfs-client -o args= | awk -v prefix="$VB_CLIENT_BIN" '$1 == prefix {found=1} END {exit !found}'; then
  printf 'REFUSING_OVERLAP owned client already running\n' >&2
  exit 17
fi
if ssh -T -o BatchMode=yes iml39.nyp-lab.ms.com "ps -C vbaurfs-server -o args= | awk -v prefix='$VB_SERVER_BIN' '\$1 == prefix {found=1} END {exit !found}'" </dev/null; then
  printf 'REFUSING_OVERLAP owned server already running\n' >&2
  exit 18
fi
if awk -v prefix="$r/mnt/" 'index($0, prefix) {found=1} END {exit !found}' /proc/self/mountinfo; then
  printf 'REFUSING_OVERLAP owned mount already present\n' >&2
  exit 19
fi
stat -f -c 'client_fast_type=%T' /dev/shm
ssh -T -o BatchMode=yes iml39.nyp-lab.ms.com "stat -f -c 'server_fast_type=%T' /dev/shm" </dev/null
printf 'DRIVER_FILE=%s\n' "$0"
printf 'BASH_PID=%s\n' "$$"
timeout -k 10 3300 bash "$r/harness/mount-and-bench.sh" </dev/null
printf 'MATRIX_COMPLETE label=%s\n' "$label"
