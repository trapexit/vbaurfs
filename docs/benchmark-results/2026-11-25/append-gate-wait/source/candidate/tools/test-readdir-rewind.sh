#!/bin/bash
# CT-003 / PR-006 regression guard: readdir(3) -> rewinddir(3) -> readdir(3)
# on a vbaurfs mount must return the same entry count both times. Requires
# FUSE; skips with exit 77 when unavailable. Client runs with
# --readdir-cache 0 so the kernel directory cache cannot mask the result
# (with the cache on, the kernel answers the post-rewind reads itself and
# the duplication the probe exists to catch never reaches the client).
set -euo pipefail

if ! command -v python3 > /dev/null 2>&1; then
  echo "error: python3 required for port selection" >&2
  exit 2
fi
if [ ! -e /dev/fuse ]; then
  echo "skip: /dev/fuse not available" >&2
  exit 77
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
BUILD_DIR=${VBAURFS_BUILD_DIR:-build}
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
for bin in "$SERVER" "$CLIENT"; do
  if [ ! -x "$bin" ]; then
    echo "error: $bin not built (run make)" >&2
    exit 2
  fi
done

CC=${CC:-gcc}
REwind_probe="$BUILD_DIR/ct003-rewind2"
if [ ! -x "$REwind_probe" ]; then
  $CC -O2 -o "$REwind_probe" "$(dirname "$0")/ct003-rewind2.c"
fi

PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
OUT_DIR=$(mktemp -d /tmp/vbaurfs-readdir-rewind.XXXXXX)
SERVER_PID=""
CLIENT_PID=""
MOUNT=""

cleanup() {
  if [ -n "$MOUNT" ] && mountpoint -q "$MOUNT" 2> /dev/null; then
    "$FUSERMOUNT" -u "$MOUNT" 2> /dev/null || umount "$MOUNT" 2> /dev/null || true
  fi
  if [ -n "$CLIENT_PID" ]; then
    kill "$CLIENT_PID" 2> /dev/null || true
    wait "$CLIENT_PID" 2> /dev/null || true
  fi
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2> /dev/null || true
    wait "$SERVER_PID" 2> /dev/null || true
  fi
  rm -rf "$OUT_DIR"
}
trap cleanup EXIT

EXPORT="$OUT_DIR/export"
MOUNT="$OUT_DIR/mnt"
mkdir -p "$EXPORT" "$MOUNT"
TOKEN_FILE="$OUT_DIR/token"
od -An -N16 -tx1 /dev/urandom | tr -d ' \n' > "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"

"$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" --auth-token-file "$TOKEN_FILE" > "$OUT_DIR/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
  grep -q exporting "$OUT_DIR/server.log" && break
  kill -0 "$SERVER_PID" 2> /dev/null || { echo "FAIL: server exited" >&2; exit 1; }
  sleep 0.1
done

"$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" --auth-token-file "$TOKEN_FILE" --readdir-cache 0 --foreground > "$OUT_DIR/client.log" 2>&1 &
CLIENT_PID=$!
wait_for_client_mount() { # $1 = client label for the failure message
  for _ in $(seq 1 50); do
    mountpoint -q "$MOUNT" && return 0
    kill -0 "$CLIENT_PID" 2> /dev/null || { echo "FAIL: $1 exited" >&2; exit 1; }
    sleep 0.1
  done
}
wait_for_client_mount client

mkdir "$MOUNT/d"
for i in 1 2 3 4 5; do touch "$MOUNT/d/f$i"; done

"$REwind_probe" "$MOUNT/d"
echo "PASS: readdir counts identical across rewinddir (no duplication)"

# Multi-page continuation: one server reply is capped at 16 MiB, so a
# directory of 90000 entries with 200-byte names (~19 MiB plain, ~26 MiB
# plus) forces the server to stop mid-directory and the client to resume
# from the returned cookie. The listing through the mount must equal the
# export listing exactly: an off-by-one cookie drops or repeats an entry at
# every page boundary. Files are created on the export side for speed.
python3 - "$EXPORT/big" "$MOUNT/big" <<'PY'
import os, sys
export, mount = sys.argv[1], sys.argv[2]
os.mkdir(export)
names = ["%06d" % i + "x" * 194 for i in range(90000)]
for n in names:
    os.close(os.open(os.path.join(export, n), os.O_CREAT | os.O_WRONLY, 0o644))
