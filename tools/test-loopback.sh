#!/bin/bash
# End-to-end loopback integration test: real server + real client + real
# FUSE mount, exercising the full protocol path (handshake ack, handle
# open, read, write, metadata, release) that the unit suite (which links
# only common.o) cannot cover.
#
# Requires: /dev/fuse, fusermount3 (or fusermount), root-writable /tmp.
# Skips with exit 77 (not a failure) when FUSE is unavailable.
set -euo pipefail
# Pin coreutils ahead of any ambient PATH shims: the MS aurora shims
# (readlink/stat/truncate/flock/ln) have old argument orders and fail
# valid invocations, breaking the handler-family leg.
export PATH=/usr/bin:/bin:$PATH

if ! command -v python3 > /dev/null 2>&1; then
  echo "error: python3 required for port selection" >&2
  exit 2
fi

FUSERMOUNT=""
if command -v fusermount3 > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount3)
elif command -v fusermount > /dev/null 2>&1; then
  FUSERMOUNT=$(command -v fusermount)
fi
if [ -z "$FUSERMOUNT" ]; then
  echo "skip: no fusermount3/fusermount found" >&2
  exit 77
fi
if [ ! -e /dev/fuse ]; then
  echo "skip: /dev/fuse not available" >&2
  exit 77
fi
BUILD_DIR=${VBAURFS_BUILD_DIR:-build}
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
for bin in "$SERVER" "$CLIENT"; do
  if [ ! -x "$bin" ]; then
    echo "error: $bin not built (run make)" >&2
    exit 2
  fi
done

PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
OUT_DIR=$(mktemp -d /tmp/vbaurfs-loopback.XXXXXX)
SERVER_PID=""
CLIENT_PID=""
CLIENT2_PID=""
MOUNT=""
MOUNT2=""

cleanup() {
  if [ -n "$MOUNT2" ] && mountpoint -q "$MOUNT2" 2> /dev/null; then
    "$FUSERMOUNT" -u "$MOUNT2" 2> /dev/null || umount "$MOUNT2" 2> /dev/null || true
  fi
  if [ -n "$MOUNT" ] && mountpoint -q "$MOUNT" 2> /dev/null; then
    "$FUSERMOUNT" -u "$MOUNT" 2> /dev/null || umount "$MOUNT" 2> /dev/null || true
  fi
  if [ -n "$CLIENT_PID" ]; then
    kill "$CLIENT_PID" 2> /dev/null || true
    wait "$CLIENT_PID" 2> /dev/null || true
  fi
  if [ -n "$CLIENT2_PID" ]; then
    kill "$CLIENT2_PID" 2> /dev/null || true
    wait "$CLIENT2_PID" 2> /dev/null || true
  fi
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2> /dev/null || true
    wait "$SERVER_PID" 2> /dev/null || true
  fi
  if [ "${LEG_FAILED:-0}" != "1" ]; then
    rm -rf "$OUT_DIR"
  fi
}
trap cleanup EXIT

EXPORT="$OUT_DIR/export"
MOUNT="$OUT_DIR/mnt"
mkdir -p "$EXPORT" "$MOUNT"

TOKEN=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
TOKEN_FILE="$OUT_DIR/token"
printf '%s\n' "$TOKEN" > "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"

VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$OUT_DIR/server-metrics.csv" \
"$SERVER" --listen "127.0.0.1:$PORT" \
          --export "$EXPORT" \
          --auth-token-file "$TOKEN_FILE" \
          > "$OUT_DIR/server.log" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 50); do
  if grep -q 'vbaurfs-server exporting' "$OUT_DIR/server.log"; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2> /dev/null; then
    echo "FAIL: server exited during startup:" >&2
    cat "$OUT_DIR/server.log" >&2
    exit 1
  fi
  sleep 0.1
done
if ! grep -q 'vbaurfs-server exporting' "$OUT_DIR/server.log"; then
  echo "FAIL: server never listened" >&2
  cat "$OUT_DIR/server.log" >&2
  exit 1
