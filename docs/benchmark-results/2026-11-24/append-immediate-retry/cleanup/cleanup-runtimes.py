#!/usr/bin/env python3
import json
import subprocess
import sys
from pathlib import Path

raw = Path(sys.argv[1]).resolve()
client_path = sys.argv[2]
records = []
for path in sorted(raw.rglob("*.execution.json")):
    with path.open("r", encoding="utf-8") as stream:
        record = json.load(stream)
    if (record["runner"].get("exit_code") != 0 or
        record["runner"].get("status") != "completed" or
        record["runner"].get("validation_error") != ""):

        raise SystemExit("refusing cleanup with an incomplete benchmark arm: %s" % path)
    records.append(record)
if len(records) != 36:
    raise SystemExit("expected exactly 36 completed arms; got %d" % len(records))

runtimes = sorted({record["runtime"] for record in records})
if len(runtimes) != 36:
    raise SystemExit("expected 36 unique runtimes")
for runtime in runtimes:
    path = Path(runtime)
    if path.parent != Path("/dev/shm") or not path.name.startswith("append-first50."):
        raise SystemExit("unsafe runtime path: %s" % runtime)
if not client_path.startswith("/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-append-first."):
    raise SystemExit("unsafe client executable scope: %s" % client_path)

script = r'''set -euo pipefail
host=$1
client_path=$2
shift 2
uid=$(/usr/bin/id -u)
for name in vbaurfs-client vbaurfs-server; do
  for pid in $(pgrep -u "$uid" -x "$name" || true); do
    exe=$(readlink "/proc/$pid/exe" || true)
    case "$exe" in
      "$client_path"|"$client_path (deleted)"|/dev/shm/append-first50.*)
        printf 'REFUSING_LIVE_OWNED_PROCESS host=%s pid=%s exe=%s\n' "$host" "$pid" "$exe" >&2
        exit 1
        ;;
    esac
  done
done
removed=0
for runtime in "$@"; do
  for suffix in .client .server; do
    base=$runtime$suffix
    if [ -e "$base" ] || [ -L "$base" ]; then
      if [ -L "$base" ]; then
        printf 'REFUSING_SYMLINK_RUNTIME=%s\n' "$base" >&2
        exit 1
      fi
      if [ "$(stat -c %u "$base")" != "$uid" ]; then
        printf 'REFUSING_FOREIGN_RUNTIME=%s\n' "$base" >&2
        exit 1
      fi
    fi
    if [ "$suffix" = .client ]; then
      for side in a b; do
        mountpoint_path="$base/mounts-shared/mount-$side"
        if findmnt -rn -o TARGET | grep -Fxq "$mountpoint_path"; then
          timeout 45 fusermount3 -u "$mountpoint_path"
          printf 'UNMOUNTED_OWNED_MOUNT=%s\n' "$mountpoint_path"
        fi
      done
    fi
    if [ -d "$base" ]; then
      rm -rf -- "$base"
      removed=$((removed + 1))
    fi
  done
  if [ -L "$runtime" ]; then
    printf 'REFUSING_SYMLINK_RUNTIME=%s\n' "$runtime" >&2
    exit 1
  fi
  if [ -d "$runtime" ]; then
    if [ "$(stat -c %u "$runtime")" != "$uid" ]; then
      printf 'REFUSING_FOREIGN_RUNTIME=%s\n' "$runtime" >&2
      exit 1
    fi
    rm -rf -- "$runtime"
    removed=$((removed + 1))
  fi
done
for name in vbaurfs-client vbaurfs-server; do
  for pid in $(pgrep -u "$uid" -x "$name" || true); do
    exe=$(readlink "/proc/$pid/exe" || true)
    case "$exe" in
      "$client_path"|"$client_path (deleted)"|/dev/shm/append-first50.*)
        printf 'OWNED_PROCESS_REMAINS host=%s pid=%s exe=%s\n' "$host" "$pid" "$exe" >&2
        exit 1
        ;;
    esac
  done
done
printf 'RUNTIME_CLEANUP_COMPLETE host=%s runtimes_checked=%s directories_removed=%s\n' \
  "$host" "$#" "$removed"
'''

for host in ("iml310.nyp-lab.ms.com", "iml39.nyp-lab.ms.com"):
    subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", host, "/bin/bash", "-s", "--",
         host, client_path, *runtimes],
        input=script, text=True, check=True)