want = sorted(names)
got = os.listdir(mount)
if len(got) != len(set(got)):
    sys.exit("FAIL: multi-page readdir returned %d duplicate entries" % (len(got) - len(set(got))))
if sorted(got) != want:
    missing = len(set(want) - set(got))
    extra = len(set(got) - set(want))
    sys.exit("FAIL: multi-page readdir mismatch: %d missing, %d unexpected" % (missing, extra))
# scandir + stat drives READDIRPLUS on kernels that use it.
seen = sorted(e.name for e in os.scandir(mount) if e.stat(follow_symlinks=False).st_size == 0)
if seen != want:
    sys.exit("FAIL: multi-page scandir mismatch: %d of %d entries" % (len(seen), len(want)))
PY
echo "PASS: multi-page readdir lists every entry exactly once (90000 entries)"

# Kernel readdir cache coherence. With the default --readdir-cache the
# client sets FOPEN_CACHE_DIR, plus FOPEN_KEEP_CACHE while the cached listing
# is younger than the attr timeout, so a repeat listing is answered from the
# kernel cache. Changes made through the mount must show up immediately;
# changes made on the export behind the client's back must show up once the
# attr timeout (1 s) lapses. The export directory's mtime is put back after
# the remote changes, which is what a change landing in the same timestamp
# tick looks like to the kernel: its mtime compare sees no change, so only
# the client's time bound forces the refill (regression case for an
# unbounded keep_cache on directory opens).
"$FUSERMOUNT" -u "$MOUNT"
wait "$CLIENT_PID" 2> /dev/null || true
CLIENT_PID=""
"$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" --auth-token-file "$TOKEN_FILE" --attr-timeout 1 --entry-timeout 1 --readdir-cache 1 --foreground > "$OUT_DIR/client2.log" 2>&1 &
CLIENT_PID=$!
wait_for_client_mount "cached client"
python3 - "$EXPORT/d" "$MOUNT/d" <<'PY'
import os, sys, time
export, mount = sys.argv[1], sys.argv[2]
def check(what):
    got = sorted(os.listdir(mount))
    want = sorted(os.listdir(export))
    if got != want:
        sys.exit("FAIL: cached readdir %s: mount %s != export %s" % (what, got, want))
check("initial listing")
check("repeat listing")
open(os.path.join(mount, "via-mount"), "w").close()
check("after create through the mount")
os.unlink(os.path.join(mount, "via-mount"))
check("after unlink through the mount")
mtime_ns = os.stat(export).st_mtime_ns
open(os.path.join(export, "remote-new"), "w").close()
os.unlink(os.path.join(export, "f1"))
os.rename(os.path.join(export, "f2"), os.path.join(export, "f2-renamed"))
os.utime(export, ns=(os.stat(export).st_atime_ns, mtime_ns))
time.sleep(1.5)
check("after remote create/unlink/rename and the attr timeout")
check("repeat listing after remote changes")
PY
echo "PASS: cached readdir sees local changes at once and remote changes after the attr timeout"

# Adaptive readdirplus buffer-format regression. At offset zero Linux may use
# READDIRPLUS, then downshift a later (nonzero-offset) request to legacy
# READDIR. The two callbacks share one cached dirents buffer: serving the old
# Plus bytes there makes legacy parsing interpret entry_valid as namelen and
# attr_valid as the name byte. Forty directories plus dot entries give
# 42*160=6720 Plus bytes, crossing a 4096-byte kernel buffer exactly 25
# entries into the walk. Full stat walks also cover the advice path that can
# retain Plus on later requests. Metadata caching is disabled so the probe
# tests the actual RPC path rather than a cached attribute shortcut.
"$FUSERMOUNT" -u "$MOUNT"
wait "$CLIENT_PID" 2> /dev/null || true
CLIENT_PID=""
kill -TERM "$SERVER_PID" 2> /dev/null || true
wait "$SERVER_PID" 2> /dev/null || true
SERVER_PID=""
VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$OUT_DIR/adaptive-server-metrics.csv" \
  "$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" --auth-token-file "$TOKEN_FILE" \
  > "$OUT_DIR/adaptive-server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
  grep -q exporting "$OUT_DIR/adaptive-server.log" && break
  kill -0 "$SERVER_PID" 2> /dev/null || { echo "FAIL: adaptive server exited" >&2; exit 1; }
  sleep 0.1
