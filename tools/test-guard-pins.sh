#!/usr/bin/env bash
# CT-036 / PR-157: wire-level pins for the security guards.
#   1. mknod strips S_ISUID/S_ISGID from the on-disk mode
#   2. chmod strips them likewise
#   3. setxattr/getxattr reject security.* (and trusted.*) with EPERM
#   4. user.* xattrs work end to end (positive control)
# Every RPC status is asserted; a guard-stripped build fails check 1/2
# (mutant-verified; see the CT-036 resolution).
set -euo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
if ! command -v python3 > /dev/null 2>&1; then
  echo "SKIP: python3 unavailable" >&2
  exit 77
fi

export_dir="$(mktemp -d /tmp/vbaurfs-gp.XXXXXX)/export"
mkdir -p "$export_dir"
cleanup() { rm -rf "$(dirname "$export_dir")"; }
trap cleanup EXIT

exec python3 "$(dirname "$0")/ct036-guard-pins.py" "$SERVER" "$export_dir"
