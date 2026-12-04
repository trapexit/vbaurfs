#!/usr/bin/env bash
# CT-047: non-idempotent fh ops (write/truncate/fallocate) must survive a
# server restart through an open fd via EBADF reopen-retry. The probe
# primes an fd, SIGKILLs the server, restarts it, then exercises the op
# through the SAME fd and compares content via the mount AND the export.
set -euo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
if ! command -v python3 > /dev/null 2>&1; then
  echo "SKIP: python3 unavailable" >&2
  exit 77
fi
if ! command -v fusermount3 > /dev/null 2>&1 && ! command -v fusermount > /dev/null 2>&1; then
  echo "SKIP: fusermount unavailable" >&2
  exit 77
fi

export_dir="$(mktemp -d /tmp/vbaurfs-fher.XXXXXX)/export"
mkdir -p "$export_dir"
cleanup() { rm -rf "$(dirname "$export_dir")" "$export_dir.mnt" 2>/dev/null || true; }
trap cleanup EXIT

python3 "$(dirname "$0")/ct047-fh-retry.py" "$SERVER" "$CLIENT" write "$export_dir"
python3 "$(dirname "$0")/ct047-fh-retry.py" "$SERVER" "$CLIENT" truncate "$export_dir"
python3 "$(dirname "$0")/ct047-fh-retry.py" "$SERVER" "$CLIENT" reopen-fail "$export_dir"
echo "PASS: fh-ebadf-retry legs (write, truncate)"