done
"$CLIENT" --server "127.0.0.1:$PORT" --mount "$MOUNT" --auth-token-file "$TOKEN_FILE" \
  --metadata-cache-timeout 0 --attr-timeout 1 --entry-timeout 1 \
  --readdir-cache 1 --foreground > "$OUT_DIR/adaptive-client.log" 2>&1 &
CLIENT_PID=$!
wait_for_client_mount "adaptive client"

python3 - "$EXPORT/adaptive" "$MOUNT/adaptive" <<'PY'
import os, stat, sys
export, mount = sys.argv[1], sys.argv[2]
os.mkdir(export)
names = ["d%04d" % i for i in range(40)]
files = ["%s/f%06d.dat" % (names[i % 40], i) for i in range(2000)]
payload = bytes(range(32))
directories = set(names)
expected = {}
def stat_fields(st):
    identity = (stat.S_IMODE(st.st_mode), st.st_ino, st.st_nlink,
                st.st_uid, st.st_gid)
    # Directory st_size is implementation-defined; file size is exact here.
    return identity if stat.S_ISDIR(st.st_mode) else identity + (st.st_size,)

def snapshot(path):
    return stat_fields(os.lstat(path))
for name in names:
    os.mkdir(os.path.join(export, name), 0o750)
    expected[name] = snapshot(os.path.join(export, name))
for name in files:
    path = os.path.join(export, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    try:
        assert os.write(fd, payload) == len(payload)
    finally:
        os.close(fd)
    expected[name] = snapshot(path)

def scan(check_attrs):
    seen = set()
    for relative in [""] + names:
        with os.scandir(os.path.join(mount, relative)) as entries:
            for entry in entries:
                child = relative + "/" + entry.name if relative else entry.name
                assert child in expected, repr(child)
                if child in directories:
                    assert entry.is_dir(follow_symlinks=False), child
                else:
                    assert entry.is_file(follow_symlinks=False), child
                if check_attrs:
                    actual = entry.stat(follow_symlinks=False)
                    got = stat_fields(actual)
                    assert got == expected[child], (child, got, expected[child])
                seen.add(child)
    assert seen == set(expected), "directory contents differ from the complete fixture"

for check_attrs in (False, True, False, True):
    scan(check_attrs)
# Local mutations must remain coherent across subsequent adaptive refills.
child = os.path.join(mount, names[0], "added-through-fuse")
fd = os.open(child, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
os.close(fd)
assert "added-through-fuse" in os.listdir(os.path.dirname(child))
os.unlink(child)
assert "added-through-fuse" not in os.listdir(os.path.dirname(child))
scan(True)
print("adaptive content checks: 2040 entries, names/types, attributes/inodes, rewinds, create/unlink")
PY

"$FUSERMOUNT" -u "$MOUNT"
wait "$CLIENT_PID" 2> /dev/null || true
CLIENT_PID=""
kill -TERM "$SERVER_PID" 2> /dev/null || true
wait "$SERVER_PID" 2> /dev/null || true
SERVER_PID=""
python3 - "$OUT_DIR/adaptive-server-metrics.csv" <<'PY'
import csv, sys
counts = {}
with open(sys.argv[1], newline="") as f:
    for row in csv.reader(f):
        if len(row) >= 4 and row[0] == "counter":
            if row[1] in ("server.dispatch.ReadDirFH.requests",
                          "server.dispatch.ReadDirPlusFH.requests"):
                counts[row[1]] = counts.get(row[1], 0) + int(row[3])
plain = counts.get("server.dispatch.ReadDirFH.requests", 0)
plus = counts.get("server.dispatch.ReadDirPlusFH.requests", 0)
assert plain > 0 and plus > 0, counts
print("PASS: adaptive readdir preserves mixed-format buffers (ReadDirFH=%d ReadDirPlusFH=%d)" % (plain, plus))
PY
exit 0