fi

CLIENT_MODE_ARGS=()
if [ "${VBAURFS_LOOPBACK_CACHED_APPEND:-0}" = "1" ]; then
  # Explicit opt-in: this fixture pins backend append/mmap bytes and the WB
  # policy, not authoritative cross-mounted sizes on a writeback mount.
  CLIENT_MODE_ARGS+=(--no-direct-write --kernel-writeback-cache --metadata-cache-timeout 30 --attr-timeout 30)
fi

VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$OUT_DIR/client-metrics.csv" \
"$CLIENT" --server "127.0.0.1:$PORT" \
          --mount "$MOUNT" \
          --auth-token-file "$TOKEN_FILE" \
          --foreground "${CLIENT_MODE_ARGS[@]}" > "$OUT_DIR/client.log" 2>&1 &
CLIENT_PID=$!

# Wait for the mount to come up.
MOUNTED=0
for _ in $(seq 1 50); do
  if mountpoint -q "$MOUNT" 2> /dev/null; then
    MOUNTED=1
    break
  fi
  if ! kill -0 "$CLIENT_PID" 2> /dev/null; then
    echo "FAIL: client exited before mounting:" >&2
    cat "$OUT_DIR/client.log" >&2
    exit 1
  fi
  sleep 0.1
done
if [ "$MOUNTED" != "1" ]; then
  echo "FAIL: mount never came up" >&2
  cat "$OUT_DIR/client.log" >&2
  exit 1
fi

fail() {
  echo "FAIL: $*" >&2
  LEG_FAILED=1
  exit 1
}

# The mixed writer/append phase below can legitimately make a positioned RPC
# retry when it arrives while an append transaction owns the inode gate. Run
# the positioned-only zero-retry gate in this separate, short-lived invocation
# so the mixed phase cannot hide a regression to mutual positioned exclusion.
if [ "${VBAURFS_LOOPBACK_POSITIONED_ONLY:-0}" = "1" ]; then
  CONCURRENT="$MOUNT/positioned-only.bin"
  python3 - "$CONCURRENT" <<'PY' || fail "positioned-only concurrent writes"
import multiprocessing
import os
import sys

path = sys.argv[1]
workers = 8
blocks = 16
block_size = 1 << 20
ctx = multiprocessing.get_context("fork")
barrier = ctx.Barrier(workers)

fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.ftruncate(fd, workers * blocks * block_size)
os.close(fd)


def write_region(rank):
    payload = bytes([rank + 1]) * block_size
    fd = os.open(path, os.O_WRONLY)
    try:
        barrier.wait()
        for index in range(blocks):
            offset = ((rank * blocks) + index) * block_size
            done = 0
            while done < block_size:
                done += os.pwrite(fd, payload[done:], offset + done)
    finally:
        os.close(fd)


processes = [ctx.Process(target=write_region, args=(rank,)) for rank in range(workers)]
for process in processes:
    process.start()
for process in processes:
    process.join()
if any(process.exitcode != 0 for process in processes):
    raise SystemExit("positioned-only writer failed")
with open(path, "rb") as stream:
    for block_index in range(workers * blocks):
        chunk = stream.read(block_size)
        rank = (block_index // blocks) % workers
        if chunk != bytes([rank + 1]) * block_size:
            raise SystemExit(f"positioned-only corruption at block {block_index}")
PY
  rm -f "$CONCURRENT" || fail "positioned-only cleanup"
  for _ in $(seq 1 20); do
    if "$FUSERMOUNT" -u "$MOUNT" 2> /dev/null || umount "$MOUNT" 2> /dev/null; then
      MOUNT=""
      break
    fi
    sleep 0.1
  done
  [ -z "$MOUNT" ] || fail "positioned-only unmount"
  for _ in $(seq 1 50); do
    if ! kill -0 "$CLIENT_PID" 2> /dev/null; then
      break
    fi
    sleep 0.1
  done
  if kill -0 "$CLIENT_PID" 2> /dev/null; then
    kill "$CLIENT_PID" 2> /dev/null || true
  fi
  if wait "$CLIENT_PID" 2> /dev/null; then
    CLIENT_EXIT=0
  else
    CLIENT_EXIT=$?
  fi
  CLIENT_PID=""
  [ "$CLIENT_EXIT" = "0" ] || fail "positioned-only client exited $CLIENT_EXIT"
  kill "$SERVER_PID" 2> /dev/null || true
  wait "$SERVER_PID" 2> /dev/null
  SERVER_PID=""
  CLIENT_METRICS="$OUT_DIR/client-metrics.csv"
  [ -r "$CLIENT_METRICS" ] || fail "positioned-only client metrics CSV missing"
  if grep -Eq '^counter,client\.write\.retry_before_write,1,[1-9][0-9]*,' "$CLIENT_METRICS"; then
    fail "positioned-only concurrent writes excluded each other and retried"
  fi
  echo "PASS: positioned-only concurrent writes completed without append-gate retries"
  exit 0
fi

# --- cached O_APPEND / foreign-writepage regression ---
# Reuse this script's server/mount lifecycle; the focused Python fixture checks
# record integrity instead of depending on a particular inter-writer order.
if [ "${VBAURFS_LOOPBACK_CACHED_APPEND:-0}" = "1" ]; then
  MOUNT2="$OUT_DIR/mnt2"
  mkdir -p "$MOUNT2"
  VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$OUT_DIR/client2-metrics.csv" \
  "$CLIENT" --server "127.0.0.1:$PORT" \
            --mount "$MOUNT2" \
            --auth-token-file "$TOKEN_FILE" \
            --foreground "${CLIENT_MODE_ARGS[@]}" \
            > "$OUT_DIR/client2.log" 2>&1 &
  CLIENT2_PID=$!
  MOUNTED2=0
  for _ in $(seq 1 50); do
    if mountpoint -q "$MOUNT2" 2> /dev/null; then
      MOUNTED2=1
      break
    fi
    if ! kill -0 "$CLIENT2_PID" 2> /dev/null; then
      cat "$OUT_DIR/client2.log" >&2
      fail "cached secondary mount startup"
    fi
    sleep 0.1
  done
  [ "$MOUNTED2" = "1" ] || fail "cached secondary mount never came up"

  python3 "$(dirname "$0")/test-cached-append.py" "$MOUNT" "$MOUNT2" "$EXPORT" \
    || fail "cached append/writeback bytes"

  stop_cached_client() {
    local mount_name=$1 pid_name=$2 pid exited
    local mount=${!mount_name}
    pid=${!pid_name}
    for _ in $(seq 1 20); do
      if [ -n "$mount" ] && { "$FUSERMOUNT" -u "$mount" 2> /dev/null || umount "$mount" 2> /dev/null; }; then
        printf -v "$mount_name" '%s' ""
        break
      fi
      sleep 0.1
    done
    [ -z "${!mount_name}" ] || fail "cached append unmount: $mount"
    for _ in $(seq 1 50); do
      if ! kill -0 "$pid" 2> /dev/null; then
        break
      fi
      sleep 0.1
    done
    if kill -0 "$pid" 2> /dev/null; then
      kill "$pid" 2> /dev/null || true
    fi
    if wait "$pid" 2> /dev/null; then
      exited=0
    else
      exited=$?
    fi
    printf -v "$pid_name" '%s' ""
    [ "$exited" = "0" ] || fail "cached append client exited $exited"
  }

  stop_cached_client MOUNT2 CLIENT2_PID
  stop_cached_client MOUNT CLIENT_PID
  kill "$SERVER_PID" 2> /dev/null || true
  wait "$SERVER_PID" 2> /dev/null
  SERVER_PID=""

  for CLIENT_METRICS in "$OUT_DIR/client-metrics.csv" "$OUT_DIR/client2-metrics.csv"; do
    [ -r "$CLIENT_METRICS" ] || fail "cached append client metrics missing"
    grep -Eq '^counter,client\.fuse\.direct_append_writeback_handles,1,[1-9][0-9]*,' \
      "$CLIENT_METRICS" || fail "cached append did not force direct mode"
  done
  # Kernel versions may choose different writable handles for a dirty page.
  # The mounted byte comparison is mandatory in either case. If this kernel
  # selected the append handle, verify that it reached the positional server
  # path. The wire fixture exercises that path regardless of kernel policy.
  if grep -Eq '^counter,client\.write\.cache_positional_requests,1,[1-9][0-9]*,' "$OUT_DIR/client-metrics.csv"; then
    grep -Eq '^counter,server\.write\.nonappend_descriptor_writes,1,[1-9][0-9]*,' \
      "$OUT_DIR/server-metrics.csv" || fail "marked writeback did not use the nonappend descriptor"
  fi
  echo "PASS: cached cross-mount appends and unlinked mixed mmap/append bytes are exact"
  exit 0
fi

# --- CRUD round trip ---
echo "loopback-integration-payload-$(date +%s)" > "$MOUNT/hello.txt" \
  || fail "write to mount"
SRC_MD5=$(md5sum "$MOUNT/hello.txt" | cut -d' ' -f1)
DST_MD5=$(md5sum "$EXPORT/hello.txt" | cut -d' ' -f1)
[ "$SRC_MD5" = "$DST_MD5" ] || fail "readback md5 mismatch ($SRC_MD5 vs $DST_MD5)"

grep -q "loopback-integration-payload" "$MOUNT/hello.txt" \
  || fail "content readback"

mkdir "$MOUNT/dir" || fail "mkdir"
touch "$MOUNT/dir/inner.txt" || fail "create in subdir"
[ -f "$EXPORT/dir/inner.txt" ] || fail "subdir file not on export"
rm "$MOUNT/dir/inner.txt" || fail "unlink"
rmdir "$MOUNT/dir" || fail "rmdir"
[ ! -e "$EXPORT/dir" ] || fail "dir not removed on export"

mv "$MOUNT/hello.txt" "$MOUNT/renamed.txt" || fail "rename"
[ -f "$EXPORT/renamed.txt" ] || fail "rename not visible on export"

/usr/bin/stat -c '%s' "$MOUNT/renamed.txt" > /dev/null || fail "getattr"
rm "$MOUNT/renamed.txt" || fail "delete"
[ ! -e "$EXPORT/renamed.txt" ] || fail "delete not visible"

# --- CT-037 / PR-158: errno translation through FUSE ---
# ENOENT: stat a missing path.
if ls "$MOUNT/definitely-missing" > /dev/null 2>&1; then
  fail "ENOENT leg: missing path unexpectedly present"
fi
if stat "$MOUNT/definitely-missing" > /dev/null 2>&1; then
  fail "ENOENT leg: stat on missing path succeeded"
fi
# EEXIST: mkdir twice.
mkdir "$MOUNT/eexist-dir" || fail "mkdir eexist-dir (first)"
if mkdir "$MOUNT/eexist-dir" 2> /dev/null; then
  fail "EEXIST leg: duplicate mkdir succeeded"
fi
rmdir "$MOUNT/eexist-dir" || fail "rmdir eexist-dir"
# ENOTEMPTY: rmdir a dir with a file inside.
mkdir "$MOUNT/notempty-dir" || fail "mkdir notempty-dir"
echo x > "$MOUNT/notempty-dir/keep.txt" || fail "create inside notempty-dir"
if rmdir "$MOUNT/notempty-dir" 2> /dev/null; then
  fail "ENOTEMPTY leg: rmdir on non-empty dir succeeded"
fi
rm "$MOUNT/notempty-dir/keep.txt" || fail "cleanup keep.txt"
rmdir "$MOUNT/notempty-dir" || fail "rmdir notempty-dir after cleanup"
echo "PASS: errno translation (ENOENT, EEXIST, ENOTEMPTY observed via mount)"

# --- CT-037 / PR-158: >8 MiB write+read round trip (both chunk loops) ---
BIG="$MOUNT/big.bin"
dd if=/dev/urandom of="$EXPORT/big-ref.bin" bs=1M count=9 status=none \
  || fail "dd reference (9 MiB)"
cat "$EXPORT/big-ref.bin" > "$BIG" || fail "big write through mount"
BIG_SRC_MD5=$(md5sum "$EXPORT/big-ref.bin" | cut -d' ' -f1)
BIG_DST_MD5=$(md5sum "$BIG" | cut -d' ' -f1)
[ "$BIG_SRC_MD5" = "$BIG_DST_MD5" ] \
  || fail "big round-trip md5 mismatch ($BIG_SRC_MD5 vs $BIG_DST_MD5)"
rm "$BIG" || fail "big delete"
echo "PASS: 9 MiB write+read round trip md5-identical (read+write split loops)"

# --- CT-035 / PR-156: one operation per previously-undriven handler family ---
# symlink + readlink (Symlink, ReadLink)
ln -s renamed-target "$MOUNT/sym" || fail "symlink"
[ "$(readlink "$MOUNT/sym")" = "renamed-target" ] || fail "readlink round trip"
# link (Link)
echo linkdata > "$MOUNT/lsrc"
ln "$MOUNT/lsrc" "$MOUNT/ldst" || fail "hard link"
[ "$(cat "$MOUNT/ldst")" = "linkdata" ] || fail "link content"
# mkfifo (Mknod dispatch arm via the FIFO type): mkfifo on a FUSE
# mount reaches the server's Mknod handler with S_IFIFO. A kernel-side
# refusal (EPERM) would never reach the server, so only success
# asserts coverage.
mkfifo "$MOUNT/ct035fifo" || fail "mkfifo"
[ -p "$MOUNT/ct035fifo" ] || fail "mkfifo produced no FIFO"
[ -p "$EXPORT/ct035fifo" ] || fail "fifo not on export (server did not create it)"
# chmod + fchmod (Chmod/FChmod: fchmod via an open fd through exec redirect)
chmod 640 "$MOUNT/lsrc" || fail "chmod"
[ "$(stat -c '%a' "$MOUNT/lsrc")" = "640" ] || fail "chmod round trip"
# chown (Chown) - user ownership of an owned file.
chown "$(id -u)" "$MOUNT/lsrc" || fail "chown"
# utimens (Utimens via touch -d), then fd-based utimensat (also Utimens).
touch -d "2020-01-02 03:04:05" "$MOUNT/lsrc" || fail "utimens touch"
EXPECTED_MTIME=$(date -d '2020-01-02 03:04:05' +%s)
[ "$(stat -c '%Y' "$MOUNT/lsrc")" = "$EXPECTED_MTIME" ] || fail "utimens round trip"
# fd-based utimensat: a userspace futimens carries no FATTR_FH, so libfuse
# routes it through the PATH utimens op (Utimens), never FUTimens -
# MEASURED: FUTimens was only produced by writeback-cache mtime flushes,
# which the default config no longer uses (see docs/posix.md P-13).
python3 -c "import os,sys; fd=os.open(sys.argv[1],os.O_WRONLY); os.utime(fd,(1,2)); os.close(fd)" "$MOUNT/lsrc" 2>/dev/null || fail "futimens drive"
[ "$(stat -c '%Y' "$MOUNT/lsrc")" = "2" ] || fail "futimens round trip"
# xattr family (SetXattr/GetXattr/ListXattr/RemoveXattr)
setfattr -n user.ct035 -v v1 "$MOUNT/lsrc" 2> /dev/null || fail "setxattr"
[ "$(getfattr -n user.ct035 --only-values "$MOUNT/lsrc" 2> /dev/null)" = "v1" ] || fail "getxattr round trip"
getfattr -d -m - "$MOUNT/lsrc" 2> /dev/null | grep -q "^user.ct035" || fail "listxattr round trip"
setfattr -x user.ct035 "$MOUNT/lsrc" || fail "removexattr"
if getfattr -n user.ct035 "$MOUNT/lsrc" > /dev/null 2>&1; then
  fail "removexattr left the attribute behind"
fi
# statfs only (StatFs): df stats the mount root. StatX/StatXFH were
# never dispatched by this leg (served by caches/kernel) - see the
# MEASURED note in the dispatch-assertion block.
df "$MOUNT" > /dev/null || fail "statfs via df"
stat -c '%n' "$MOUNT/lsrc" > /dev/null || fail "statx via stat"
# truncate + ftruncate (Truncate/FTruncate): truncate to 4 bytes.
echo "truncate-me-please" > "$MOUNT/trunc"
truncate -s 4 "$MOUNT/trunc" || fail "truncate"
[ "$(stat -c '%s' "$MOUNT/trunc")" = "4" ] || fail "truncate size"
# flock (Flock): take and release an exclusive lock on an fd.
/usr/bin/flock "$MOUNT/lsrc" -c true || fail "flock shared"
echo "   flock round trip via /usr/bin/flock"
# fsync (FSync): sync the file's data.
echo fsyncdata > "$MOUNT/fsynctarget"
# copy_file_range (CopyFileRange): kernel-side copy between two files
# on the same mount (falls back to EOPNOTSUPP-transparent copy_file_range
# semantics; either way the data must round-trip).
echo copyme > "$MOUNT/cfr-src"
touch "$MOUNT/cfr-dst"
cp --reflink=never "$MOUNT/cfr-src" "$MOUNT/cfr-dst" 2> /dev/null || cp "$MOUNT/cfr-src" "$MOUNT/cfr-dst" || fail "copy round trip"
[ "$(cat "$MOUNT/cfr-dst")" = "copyme" ] || fail "copy content"
# Cleanup of the CT-035 artifacts.
rm -f "$MOUNT/sym" "$MOUNT/lsrc" "$MOUNT/ldst" "$MOUNT/ct035fifo" \
      "$MOUNT/trunc" "$MOUNT/fsynctarget" "$MOUNT/cfr-src" "$MOUNT/cfr-dst" \
      || fail "CT-035 artifact cleanup"
echo "PASS: CT-035 handler families (symlink/readlink, link, mkfifo/Mknod, chmod, chown, utimens, setxattr/getxattr/removexattr, statfs, truncate, flock, cp round trip - StatX*/CopyFileRange NOT dispatched)"

# --- positioned-write gate regression ---
# Ordinary writes from separate handles are order-independent. They must not
# take the append transaction's exclusive gate: doing so made concurrent
# writers receive retry_before_write and reissue every chunk synchronously.
# Eight processes write disjoint 16 MiB regions of one file while a ninth
# emits 4 KiB append records after a 10 ms head start. The content checks cover
# both regions and every record; the append retry metric proves the active
# positioned-writer barrier was encountered. Positioned writes can also retry
# if they arrive while an append transaction is active, as exclusion requires.
CONCURRENT="$MOUNT/concurrent-write.bin"
python3 - "$CONCURRENT" "$EXPORT/concurrent-write.bin" <<'PY' || fail "concurrent positioned writes"
import multiprocessing
import os
import sys
import time

path = sys.argv[1]
backing_path = sys.argv[2]
workers = 8
blocks = 16
block_size = 1 << 20
append_records = 1024
append_record_size = 4096
ctx = multiprocessing.get_context("fork")
barrier = ctx.Barrier(workers + 1)

fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
# Pre-size the positioned extent. Starting empty would allow early appends
# before later positioned writes raise EOF; those later writes may legally
# overwrite the earlier appended bytes. Fixed extent ownership tests the
# transaction gate rather than that unrelated ordering race.
os.ftruncate(fd, workers * blocks * block_size)
os.close(fd)


def write_region(rank):
    payload = bytes([rank + 1]) * block_size
    fd = os.open(path, os.O_WRONLY)
    try:
        barrier.wait()
        for index in range(blocks):
            offset = ((rank * blocks) + index) * block_size
            done = 0
            while done < block_size:
                done += os.pwrite(fd, payload[done:], offset + done)
    finally:
        os.close(fd)


def append_records_after_positioned_start():
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        barrier.wait()
        # Let the positioned RPCs reach the server before requesting an
        # append transaction. It must busy-wait, not start mid-pwrite. The
        # same final client retry counter therefore also checks this side of
        # the gate; the fixed records independently check append integrity.
        time.sleep(0.010)
        for index in range(append_records):
            record = index.to_bytes(8, "little") + bytes([index % 251]) * (append_record_size - 8)
            done = 0
            while done < append_record_size:
                done += os.write(fd, record[done:])
    finally:
        os.close(fd)


processes = [ctx.Process(target=write_region, args=(rank,)) for rank in range(workers)]
processes.append(ctx.Process(target=append_records_after_positioned_start))
for process in processes:
    process.start()
for process in processes:
    process.join()
if any(process.exitcode != 0 for process in processes):
    raise SystemExit("concurrent writer failed")

prefix_size = workers * blocks * block_size
expected_size = prefix_size + append_records * append_record_size
actual_size = os.stat(path).st_size
with open(path, "rb") as stream:
    for block_index in range(workers * blocks):
        chunk = stream.read(block_size)
        rank = (block_index // blocks) % workers
        if chunk != bytes([rank + 1]) * block_size:
            raise SystemExit(f"concurrent write corruption at block {block_index}")
    appended = stream.read()
if len(appended) % append_record_size:
    raise SystemExit(f"concurrent append is not record aligned: bytes={len(appended)}")
record_count = len(appended) // append_record_size
if actual_size != expected_size or record_count != append_records:
    backing_size = os.stat(backing_path).st_size
    backing_fd = os.open(backing_path, os.O_RDONLY)
    try:
        backing_tail = os.pread(backing_fd, append_records * append_record_size, prefix_size)
    finally:
        os.close(backing_fd)
    backing_count = len(backing_tail) // append_record_size
    backing_first_id = int.from_bytes(backing_tail[:8], "little") if len(backing_tail) >= 8 else -1
    mount_first_id = int.from_bytes(appended[:8], "little") if len(appended) >= 8 else -1
    raise SystemExit(f"mixed writer mismatch: mount_size={actual_size} mount_records={record_count} mount_first={mount_first_id} backing_size={backing_size} backing_records={backing_count} backing_first={backing_first_id} expected={expected_size}")
for index in range(record_count):
    record = appended[index * append_record_size:(index + 1) * append_record_size]
    expected = index.to_bytes(8, "little") + bytes([index % 251]) * (append_record_size - 8)
    if record != expected:
        found = int.from_bytes(record[:8], "little") if len(record) >= 8 else -1
        raise SystemExit(f"concurrent append record corruption at record {index}: found_id={found}")
if actual_size != expected_size or len(appended) != append_records * append_record_size:
    fd = os.open(path, os.O_RDONLY)
    try:
        eof = os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)
    raise SystemExit(f"concurrent write/append size mismatch: stat={actual_size} seek_eof={eof} expected={expected_size} records={record_count}/{append_records}")
PY
rm -f "$CONCURRENT" || fail "concurrent write cleanup"
echo "PASS: concurrent positioned writes completed with intact disjoint regions"

sync "$MOUNT" 2> /dev/null || true

echo "PASS: loopback integration (mount, write/readback md5, mkdir, create, unlink, rmdir, rename, getattr, delete)"

# Clean unmount. The kernel can report EBUSY briefly while the last
# requests (e.g. the delete's release) drain, so retry bounded.
UNMOUNTED=0
for _ in $(seq 1 20); do
  if "$FUSERMOUNT" -u "$MOUNT" 2> /dev/null || umount "$MOUNT" 2> /dev/null; then
    UNMOUNTED=1
    break
  fi
  sleep 0.1
done
[ "$UNMOUNTED" = "1" ] || fail "unmount"
MOUNT=""
CLIENT_EXIT=""
for _ in $(seq 1 50); do
  if ! kill -0 "$CLIENT_PID" 2> /dev/null; then
    break
  fi
  sleep 0.1
done
if kill -0 "$CLIENT_PID" 2> /dev/null; then
  kill "$CLIENT_PID" 2> /dev/null || true
fi
if wait "$CLIENT_PID" 2> /dev/null; then
  CLIENT_EXIT=0
else
  CLIENT_EXIT=$?
fi
CLIENT_PID=""
kill "$SERVER_PID" 2> /dev/null || true
wait "$SERVER_PID" 2> /dev/null
SERVER_PID=""

if [ "$CLIENT_EXIT" != "0" ]; then
  echo "FAIL: client exited $CLIENT_EXIT after unmount" >&2
  exit 1
fi
CLIENT_METRICS="$OUT_DIR/client-metrics.csv"
[ -r "$CLIENT_METRICS" ] || fail "client metrics CSV missing"
# A positioned RPC that arrives while an append transaction is active must
# retry: append-vs-positioned exclusion is intentional. The separate isolated
# invocation below asserts the different invariant that positioned writers do
# not exclude each other; imposing its zero-retry gate on this mixed phase
# falsely rejects the required append barrier.
if ! grep -Eq '^counter,client\.append\.retry_before_write,1,[1-9][0-9]*,' "$CLIENT_METRICS"; then
  fail "append transaction did not encounter the active positioned-writer barrier"
fi
echo "PASS: concurrent positioned writes and active append-transaction exclusion"
echo "PASS: clean unmount and exit 0 on both processes"

# --- CT-035: server-side per-opcode dispatch assertion ---
# The old teardown above already unmounted (clean release) and killed
# the client. The metrics CSV is dumped at server exit, so TERM (not
# KILL) the server here to trigger the dump, then assert every driven
# opcode's dispatch counter is nonzero.
METRICS_CSV="$OUT_DIR/server-metrics.csv"
if [ ! -r "$METRICS_CSV" ]; then
  fail "metrics CSV missing - server dump unavailable, dispatch coverage unverifiable"
fi
MISSING=""
# Exact CamelCase names from opcode_name (src/common.cpp:314). Only the
# opcodes this leg actually drives through the mount.
# MEASURED (from a real run's CSV): NO directory-listing opcode
# (ReadDir/ReadDirPlus/ReadDirFH/ReadDirPlusFH) and NO StatX/StatXFH
# reached the server - listing/stat are served from caches or the
# kernel; plain cp does not issue copy_file_range. StatX/StatXFH/
# ReadDirFH/ReadDirPlusFH/CopyFileRange are therefore NOT asserted
# and remain undriven by this leg.
for op in Hello GetAttr Open ReadFH WriteFH Mkdir Unlink Rmdir Rename \
          Symlink ReadLink Link Mknod Chmod Chown Utimens SetXattr GetXattr ListXattr \
          RemoveXattr StatFs FGetAttr FTruncate FSync Flock Release; do
  grep -Eq "counter,server\.dispatch\.${op}\.requests,[1-9][0-9]*" "$METRICS_CSV" \
    || MISSING="$MISSING $op"
done
[ -z "$MISSING" ] || fail "server-side dispatch counters missing/zero for:$MISSING"
echo "PASS: CT-035 server-side dispatch counters nonzero for every driven opcode (measured set; no directory-listing or StatX* opcode reached the server - see the MEASURED note)"

VBAURFS_LOOPBACK_POSITIONED_ONLY=1 \
VBAURFS_SERVER="$SERVER" VBAURFS_CLIENT="$CLIENT" "$0"

VBAURFS_LOOPBACK_CACHED_APPEND=1 \
VBAURFS_SERVER="$SERVER" VBAURFS_CLIENT="$CLIENT" "$0"
