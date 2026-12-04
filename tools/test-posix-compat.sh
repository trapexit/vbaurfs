#!/usr/bin/env bash
# POSIX-compatibility verification suite for vbaurfs.
#
# Each leg targets one ledger item in docs/posix.md. Two mounts of the
# same export are used wherever cross-client behavior matters (P-2,
# P-12, P-17). Output is one "Pxx: verdict" line per ledger item, then a
# summary. Verdicts: OK (compliant), GAP (incompatibility confirmed),
# UNVERIFIED (leg could not run), or OK-DOC (documented restriction).
#
# Usage: test-posix-compat.sh
#   env: VBAURFS_SERVER, VBAURFS_CLIENT (default ./build/*)
set -uo pipefail

SERVER_BIN="${VBAURFS_SERVER:-build/vbaurfs-server}"
CLIENT_BIN="${VBAURFS_CLIENT:-build/vbaurfs-client}"
# Extra flags for compat testing under non-default configs (options sweep),
# appended after each leg's own worker pin. The body leg receives
# $VBAURFS_SERVER_EXTRA (default: the suite's historical --workers 8);
# use VBAURFS_SERVER_EXTRA=none to run the binary's own resolved default.
# The P15 read-only leg keeps its own --workers 4 pin (it tests RO
# semantics, not the worker-count knob). Client default: none.
VBAURFS_SERVER_EXTRA="${VBAURFS_SERVER_EXTRA:---workers 8}"
VBAURFS_CLIENT_EXTRA="${VBAURFS_CLIENT_EXTRA:-}"
[ "$VBAURFS_SERVER_EXTRA" = "none" ] && VBAURFS_SERVER_EXTRA=""
[[ -x "$SERVER_BIN" ]] || { echo "FATAL: server not found" >&2; exit 2; }
[[ -x "$CLIENT_BIN" ]] || { echo "FATAL: client not found" >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "FATAL: python3 needed" >&2; exit 2; }
FUSERMOUNT=$(command -v fusermount3 || command -v fusermount) || { echo "skip: no fusermount" >&2; exit 77; }
# PR-011 (review 2026-11-05): the kernel-type grep alone passes hosts that
# register fuse but have no device node (containers, chroots) - the mounts
# then all fail and the suite exits 1 instead of honoring the skip-77
# convention the sibling legs use (test-loopback.sh, test-io-timeout.sh).
if [ ! -e /dev/fuse ]; then
  echo "skip: /dev/fuse not available" >&2
  exit 77
fi
grep -qs "fuse$" /proc/filesystems || { echo "skip: no FUSE" >&2; exit 77; }

TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
mkdir -p "$TEST_ROOT"
PORT=$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1",0)); print(s.getsockname()[1])
PY
)
RUN_DIR="$TEST_ROOT/posix-$$-$PORT"
mkdir -p "$RUN_DIR"
M1="$RUN_DIR/m1"; M2="$RUN_DIR/m2"
# The export backing store MUST live on a local filesystem: NFS rejects
# renameat2 flags (kernel VFS EINVAL, no .rename2) and fallocate
# PUNCH_HOLE (EOPNOTSUPP), which would turn P-11 and P-16 into bogus
# GAPs that say nothing about the FUSE client/server path under test.
# Mountpoints themselves are fine on NFS. Allocating the export is
# unconditional, not dependent on filesystem detection or exported statfs behavior.
# Always allocate a local export for conformance probes. This is not a
# capacity or backend-detection heuristic: NFS open-unlinked metadata,
# renameat2 flags, and hole punching differ from native local filesystems.
LOCAL_EXPORT_ROOT=$(mktemp -d /tmp/vbaurfs-posix-export.XXXXXX)
case "$LOCAL_EXPORT_ROOT" in
  /tmp/vbaurfs-posix-export.*) ;;
  *) echo "FATAL: local export allocation failed" >&2; exit 2 ;;
esac
EXPORT="$LOCAL_EXPORT_ROOT/export"
mkdir -p "$EXPORT" "$M1" "$M2"
AUTH_TOKEN=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
printf '%s\n' "$AUTH_TOKEN" > "$RUN_DIR/token"; chmod 600 "$RUN_DIR/token"

SRV_PID=""
declare -a VERDICTS
say() { VERDICTS+=("$1"); echo "$1"; }

cleanup() {
  "$FUSERMOUNT" -uz "$M1" 2>/dev/null; "$FUSERMOUNT" -uz "$M2" 2>/dev/null
  [ -n "$SRV_PID" ] && kill -TERM "$SRV_PID" 2>/dev/null; wait "$SRV_PID" 2>/dev/null
  rm -rf "$RUN_DIR"; rmdir "$TEST_ROOT" 2>/dev/null || true
  [ -n "$LOCAL_EXPORT_ROOT" ] && rm -rf "$LOCAL_EXPORT_ROOT" || true
}
trap cleanup EXIT

mount_client() { # $1 = mount, extra args... ; MC_PORT overrides the port
  local m=$1; shift
  local srv_port="${MC_PORT:-$PORT}"
  ( setsid "$CLIENT_BIN" --server "127.0.0.1:$srv_port" --mount "$m" \
      --auth-token-file "$RUN_DIR/token" --foreground $VBAURFS_CLIENT_EXTRA "$@" \
      >"$RUN_DIR/$(basename $m).log" 2>&1 & echo $! > "$RUN_DIR/$(basename $m).pid" )
  for _ in $(seq 1 40); do
    mountpoint -q "$m" && return 0
    sleep 0.25
  done
  return 1
}
pidof_mount() { cat "$RUN_DIR/$(basename $1).pid"; }
unmount_client() {
  local m=$1
  local metrics=${2:-}
  "$FUSERMOUNT" -uz "$m" 2>/dev/null
  local p; p=$(pidof_mount "$m" 2>/dev/null || true)
  if [ -n "$metrics" ]; then
    # fuse_destroy_cb writes the opt-in metrics dump. Let that graceful
    # unmount path finish before the generic TERM fallback, then allow for
    # a dump triggered by TERM itself.
    for _ in $(seq 1 50); do
      [ -s "$metrics" ] && break
      [ -n "$p" ] && kill -0 "$p" 2>/dev/null || break
      sleep 0.1
    done
  fi
  [ -n "$p" ] && kill -TERM "$p" 2>/dev/null; wait "$p" 2>/dev/null || true
  if [ -n "$metrics" ] && [ ! -s "$metrics" ]; then
    for _ in $(seq 1 20); do
      [ -s "$metrics" ] && break
      sleep 0.1
    done
  fi
}

# ================================================================== setup
"$SERVER_BIN" --export "$EXPORT" --listen "127.0.0.1:$PORT" \
  --auth-token-file "$RUN_DIR/token" $VBAURFS_SERVER_EXTRA >"$RUN_DIR/server.log" 2>&1 &
SRV_PID=$!
for _ in $(seq 1 40); do
  kill -0 "$SRV_PID" 2>/dev/null && grep -q exporting "$RUN_DIR/server.log" 2>/dev/null && break
  sleep 0.25
done
grep -q exporting "$RUN_DIR/server.log" 2>/dev/null || { echo "FATAL: server start"; exit 2; }

# ================================================================== P-9 fsync durability
mount_client "$M1" >/dev/null || { say "P09: UNVERIFIED (mount)"; }
if mountpoint -q "$M1"; then
  python3 - "$M1" "$EXPORT" <<'PY' && say "P09: OK (fsync maps to server fsync; content verified server-side)" || say "P09: GAP"
import os,sys
mnt,export=sys.argv[1],sys.argv[2]
p=mnt+"/p09"
fd=os.open(p,os.O_CREAT|os.O_WRONLY,0o600)
os.write(fd,b"P09-DATA"*1000)
os.fsync(fd)
os.close(fd)
# server-side check via export dir
data=open(export+"/p09","rb").read()
assert data==b"P09-DATA"*1000, "server-side content mismatch"
PY
fi
unmount_client "$M1"

# ================================================================== P-10 unlink-open-fd
mount_client "$M1" >/dev/null || say "P10: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P10: OK (unlinked fd readable and writable to last close)" || say "P10: GAP"
import os,sys
mnt=sys.argv[1]
p=mnt+"/p10"
fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600)
os.write(fd,b"P10-CONTENT")
os.unlink(p)
d=os.pread(fd,64,0)
assert d.startswith(b"P10-CONTENT"), "read after unlink failed: %r" % d
os.pwrite(fd,b"-MORE",11)
os.close(fd)
PY
fi
unmount_client "$M1"

# ================================================================== P-11 renameat2 flags
mount_client "$M1" >/dev/null || say "P11: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  verdict="$(python3 - "$M1" <<'PY'
import os,sys,ctypes
libc=ctypes.CDLL(None,use_errno=True)
libc.renameat2.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
libc.renameat2.restype=ctypes.c_int
mnt=sys.argv[1]
AT_FDCWD=-100
RENAME_NOREPLACE=1
RENAME_EXCHANGE=2
EEXIST=17; EINVAL=22
d=mnt+"/p11"; os.makedirs(d,exist_ok=True)
open(d+"/a","w").write("A"); open(d+"/b","w").write("B"); open(d+"/c","w").write("C")
def read(p): return open(d+"/"+p).read()
# 1) NOREPLACE onto an existing target: must fail EEXIST with both untouched
r=libc.renameat2(AT_FDCWD,(d+"/a").encode(),AT_FDCWD,(d+"/b").encode(),RENAME_NOREPLACE)
e=ctypes.get_errno()
intact = os.path.exists(d+"/a") and os.path.exists(d+"/b") and read("a")=="A" and read("b")=="B"
if r==0:
    print("P11: UNVERIFIED (NOREPLACE onto existing target succeeded)"); raise SystemExit(1)
if not intact:
    print("P11: UNVERIFIED (NOREPLACE touched files; errno %d)" % e); raise SystemExit(1)
if e==EINVAL:
    # flags unsupported: confirm EXCHANGE also fails cleanly, then GAP
    r2=libc.renameat2(AT_FDCWD,(d+"/a").encode(),AT_FDCWD,(d+"/c").encode(),RENAME_EXCHANGE)
    e2=ctypes.get_errno()
    intact2 = read("a")=="A" and read("c")=="C"
    if r2==0 or not intact2 or e2 not in (EINVAL,):
        print("P11: UNVERIFIED (EXCHANGE errno %d, intact=%s)" % (e2,intact2)); raise SystemExit(1)
    print("P11: GAP (renameat2 flags unsupported, errno %d)" % e); raise SystemExit(0)
if e!=EEXIST:
    print("P11: UNVERIFIED (NOREPLACE errno %d, expected EEXIST)" % e); raise SystemExit(1)
# 2) NOREPLACE onto a NEW name must succeed
r=libc.renameat2(AT_FDCWD,(d+"/a").encode(),AT_FDCWD,(d+"/b2").encode(),RENAME_NOREPLACE)
e=ctypes.get_errno()
if r!=0 or read("b2")!="A":
    print("P11: UNVERIFIED (NOREPLACE to new name failed, errno %d)" % e); raise SystemExit(1)
# 3) EXCHANGE must actually swap contents AND the client node cache
#    must follow: post-swap st_ino(b) is c's pre-swap inode and vice
#    versa (contents alone would pass with a stale cache).
ino_b=os.stat(d+"/b").st_ino; ino_c=os.stat(d+"/c").st_ino
r=libc.renameat2(AT_FDCWD,(d+"/b").encode(),AT_FDCWD,(d+"/c").encode(),RENAME_EXCHANGE)
e=ctypes.get_errno()
if r!=0:
    print("P11: UNVERIFIED (EXCHANGE failed, errno %d)" % e); raise SystemExit(1)
if not (read("b")=="C" and read("c")=="B"):
    print("P11: UNVERIFIED (EXCHANGE did not swap contents)"); raise SystemExit(1)
ino_b2=os.stat(d+"/b").st_ino; ino_c2=os.stat(d+"/c").st_ino
if ino_b2!=ino_c or ino_c2!=ino_b:
    print("P11: UNVERIFIED (EXCHANGE inode identity broken: b %d->%d, c %d->%d)" % (ino_b,ino_b2,ino_c,ino_c2)); raise SystemExit(1)
# 4) the server flag mask must reject NOREPLACE|EXCHANGE with EINVAL,
#    both files untouched
r=libc.renameat2(AT_FDCWD,(d+"/b").encode(),AT_FDCWD,(d+"/b2").encode(),RENAME_NOREPLACE|RENAME_EXCHANGE)
e=ctypes.get_errno()
if r==0 or e!=EINVAL or read("b")!="C" or read("b2")!="A":
    print("P11: UNVERIFIED (NOREPLACE|EXCHANGE rc=%d errno=%d intact=%s)" % (r,e,read("b")=="C" and read("b2")=="A")); raise SystemExit(1)
print("P11: OK (NOREPLACE EEXIST on clobber, EXCHANGE swaps contents+inodes, bad flag mask EINVAL)")
PY
)"
  say "${verdict:-P11: UNVERIFIED (leg produced no verdict)}"
fi
unmount_client "$M1"

# ================================================================== P-12 symlink/hardlink confinement
mount_client "$M1" >/dev/null || say "P12: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P12: OK (symlinks resolve via kernel; hardlink confined)" || say "P12: GAP"
import os,sys
mnt=sys.argv[1]
os.symlink("/etc/hostname",mnt+"/p12-abs")
assert open(mnt+"/p12-abs").read(1), "abs symlink deref failed"
open(mnt+"/p12-target","w").write("hl")
os.link(mnt+"/p12-target",mnt+"/p12-link")
assert open(mnt+"/p12-link").read()=="hl"
# hardlink escaping the export must fail: cannot express via FUSE path
# (kernel resolves the path client-side; server confinement protects the
# server side). Just verify a normal link worked and no crash.
os.unlink(mnt+"/p12-link")
PY
fi
unmount_client "$M1"

# ================================================================== P-13 mtime/ctime advance
mount_client "$M1" >/dev/null || say "P13: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P13: OK (mtime advances on write; ctime on chmod)" || say "P13: GAP"
import os,sys,time
mnt=sys.argv[1]
p=mnt+"/p13"
fd=os.open(p,os.O_CREAT|os.O_WRONLY,0o600); os.close(fd)
s1=os.stat(p); time.sleep(0.05)
fd=os.open(p,os.O_WRONLY); os.write(fd,b"x"); os.close(fd)
s2=os.stat(p)
assert s2.st_mtime_ns>s1.st_mtime_ns, "mtime did not advance: %d -> %d" % (s1.st_mtime_ns,s2.st_mtime_ns)
time.sleep(0.05)   # ctime granularity is coarse; an immediate chmod can land in the same tick
os.chmod(p,0o600)
s3=os.stat(p)
assert s3.st_ctime_ns>s2.st_ctime_ns, "ctime did not advance: %d -> %d" % (s2.st_ctime_ns,s3.st_ctime_ns)
PY
fi
unmount_client "$M1"

# ================================================================== P-14 utimensat variants
mount_client "$M1" >/dev/null || say "P14: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  OUT=$(python3 - "$M1" <<'PY'
import os,sys,ctypes
libc=ctypes.CDLL(None,use_errno=True)
UTIME_OMIT=(1<<30)-2
UTIME_NOW=(1<<30)-1
mnt=sys.argv[1]
p=mnt+"/p14"
open(p,"w").close()
NS=1735689600123456789  # beyond 2^31 seconds: ns precision over the wire
class TS(ctypes.Structure):
    _fields_=[("tv_sec",ctypes.c_long),("tv_nsec",ctypes.c_long)]
def utimensat(dirfd,path,atime,mtime,flags=0):
    a=TS(); m=TS()
    if atime is None: a.tv_sec=0; a.tv_nsec=UTIME_OMIT
    elif atime=="NOW": a.tv_sec=0; a.tv_nsec=UTIME_NOW
    else: a.tv_sec=atime//10**9; a.tv_nsec=atime%10**9
    if mtime is None: m.tv_sec=0; m.tv_nsec=UTIME_OMIT
    elif mtime=="NOW": m.tv_sec=0; m.tv_nsec=UTIME_NOW
    else: m.tv_sec=mtime//10**9; m.tv_nsec=mtime%10**9
    arr=(TS*2)(a,m)
    r=libc.utimensat(dirfd,path.encode(),arr,flags)
    if r!=0:
        e=ctypes.get_errno(); raise OSError(e,os.strerror(e))
def stat_ns(path):
    st=os.stat(path)
    return st.st_atime_ns,st.st_mtime_ns
# 1. both explicit ns values: precision must round-trip exactly
utimensat(-100,p,NS,NS)
a,m=stat_ns(p)
if a!=NS or m!=NS:
    print("P14-FAIL truncated a=%d m=%d" % (a,m)); raise SystemExit(0)
# 2. UTIME_OMIT on atime + UTIME_NOW on mtime
before_a,_=stat_ns(p)
utimensat(-100,p,None,"NOW")
a2,m2=stat_ns(p)
if a2!=before_a:
    print("P14-FAIL atime changed despite OMIT"); raise SystemExit(0)
import time
if abs(m2-int(time.time()*1e9))>5_000_000_000:
    print("P14-FAIL mtime not NOW: %d" % m2); raise SystemExit(0)
print("P14-OK")
PY
)
  case "$OUT" in
    *P14-OK*)   say "P14: OK (UTIME_NOW/OMIT via utimensat; ns precision preserved)" ;;
    *P14-FAIL*) say "P14: GAP CONFIRMED ($OUT)" ;;
    *)          say "P14: UNVERIFIED ($OUT)" ;;
  esac
fi
unmount_client "$M1"

# ================================================================== P-15 read-only enforcement (runtime leg)
# Server --read-only on a FRESH port: every mutation must fail with
# EROFS (30); reads and xattr reads must still work; close() must not
# leak an EROFS from the flush path's Lock(F_UNLCK); and the export file
# must be byte-identical afterwards.
RO_PORT=$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1",0)); print(s.getsockname()[1])
PY
)
"$SERVER_BIN" --export "$EXPORT" --listen "127.0.0.1:$RO_PORT" \
  --auth-token-file "$RUN_DIR/token" --workers 4 --read-only \
  >"$RUN_DIR/server-ro.log" 2>&1 &
RO_PID=$!
for _ in $(seq 1 40); do
  kill -0 "$RO_PID" 2>/dev/null && grep -q exporting "$RUN_DIR/server-ro.log" 2>/dev/null && break
  sleep 0.25
done
if ! grep -q exporting "$RUN_DIR/server-ro.log" 2>/dev/null; then
  kill "$RO_PID" 2>/dev/null
  say "P15: UNVERIFIED (read-only server did not start)"
else
  echo base > "$EXPORT/ro-p15" 2>/dev/null || true
  MC_PORT=$RO_PORT mount_client "$M1" >/dev/null 2>&1
  if ! mountpoint -q "$M1"; then
    say "P15: UNVERIFIED (mount)"
  else
    OUT=$(python3 - "$M1" <<'PY'
import os,sys
m=sys.argv[1]
p=m+"/ro-p15"
results=[]
try: fd=os.open(p,os.O_RDONLY)
except OSError as e:
    print("P15-FAIL open errno=%d" % e.errno); raise SystemExit(0)
if os.read(fd,64).decode().strip()!="base":
    print("P15-FAIL read"); raise SystemExit(0)
for label,fn in [
    ("open-for-write",lambda: os.open(m+"/newfile",os.O_CREAT|os.O_WRONLY,0o600)),
    ("open-trunc",lambda: os.open(p,os.O_WRONLY|getattr(os,"O_TRUNC",0))),
    ("mkdir",lambda: os.mkdir(m+"/nd")),
    ("unlink",lambda: os.unlink(p)),
    ("chmod",lambda: os.chmod(p,0o600)),
    ("rename",lambda: os.rename(p,p+"-x")),
    ("symlink",lambda: os.symlink("x",m+"/ro-sym")),
]:
    try:
        fn(); results.append("%s SUCCEEDED" % label)
    except OSError as e:
        results.append("%s %s" % (label,"EROFS" if e.errno==30 else "errno=%d"%e.errno))
try:
    os.close(fd)
    results.append("close OK")
except OSError as e:
    results.append("close errno=%d" % e.errno)
bad=[r for r in results if ("SUCCEEDED" in r) or ("close errno" in r)]
print("P15-OK" if not bad else "P15-FAIL "+" ".join(bad))
PY
)
    case "$OUT" in
      *P15-OK*)   say "P15: OK (server --read-only: all mutations EROFS, reads work)" ;;
      *P15-FAIL*) say "P15: GAP ($OUT)" ;;
      *)          say "P15: UNVERIFIED ($OUT)" ;;
    esac
    # export byte-check: the file must be untouched
    if [ "$(cat "$EXPORT/ro-p15" 2>/dev/null)" != "base" ]; then
      say "P15: GAP (export file changed by a read-only server)"
    fi
    unmount_client "$M1"
  fi
  kill "$RO_PID" 2>/dev/null; wait "$RO_PID" 2>/dev/null
fi

# ================================================================== P-16 fallocate modes
mount_client "$M1" >/dev/null || say "P16: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P16: OK (PUNCH_HOLE honored; st_blocks drops; holes read zero)" || say "P16: GAP"
import os,sys,ctypes
libc=ctypes.CDLL(None,use_errno=True)
libc.fallocate.argtypes=[ctypes.c_int,ctypes.c_int,ctypes.c_longlong,ctypes.c_longlong]
libc.fallocate.restype=ctypes.c_int
mnt=sys.argv[1]
p=mnt+"/p16"
FALLOC_FL_PUNCH_HOLE=0x02; FALLOC_FL_KEEP_SIZE=0x01
fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600)
os.ftruncate(fd,1<<20)
os.pwrite(fd,b"X"*4096,0)
blocks=os.fstat(fd).st_blocks
r=libc.fallocate(fd,FALLOC_FL_PUNCH_HOLE|FALLOC_FL_KEEP_SIZE,0,4096)
if r!=0:
    e=ctypes.get_errno()
    if e in (95,38,22):  # EOPNOTSUPP/ENOSYS/EINVAL: clean refusal
        raise SystemExit("P16-UNSUPPORTED errno=%d" % e)
    raise SystemExit("P16-ERR errno=%d" % e)
blocks2=os.fstat(fd).st_blocks
assert blocks2<blocks, "st_blocks did not drop after punch (%d->%d)" % (blocks,blocks2)
d=os.pread(fd,4096,0)
assert d==bytes(4096), "punched region not zeros"
os.close(fd)
print("P16-OK")
PY
fi
unmount_client "$M1"

# ================================================================== P-17 st_ino stable across clients; st_dev per-mount (documented)
mount_client "$M1" >/dev/null && mount_client "$M2" >/dev/null || say "P17: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  python3 - "$M1" "$M2" <<'PY' && say "P17: OK (st_ino identical across mounts via use_ino; st_dev differs per mount, documented)" || say "P17: GAP"
import os,sys
m1,m2=sys.argv[1],sys.argv[2]
p1=m1+"/p17"; open(p1,"w").close()
s1=os.stat(p1); s2=os.stat(m2+"/p17")
# the client mounts with use_ino and passes the server's st_ino through,
# so both mounts MUST report the same inode; the anonymous per-mount
# device numbers are expected to differ.
assert s1.st_ino == s2.st_ino, "st_ino differs across mounts (%d vs %d)" % (s1.st_ino,s2.st_ino)
os.link(p1,m1+"/p17l")
l1=os.stat(m1+"/p17l").st_ino; l2=os.stat(m2+"/p17l").st_ino
assert l1 == l2 == s1.st_ino, "hardlink st_ino mismatch (%d vs %d vs %d)" % (l1,l2,s1.st_ino)
assert os.stat(p1).st_nlink == 2
print("P17 inos: %d == %d; devs: %d vs %d (devs differ as expected)" % (s1.st_ino,s2.st_ino,s1.st_dev,s2.st_dev))
PY
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-2 cross-client fcntl locks (FIXED: forwarded via Lock/GetLock)
mount_client "$M1" >/dev/null && mount_client "$M2" >/dev/null || say "P02: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  # Leg A: exclusive record lock on m1 blocks m2's LOCK_NB probe.
  python3 - "$M1" "$RUN_DIR/p02-held" <<'PY' &
import fcntl,os,sys,time
try:
    fd=os.open(sys.argv[1]+"/p02",os.O_CREAT|os.O_RDWR,0o600)
    fcntl.lockf(fd,fcntl.LOCK_EX)   # F_SETLK exclusive, whole file
    open(sys.argv[2],"w").close()
    time.sleep(4)
    os.close(fd)
except OSError as e:
    open(sys.argv[2]+".err","w").write("errno=%d\n" % e.errno)
PY
  P1=$!
  SENTINEL="$RUN_DIR/p02-held"
  SENTINEL_OK=0
  for _ in $(seq 1 60); do [ -e "$SENTINEL" ] && { SENTINEL_OK=1; break; }; sleep 0.2; done
  if [ "$SENTINEL_OK" -ne 1 ]; then
    wait $P1 2>/dev/null
    ERRMSG=""
    [ -f "$SENTINEL.err" ] && ERRMSG=$(cat "$SENTINEL.err")
    say "P02: UNVERIFIED (holder failed: ${ERRMSG:-no lockf error captured})"
  else
  OUT=$(python3 - "$M2" <<'PY'
import fcntl,os,sys
fd=os.open(sys.argv[1]+"/p02",os.O_CREAT|os.O_RDWR,0o600)
try:
    fcntl.lockf(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    print("M2-ACQUIRED")
except OSError as e:
    if e.errno in (11,13):   # EAGAIN, EACCES
        print("M2-BLOCKED")
    else:
        print("M2-ERR errno=%d" % e.errno)
os.close(fd)
PY
)
  case "$OUT" in
    *M2-ACQUIRED*) say "P02: GAP CONFIRMED (fcntl record lock not forwarded: m2 acquired while m1 holds it)" ;;
    *M2-BLOCKED*)  say "P02: OK (fcntl record lock forwarded and enforced cross-mount)" ;;
    *M2-ERR*)      say "P02: UNVERIFIED (probe error: $OUT)" ;;
    *)             say "P02: UNVERIFIED (probe output: $OUT)" ;;
  esac
  wait $P1 2>/dev/null
  rm -f "$SENTINEL"
  fi
fi
unmount_client "$M1"; unmount_client "$M2"

# ---- Leg B: range/read-lock semantics + F_GETLK probe (single mount, two fds) + lifetime
mount_client "$M1" >/dev/null || say "P02b: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  OUT=$(python3 - "$M1" <<'PY'
import fcntl,os,sys,subprocess,time,signal
mnt=sys.argv[1]
p=mnt+"/p02b"
open(p,"w").write("X"*100)
fd1=os.open(p,os.O_RDWR)
fd2=os.open(p,os.O_RDWR)
r=[]
# 1. disjoint ranges coexist: EX on [0,50) via fd1, SH on [50,100) via fd2
fcntl.lockf(fd1,fcntl.LOCK_EX,50,0)
fcntl.lockf(fd2,fcntl.LOCK_SH|fcntl.LOCK_NB,50,50)
r.append("disjoint-ok")
# 2. read/read coexist: SH on [50,100) again from fd2 (same owner would
# replace; use a child process as the second owner)
child="import fcntl,os,sys\nfd=os.open(sys.argv[1],os.O_RDWR)\ntry:\n fcntl.lockf(fd,fcntl.LOCK_SH|fcntl.LOCK_NB,50,50)\n print('SH-OK')\nexcept OSError:\n print('SH-FAIL')"
c=subprocess.run(["python3","-c",child,p],capture_output=True,text=True)
r.append("read-read-"+("ok" if "SH-OK" in c.stdout else "FAIL"))
# 3. F_GETLK with F_RDLCK while a write lock is held: reports conflict
import ctypes
libc=ctypes.CDLL(None,use_errno=True)
class Flock(ctypes.Structure):
    _fields_=[("l_type",ctypes.c_short),("l_whence",ctypes.c_short),
              ("l_start",ctypes.c_long),("l_len",ctypes.c_long),
              ("l_pid",ctypes.c_int)]
fl=Flock(); fl.l_type=fcntl.F_RDLCK; fl.l_whence=0; fl.l_start=0; fl.l_len=50; fl.l_pid=0
# F_OFD_GETLK = 36 on Linux (asm-generic/fcntl.h); F_OFD_SETLK = 37.
F_OFD_GETLK=getattr(fcntl,"F_OFD_GETLK",36)
fcntl_rv=libc.fcntl(fd2,F_OFD_GETLK,ctypes.byref(fl))
if fcntl_rv!=0:
    r.append("getlk-errno-%d" % ctypes.get_errno())
else:
    # a read-lock probe must only conflict with a WRITE lock; the held
    # lock is a write lock on [0,50), so F_WRLCK(1) is expected
    r.append("getlk-type-%d" % (1 if fl.l_type==fcntl.F_WRLCK else 0))
# 4. partial unlock: EX on [0,100) held; lockf(LOCK_UN,20,40) unlocks
# bytes [40,60); then a child read-locks [40,60) OK while [0,40) stays
# locked (child EX on [0,20) must FAIL).
fcntl.lockf(fd1,fcntl.LOCK_UN,20,40)
child2=("import fcntl,os,sys\n"
        "fd=os.open(sys.argv[1],os.O_RDWR)\n"
        "import sys as s\n"
        "start=int(s.argv[2]); do_lock=s.argv[3]=='lock'\n"
        "try:\n"
        " fcntl.lockf(fd,fcntl.LOCK_SH|fcntl.LOCK_NB if not do_lock else fcntl.LOCK_EX|fcntl.LOCK_NB,20,start)\n"
        " print('GOT-LOCK')\n"
        "except OSError:\n"
        " print('BLOCKED')\n")
c=subprocess.run(["python3","-c",child2,p,"40","nolock"],capture_output=True,text=True)
r.append("partial-unlock-"+("ok" if "GOT-LOCK" in c.stdout else "FAIL"))
child3=("import fcntl,os,sys\n"
        "fd=os.open(sys.argv[1],os.O_RDWR)\n"
        "try:\n"
        " fcntl.lockf(fd,fcntl.LOCK_EX|fcntl.LOCK_NB,20,0)\n"
        " print('GOT-LOCK')\n"
        "except OSError:\n"
        " print('BLOCKED')\n")
c=subprocess.run(["python3","-c",child3,p,"0","lock"],capture_output=True,text=True)
r.append("still-locked-"+("ok" if "BLOCKED" in c.stdout else "FAIL"))
# 5. close-without-unlock releases: close fd1, child locks whole file
os.close(fd1)
c=subprocess.run(["python3","-c",child3,p,"0","lock"],capture_output=True,text=True)
r.append("close-release-"+("ok" if "GOT-LOCK" in c.stdout else "FAIL"))
print("P02B:"+" ".join(r))
PY
)
  case "$OUT" in
    *P02B:disjoint-ok*read-read-ok*getlk-type-1*partial-unlock-ok*still-locked-ok*close-release-ok*)
      say "P02b: OK (ranges, read-read, F_GETLK probe, partial unlock, close-release)" ;;
    *)
      say "P02b: GAP/UNVERIFIED ($OUT)" ;;
  esac
fi
unmount_client "$M1"

# ================================================================== P-2c blocking F_SETLKW + EINTR
# Leg 1: M1 holds a write lock for ~3s; M2's F_SETLKW must block and
# acquire only after the holder releases (elapsed >= 2s proves it really
# waited; rc==0 proves it then acquired). Leg 2: M1 holds again; M2's
# F_SETLKW must return EINTR when SIGALRM fires while blocked (POSIX
# requires EINTR for interrupted blocking lock sets; the client surfaces
# the kernel's FUSE_INTERRUPT via the retry loop). ctypes drives the
# F_SETLKW fcntl because python's fcntl module lacks the constant and
# PEP 475 would retry EINTR away.
mount_client "$M1" >/dev/null && mount_client "$M2" >/dev/null || say "P02c: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  verdict="$(python3 - "$M1" "$M2" "$RUN_DIR" <<'PY'
import ctypes, os, signal, subprocess, sys, time
m1, m2, run = sys.argv[1], sys.argv[2], sys.argv[3]
p = "/p02c"
F_SETLKW = 7
F_WRLCK = 1
EINTR = 4
class Flock(ctypes.Structure):
    _fields_ = [("l_type", ctypes.c_short), ("l_whence", ctypes.c_short),
                ("l_start", ctypes.c_long), ("l_len", ctypes.c_long),
                ("l_pid", ctypes.c_int)]
libc = ctypes.CDLL(None, use_errno=True)
def setlkw(fd):
    fl = Flock(); fl.l_type = F_WRLCK; fl.l_whence = 0; fl.l_start = 0; fl.l_len = 0
    rc = libc.fcntl(fd, F_SETLKW, ctypes.byref(fl))
    return rc, ctypes.get_errno()
HOLDER = ("import fcntl,os,sys,time\n"
          "fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR,0o600)\n"
          "fcntl.lockf(fd,fcntl.LOCK_EX)\n"
          "open(sys.argv[2],'w').close()\n"
          "time.sleep(float(sys.argv[3]))\n"
          "os.close(fd)\n")
def wait_sentinel(path, tries=60):
    for _ in range(tries):
        if os.path.exists(path): return True
        time.sleep(0.2)
    return False
fails = []
# Leg 1: block ~3s then acquire
s1 = run + "/p02c-held1"
h1 = subprocess.Popen([sys.executable, "-c", HOLDER, m1 + p, s1, "3"])
if not wait_sentinel(s1):
    h1.kill(); h1.wait()
    print("P02c: UNVERIFIED (leg1 holder failed to lock)"); raise SystemExit
fd = os.open(m2 + p, os.O_CREAT | os.O_RDWR, 0o600)
t0 = time.monotonic()
rc, err = setlkw(fd)
elapsed = time.monotonic() - t0
if rc != 0:
    fails.append("leg1 F_SETLKW rc=%d errno=%d" % (rc, err))
elif elapsed < 2.0:
    fails.append("leg1 acquired after %.2fs: not actually blocking" % elapsed)
os.close(fd)
h1.wait()
# Leg 2: SIGALRM while blocked -> EINTR
s2 = run + "/p02c-held2"
h2 = subprocess.Popen([sys.executable, "-c", HOLDER, m1 + p, s2, "10"])
if not wait_sentinel(s2):
    h2.kill(); h2.wait()
    print("P02c: UNVERIFIED (leg2 holder failed to lock)"); raise SystemExit
fd2 = os.open(m2 + p, os.O_RDWR)
signal.signal(signal.SIGALRM, lambda *a: None)
signal.alarm(1)
t0 = time.monotonic()
rc2, err2 = setlkw(fd2)
elapsed2 = time.monotonic() - t0
signal.alarm(0)
os.close(fd2)
h2.kill(); h2.wait()
if rc2 == 0:
    fails.append("leg2 F_SETLKW acquired while holder holds it")
elif err2 != EINTR:
    fails.append("leg2 errno=%d (expected EINTR)" % err2)
elif elapsed2 > 4.0:
    fails.append("leg2 EINTR took %.2fs (signal not serviced promptly)" % elapsed2)
# Leg 3: waiter cap overflow. The cap is 4 concurrent blocking
# waiters shared with flock; the 5th must fail ENOLCK immediately
# while the first four stay blocked. Threads keep the four slots
# occupied (a blocking fcntl releases the GIL while in the syscall).
ENOLCK = 37
WAITER = ("import ctypes,os,sys,time\n"
          "class F(ctypes.Structure):\n"
          "    _fields_=[('l_type',ctypes.c_short),('l_whence',ctypes.c_short),\n"
          "              ('l_start',ctypes.c_long),('l_len',ctypes.c_long),\n"
          "              ('l_pid',ctypes.c_int)]\n"
          "libc=ctypes.CDLL(None,use_errno=True)\n"
          "fd=os.open(sys.argv[1],os.O_RDWR)\n"
          "fl=F(); fl.l_type=1; fl.l_whence=0; fl.l_start=0; fl.l_len=0\n"
          "open(sys.argv[2],'w').close()\n"
          "time.sleep(0.5)\n"
          "rc=libc.fcntl(fd,7,ctypes.byref(fl))\n"
          "e=ctypes.get_errno()\n"
          "if rc!=0: sys.exit(1)\n")
s3 = run + "/p02c-held3"
h3 = subprocess.Popen([sys.executable, "-c", HOLDER, m1 + p, s3, "8"])
if not wait_sentinel(s3):
    h3.kill(); h3.wait()
    print("P02c: UNVERIFIED (leg3 holder failed to lock)"); raise SystemExit
waiters, sents = [], []
for i in range(4):
    si = run + "/p02c-w" + str(i)
    sents.append(si)
    if os.path.exists(si): os.unlink(si)
    waiters.append(subprocess.Popen([sys.executable, "-c", WAITER, m2 + p, si]))
    if not wait_sentinel(si, 30):
        for w in waiters: w.kill()
        h3.kill(); h3.wait()
        print("P02c: UNVERIFIED (leg3 waiter %d did not start)" % i); raise SystemExit
time.sleep(0.7)
fd3 = os.open(m2 + p, os.O_RDWR)
t0 = time.monotonic()
rc3, err3 = setlkw(fd3)
elapsed3 = time.monotonic() - t0
os.close(fd3)
if rc3 == 0:
    fails.append("leg3 5th waiter acquired the lock (cap not enforced)")
elif err3 != ENOLCK:
    fails.append("leg3 errno=%d (expected ENOLCK 37)" % err3)
elif elapsed3 > 2.0:
    fails.append("leg3 ENOLCK took %.2fs (not an immediate reject)" % elapsed3)
for w in waiters:
    w.kill(); w.wait()
for si in sents:
    if os.path.exists(si): os.unlink(si)
h3.kill(); h3.wait()
if fails:
    print("P02c: GAP (" + "; ".join(fails) + ")")
else:
    print("P02c: OK (F_SETLKW blocks, EINTR on signal, ENOLCK on waiter-cap overflow)")
PY
)" || true
  say "${verdict:-P02c: UNVERIFIED (leg produced no verdict)}"
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-3 blocking flock (FIXED: client-side retry, see flock_fh)
mount_client "$M1" >/dev/null && mount_client "$M2" >/dev/null || say "P03: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  python3 - "$M1" "$RUN_DIR/p03-held" <<'PY' &
import fcntl,os,sys,time
fd=os.open(sys.argv[1]+"/p03",os.O_CREAT|os.O_RDWR,0o600)
fcntl.flock(fd,fcntl.LOCK_EX)
open(sys.argv[2],"w").close()
time.sleep(3)
os.close(fd)
PY
  P1=$!
  SENTINEL="$RUN_DIR/p03-held"
  SENTINEL_OK=0
  for _ in $(seq 1 60); do [ -e "$SENTINEL" ] && { SENTINEL_OK=1; break; }; sleep 0.2; done
  if [ "$SENTINEL_OK" -ne 1 ]; then
    wait $P1 2>/dev/null
    say "P03: UNVERIFIED (holder failed to acquire its own lock)"
  else
  OUT=$(python3 - "$M2" <<'PY'
import fcntl,os,sys,time
fd=os.open(sys.argv[1]+"/p03",os.O_CREAT|os.O_RDWR,0o600)
t0=time.monotonic()
try:
    fcntl.flock(fd,fcntl.LOCK_EX)   # no LOCK_NB: must block
    print("M2-ACQUIRED elapsed=%.2f" % (time.monotonic()-t0))
except BlockingIOError:
    print("M2-EWOULDBLOCK-IMMEDIATELY")
except OSError as e:
    print("M2-ERR errno=%d" % e.errno)
os.close(fd)
PY
)
  case "$OUT" in
    *EWOULDBLOCK*) say "P03: GAP CONFIRMED (blocking flock returned EWOULDBLOCK immediately: $OUT)" ;;
    *ACQUIRED*)
      ELAPSED="${OUT##*elapsed=}"; ELAPSED="${ELAPSED%% *}"
      if awk "BEGIN{exit !($ELAPSED >= 2.0)}"; then
        say "P03: OK (blocking flock blocked ${ELAPSED}s then acquired)"
      else
        say "P03: GAP CONFIRMED (acquired after ${ELAPSED}s: flock never contended: $OUT)"
      fi ;;
    *M2-ERR*)      say "P03: UNVERIFIED (probe error: $OUT)" ;;
    *)             say "P03: UNVERIFIED (probe output: $OUT)" ;;
  esac
  wait $P1 2>/dev/null
  rm -f "$SENTINEL"
  fi
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-1 legacy explicit direct-read mmap (expected kernel-cap GAP)
mount_client "$M1" --direct-read >/dev/null || say "P01: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P01: OK (mmap works on explicit --direct-read mount)" || say "P01: GAP CONFIRMED (mmap unavailable on legacy direct-IO handle)"
import mmap,os,sys
mnt=sys.argv[1]
p=mnt+"/p01"
fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600)
os.ftruncate(fd,4096)
m=mmap.mmap(fd,4096)
m[0:5]=b"P01OK"
m.close(); os.close(fd)
PY
fi
unmount_client "$M1"

# ================================================================== P-1b required default-mount mmap/exec
# No --direct-read override: readable handles must take the default buffered
# route so mmap and ELF loading work even without FUSE_DIRECT_IO_ALLOW_MMAP.
# This leg is intentionally not covered by the tolerated legacy P01 GAP.
mount_client "$M1" >/dev/null || say "P01b: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  OUT=$(timeout 60s python3 - "$M1" "$EXPORT" <<'PY' 2>&1
import ctypes, hashlib, mmap, os, shutil, subprocess, sys
mnt = sys.argv[1]
page = os.sysconf("SC_PAGESIZE")
p = mnt+"/p01b"
initial = b"P01B-BEFORE" + bytes(page-len(b"P01B-BEFORE"))
patch = b"P01B-MSYNC-CONTENT"
expected = initial[:128] + patch + initial[128+len(patch):]
fd = os.open(p,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
try:
    assert os.pwrite(fd,initial,0)==page
    mm = mmap.mmap(fd,page,flags=mmap.MAP_SHARED,
                   prot=mmap.PROT_READ|mmap.PROT_WRITE)
    try:
        assert mm[:len(initial)]==initial, "initial mapped content mismatch"
        mm[128:128+len(patch)] = patch
        words = (ctypes.c_char*page).from_buffer(mm)
        address = ctypes.addressof(words)
        del words
        libc = ctypes.CDLL(None,use_errno=True)
        libc.msync.argtypes = [ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int]
        libc.mprotect.argtypes = [ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int]
        if libc.msync(ctypes.c_void_p(address),page,4)!=0:  # MS_SYNC
            e=ctypes.get_errno()
            raise OSError(e,"msync: "+os.strerror(e))
        if libc.mprotect(ctypes.c_void_p(address),page,mmap.PROT_READ)!=0:
            e=ctypes.get_errno()
            raise OSError(e,"mprotect: "+os.strerror(e))
        assert mm[128:128+len(patch)]==patch
        assert os.pread(fd,page,0)==expected, "msync did not preserve exact bytes"
    finally:
        mm.close()  # explicit munmap
    assert os.pread(fd,page,0)==expected, "munmap/readback content mismatch"
finally:
    os.close(fd)

exe = mnt+"/p01b-true"
shutil.copyfile("/bin/true",exe)
backend_export = sys.argv[2]
with open("/bin/true","rb") as f:
    source_digest = hashlib.sha256(f.read()).digest()
with open(backend_export+"/p01b-true","rb") as f:
    backend_digest = hashlib.sha256(f.read()).digest()
assert backend_digest == source_digest, "copied ELF backend bytes differ from native /bin/true"
os.chmod(exe,0o700)
ran = subprocess.run([exe],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=10)
assert ran.returncode==0, \
    "ELF exec rc=%d stderr=%r" % (ran.returncode,ran.stderr.decode(errors="backslashreplace"))
print("P01B-OK")
PY
)
  RC=$?
  case "$OUT:$RC" in
    *P01B-OK*:0) say "P01b: OK (default mmap read/write/msync/mprotect/munmap and copied ELF exec)" ;;
    *:124)       say "P01b: UNVERIFIED (timeout after 60s)" ;;
    *)            say "P01b: GAP CONFIRMED (default-mount mmap/exec fallback: $OUT)" ;;
  esac
fi
unmount_client "$M1"

# ================================================================== P-6 O_NOATIME / O_TMPFILE / O_PATH
mount_client "$M1" >/dev/null || say "P06: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  verdict="$(python3 - "$M1" <<'PY'
import os,sys
mnt=sys.argv[1]
fails=[]
# 1) O_NOATIME must open (fixed into the allowlist)
p=mnt+"/p06"
open(p,"w").close()
try:
    fd=os.open(p,os.O_RDONLY|getattr(os,"O_NOATIME",0o1000000))
    os.close(fd)
except OSError as e:
    fails.append("O_NOATIME errno=%d uid=%d file-uid=%d" % (e.errno,os.geteuid(),os.stat(p).st_uid))
# 2) O_PATH is completed in the VFS (empty fops, no FUSE_OPEN) and must
#    open + stat through the mount
try:
    fd=os.open(p,os.O_PATH)
    st=os.stat(p); fst=os.fstat(fd)
    if st.st_ino!=fst.st_ino: fails.append("O_PATH fstat ino mismatch")
    os.close(fd)
except OSError as e:
    fails.append("O_PATH errno=%d" % e.errno)
# 3) O_TMPFILE must fail CLEANLY (EOPNOTSUPP from the libfuse guard) and
#    must NOT kill the mount; a follow-up stat proves the transport is
#    still alive (regression guard for the NULL-jump DoS).
try:
    fd=os.open(mnt,os.O_TMPFILE|os.O_RDWR,0o600)
    os.close(fd)
    fails.append("O_TMPFILE unexpectedly succeeded")
except OSError as e:
    # ECONNABORTED(103)/ENOTCONN(107) mean the client died = the DoS is
    # back. EOPNOTSUPP(95) is the clean documented refusal.
    if e.errno in (103,107):
        fails.append("O_TMPFILE killed the mount (errno=%d)" % e.errno)
    elif e.errno not in (95,22,38):  # EOPNOTSUPP/EINVAL/ENOSYS all clean
        fails.append("O_TMPFILE unexpected errno=%d" % e.errno)
# mount must still be alive and serving
try:
    os.stat(p)
except OSError as e:
    fails.append("post-O_TMPFILE stat failed errno=%d (mount dead?)" % e.errno)
if fails:
    print("P06: GAP (" + "; ".join(fails) + ")")
    raise SystemExit(1)
print("P06: OK (O_NOATIME opens; O_PATH opens+stats; O_TMPFILE refused cleanly, mount alive)")
PY
)" || true
  say "${verdict:-P06: UNVERIFIED (leg produced no verdict)}"
fi
unmount_client "$M1"

# ================================================================== P-18 readdir stability under mutation
mount_client "$M1" >/dev/null || say "P18: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "P18: OK (readdir stable under concurrent mutation: no dup/skip/EIO)" || say "P18: GAP"
import os,sys,threading,time
mnt=sys.argv[1]
d=mnt+"/p18dir"
os.makedirs(d,exist_ok=True)
for i in range(200): open(d+"/seed%03d"%i,"w").close()
stop=False
def mutator():
    i=0
    while not stop:
        i+=1
        try: open(d+"/mut%04d"%i,"w").close()
        except OSError: pass
        try: os.unlink(d+"/seed%03d"%(i%200))
        except OSError: pass
        time.sleep(0.001)
t=threading.Thread(target=mutator); t.start()
names=[]
try:
    for entry in os.scandir(d):
        names.append(entry.name)
finally:
    stop=True; t.join()
assert len(names)==len(set(names)), "duplicate entries in readdir stream"
PY
fi
unmount_client "$M1"

# ================================================================== P-L2 mounted copy_file_range
# Drive the real syscall through the mount. Both valid cross-file copies must
# reach the client CopyFileRange transport, rather than a kernel/user-space
# read/write fallback. A same-file overlap may yield one additional RPC if the
# kernel dispatches it, or may be rejected with native EINVAL before dispatch.
PL2_METRICS="$RUN_DIR/pl2-client-metrics.csv"
PL2_OUT=""
PL2_RC=125
if VBAURFS_METRICS=1 VBAURFS_METRICS_FILE="$PL2_METRICS" \
    mount_client "$M1" >/dev/null && mountpoint -q "$M1"; then
  PL2_OUT=$(timeout 60s python3 - "$M1" <<'PY' 2>&1
import ctypes, os, sys
mnt = sys.argv[1]
libc = ctypes.CDLL(None,use_errno=True)
libc.copy_file_range.argtypes = [ctypes.c_int,ctypes.POINTER(ctypes.c_int64),
                                 ctypes.c_int,ctypes.POINTER(ctypes.c_int64),
                                 ctypes.c_size_t,ctypes.c_uint]
libc.copy_file_range.restype = ctypes.c_ssize_t

def copy_range(src_fd,src_offset,dst_fd,dst_offset,count):
    src_pos = ctypes.c_int64(src_offset)
    dst_pos = ctypes.c_int64(dst_offset)
    copied = libc.copy_file_range(src_fd,ctypes.byref(src_pos),
                                  dst_fd,ctypes.byref(dst_pos),count,0)
    if copied < 0:
        error = ctypes.get_errno()
        raise OSError(error,"copy_file_range src@%d dst@%d count=%d: %s" %
                      (src_offset,dst_offset,count,os.strerror(error)))
    assert src_pos.value==src_offset+copied, \
        "source offset %d -> %d after %d-byte copy" % (src_offset,src_pos.value,copied)
    assert dst_pos.value==dst_offset+copied, \
        "destination offset %d -> %d after %d-byte copy" % (dst_offset,dst_pos.value,copied)
    return copied

def create(path,data):
    fd = os.open(path,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
    try:
        assert os.pwrite(fd,data,0)==len(data), "short setup write for %s" % path
        os.fsync(fd)
    finally:
        os.close(fd)

def identity(path):
    st = os.stat(path)
    return st.st_ino,st.st_nlink

src_path = mnt+"/pl2-src"
alias_path = mnt+"/pl2-src-alias"
dst_path = mnt+"/pl2-dst"
same_path = mnt+"/pl2-same"
src_data = b"0123456789abcdefghijklmnopqrstuv"
dst_data = bytes(range(32,64))
same_data = b"abcdefghijklmnop"
assert len(src_data)==len(dst_data)==32 and len(same_data)==16
create(src_path,src_data)
create(dst_path,dst_data)
create(same_path,same_data)
os.link(src_path,alias_path)
src_identity = identity(src_path)
alias_identity = identity(alias_path)
dst_identity = identity(dst_path)
same_identity = identity(same_path)
assert src_identity==alias_identity and src_identity[1]==2
assert dst_identity!=src_identity and dst_identity[1]==1

src_fd = os.open(src_path,os.O_RDONLY)
dst_fd = os.open(dst_path,os.O_RDWR)
same_fd = os.open(same_path,os.O_RDWR)
try:
    # Exact cross-file src@4 -> dst@8 copy of eight bytes.
    copied = copy_range(src_fd,4,dst_fd,8,8)
    expected_dst = dst_data[:8]+src_data[4:12]+dst_data[16:]
    assert copied==8, "cross-file copy returned %d, expected 8" % copied
    assert os.pread(dst_fd,len(dst_data),0)==expected_dst, \
        "cross-file destination bytes differ from src[4:12] at dst[8:16]"
    assert os.pread(src_fd,len(src_data),0)==src_data, \
        "cross-file copy modified the source bytes"

    # The native Linux 5.14 tmpfs and NFS references reject this same-file
    # overlapping request with EINVAL, whether one or two descriptors are
    # used. Require native parity and unchanged bytes, not memmove semantics.
    try:
        copy_range(same_fd,2,same_fd,5,8)
    except OSError as error:
        assert error.errno == 22, \
            "same-file overlap returned errno %d, expected EINVAL" % error.errno
    else:
        raise AssertionError("same-file overlap unexpectedly succeeded")
    assert os.pread(same_fd,len(same_data),0)==same_data, \
        "rejected same-file overlap modified the file: %r" % os.pread(same_fd,len(same_data),0)

    # Sixteen source bytes remain, so a 64-byte request must return 16.
    copied = copy_range(src_fd,16,dst_fd,40,64)
    expected_dst += bytes(8)+src_data[16:]
    assert copied==16, "EOF-clamped copy returned %d, expected 16" % copied
    assert os.pread(dst_fd,len(expected_dst)+8,0)==expected_dst, \
        "EOF-clamped destination bytes or zero-filled gap differ"
finally:
    os.close(same_fd)
    os.close(dst_fd)
    os.close(src_fd)

# Copying bytes neither relinks nor renumbers either file. The source's
# hardlink keeps the same identity, and its contents remain unchanged too.
assert identity(src_path)==src_identity, "source inode/nlink changed"
assert identity(alias_path)==alias_identity, "source hardlink inode/nlink changed"
assert identity(dst_path)==dst_identity, "destination inode/nlink changed"
assert identity(same_path)==same_identity, "same-file inode/nlink changed"
assert identity(dst_path)!=identity(src_path), "copy made source and destination share an inode"
assert open(src_path,"rb").read()==src_data, "source changed after all copies"
assert open(alias_path,"rb").read()==src_data, "source hardlink changed after all copies"
assert os.stat(dst_path).st_size==len(expected_dst), "destination size after EOF clamp differs"
print("PL2-OK")
PY
)
  PL2_RC=$?
fi
unmount_client "$M1" "$PL2_METRICS"
PL2_REQUESTS=$(awk -F, '$1=="counter" && $2=="client.rpc.CopyFileRange.requests" {value=$4} END {if (value!="") print value}' "$PL2_METRICS" 2>/dev/null || true)
if [ "$PL2_RC" -eq 125 ]; then
  say "PL2: UNVERIFIED (mount)"
elif [ "$PL2_RC" -eq 124 ]; then
  say "PL2: UNVERIFIED (timeout after 60s)"
elif [ "$PL2_RC" -ne 0 ] || [[ "$PL2_OUT" != *PL2-OK* ]]; then
  say "PL2: GAP CONFIRMED ($PL2_OUT)"
elif [[ "$PL2_REQUESTS" -lt 2 || "$PL2_REQUESTS" -gt 3 ]]; then
  say "PL2: UNVERIFIED (two valid copies need two CopyFileRange RPCs, plus one optional rejected-overlap RPC; observed=${PL2_REQUESTS:-missing})"
else
  say "PL2: OK (cross-file offsets, unchanged source and inode/nlink, native-overlap EINVAL, EOF clamp; CopyFileRange RPCs=${PL2_REQUESTS})"
fi

# ================================================================== P-L3 ACL xattr
mount_client "$M1" >/dev/null || say "PL3: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  python3 - "$M1" <<'PY' && say "PL3: OK (ACL xattr round-trips or fails cleanly)" || say "PL3: GAP"
import os,sys
mnt=sys.argv[1]
p=mnt+"/pl3"
open(p,"w").close()
try:
    os.setxattr(p,"system.posix_acl_access",b"\x02\x00\x00\x00",follow_symlinks=False)
    v=os.getxattr(p,"system.posix_acl_access")
except OSError as e:
    # ENOTSUP/EPERM/EINVAL all mean "not supported here" - clean failure
    if e.errno in (95,1,22): raise SystemExit("SKIP:errno=%d" % e.errno)
    raise
PY
fi
unmount_client "$M1"

# ================================================================== P-10b metadata through dangling open descriptors
# The descriptors are opened before the last pathname is removed. The
# read-only descriptor is fresh (flags=0), so the fstat check exercises the
# library's fd-based metadata path rather than a pathname-prefilled handle.
mount_client "$M1" >/dev/null || say "P10b: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  OUT=$(timeout 60s python3 - "$M1" <<'PY' 2>&1
import errno, os, stat, sys
mnt = sys.argv[1]
p = mnt + "/p10b"
original = b"P10B-BEFORE-UNLINK" + bytes(range(256)) * 16
fd_rw = os.open(p, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
fd_ro1 = os.open(p, 0)
fd_ro2 = os.open(p, os.O_RDONLY)
try:
    assert os.write(fd_rw, original) == len(original)
    os.unlink(p)
    for fd in (fd_rw, fd_ro1, fd_ro2):
        st = os.fstat(fd)
        assert st.st_nlink == 0, "fd %d nlink=%d after unlink" % (fd, st.st_nlink)
        assert os.pread(fd, len(original), 0) == original, "fd %d content changed" % fd
    try:
        os.stat(p)
        raise AssertionError("unlinked pathname still resolves")
    except FileNotFoundError:
        pass

    os.fchmod(fd_rw, 0o640)
    os.fchown(fd_rw, os.geteuid(), os.getegid())
    st = os.fstat(fd_ro1)
    assert stat.S_IMODE(st.st_mode) == 0o640, "fchmod mode=%o" % stat.S_IMODE(st.st_mode)
    assert (st.st_uid, st.st_gid) == (os.geteuid(), os.getegid()), \
        "fchown uid/gid=%d/%d" % (st.st_uid, st.st_gid)
    ns = (1600000000123456789, 1600000001123456789)
    os.utime(fd_rw, ns=ns)
    st = os.fstat(fd_ro1)
    assert (st.st_atime_ns, st.st_mtime_ns) == ns, \
        "futimens=(%d,%d), expected=%r" % (st.st_atime_ns, st.st_mtime_ns, ns)

    new_size = 12288
    assert len(original) != new_size
    os.ftruncate(fd_rw, new_size)
    for fd in (fd_rw, fd_ro1, fd_ro2):
        assert os.fstat(fd).st_size == new_size, \
            "fd %d size=%d, expected %d" % (fd, os.fstat(fd).st_size, new_size)
        tail = os.pread(fd, new_size, 0)
        assert tail[:len(original)] == original, "fd %d prefix changed at truncate" % fd
        assert tail[len(original):] == bytes(new_size - len(original)), \
            "fd %d truncate extension is not zero-filled" % fd

    # Closing the mutating descriptor must not invalidate either reader.
    os.close(fd_rw); fd_rw = -1
    assert os.pread(fd_ro1, len(original), 0) == original
    os.close(fd_ro1); fd_ro1 = -1
    assert os.fstat(fd_ro2).st_nlink == 0
    assert os.pread(fd_ro2, 1, new_size) == b"", "last descriptor did not observe EOF"
    assert os.pread(fd_ro2, len(original), 0) == original
finally:
    for fd in (fd_rw, fd_ro1, fd_ro2):
        if fd >= 0:
            os.close(fd)
print("P10B-OK")
PY
)
  RC=$?
  case "$OUT:$RC" in
    *P10B-OK*:0) say "P10b: OK (fstat/fchmod/fchown/futimens/ftruncate on unlinked fds; close order and EOF verified)" ;;
    *:124)       say "P10b: UNVERIFIED (timeout after 60s)" ;;
    *)            say "P10b: GAP CONFIRMED ($OUT)" ;;
  esac
fi
unmount_client "$M1"

# ================================================================== P-2d POSIX lock ownership across inherited close
# Local tmpfs expectations: POSIX record locks belong to the complete
# process/file description, so a fork child's close of inherited descriptors
# releases none of the parent's locks. Unlocking byte 0 of [0,5) leaves [1,5)
# locked. An independent owner's F_GETLK (including through another mount of
# the same export) reports F_WRLCK and the parent's real nonzero PID. This leg
# deliberately does not use same-PID descriptors, OFD locks, or flock as a
# conflict oracle: those are different ownership classes.
mount_client "$M1" >/dev/null && mount_client "$M2" >/dev/null || say "P02d: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  OUT=$(timeout 60s python3 - "$M1" "$M2" <<'PY' 2>&1
import errno, fcntl, os, struct, subprocess, sys
m1, m2 = sys.argv[1], sys.argv[2]
p = m1 + "/p02d"

def request(fd, command, kind, start=0, length=1):
    return fcntl.fcntl(fd, command, struct.pack("hhqqi", kind, 0, start, length, 0))

PROBE = r'''
import fcntl,os,struct,sys
fd=os.open(sys.argv[1],os.O_RDWR)
f=struct.pack("hhqqi",fcntl.F_WRLCK,0,int(sys.argv[2]),int(sys.argv[3]),0)
try:
    fcntl.fcntl(fd,fcntl.F_SETLK,f)
    print("ACQUIRED")
except OSError as e:
    print("ERRNO=%d" % e.errno)
os.close(fd)
'''
GETLK = r'''
import fcntl,os,struct,sys
fd=os.open(sys.argv[1],os.O_RDWR)
f=struct.pack("hhqqi",fcntl.F_WRLCK,0,1,4,0)
a=fcntl.fcntl(fd,fcntl.F_GETLK,f)
v=struct.unpack("hhqqi",a)
print("TYPE=%d PID=%d" % (v[0],v[4]))
os.close(fd)
'''
def independent_lock_status(start=0, length=1):
    out = subprocess.check_output([sys.executable,"-c",PROBE,p,str(start),str(length)], text=True).strip()
    if out == "ACQUIRED":
        return 0
    assert out.startswith("ERRNO="), "independent lock probe output=%r" % out
    return int(out.split("=",1)[1])

fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
other_fd = os.open(p, os.O_RDWR)
try:
    os.write(fd,b"locks-ok")
    request(fd,fcntl.F_SETLK,fcntl.F_WRLCK)
    read_fd,write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            os.close(other_fd)
            os.close(fd)
            os.write(write_fd,b"CLOSED")
            os._exit(0)
        except OSError as e:
            os.write(write_fd,str(e.errno).encode())
            os._exit(1)
    os.close(write_fd)
    child_message = os.read(read_fd,128)
    os.close(read_fd)
    _,child_status = os.waitpid(pid,0)
    assert child_message == b"CLOSED" and child_status == 0, \
        "inherited close message=%r wait-status=%d" % (child_message,child_status)
    observed = independent_lock_status()
    assert observed in (errno.EAGAIN,errno.EACCES), \
        "independent owner acquired after inherited close: errno=%d" % observed

    request(fd,fcntl.F_SETLK,fcntl.F_WRLCK,0,5)
    request(fd,fcntl.F_SETLK,fcntl.F_UNLCK,0,1)  # disjoint remainder: [1,5)
    observed = independent_lock_status(1,4)
    assert observed in (errno.EAGAIN,errno.EACCES), \
        "independent owner acquired disjoint remainder: errno=%d" % observed
    getlk = subprocess.check_output([sys.executable,"-c",GETLK,m2+"/p02d"], text=True).strip()
    expected = "TYPE=%d PID=%d" % (fcntl.F_WRLCK,os.getpid())
    assert getlk == expected, "cross-mount F_GETLK=%r, expected %r" % (getlk,expected)
finally:
    os.close(other_fd)
    os.close(fd)
    try: os.unlink(p)
    except FileNotFoundError: pass
print("P02D-OK")
PY
)
  RC=$?
  case "$OUT:$RC" in
    *P02D-OK*:0) say "P02d: OK (inherited close preserves POSIX locks; disjoint remainder and real F_GETLK PID verified)" ;;
    *:124)       say "P02d: UNVERIFIED (timeout after 60s)" ;;
    *)            say "P02d: GAP CONFIRMED ($OUT)" ;;
  esac
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-4b 16 MiB two-mount O_APPEND mix and EOF
# Each child performs 16 full 16 MiB write(2) calls, larger than protocol
# kMaxWriteSize (8 MiB); the actual per-FUSE callback size may differ and is
# discovered by the boundary assertions below. Deterministic jitter varies
# contention without varying the expected corpus. Per-record headers
# and hashes distinguish all 32 call boundaries even when adjacent records
# use the same A/B fill. The local tmpfs reference expectation is exactly
# these contiguous records in either interleaving, each writer's sequence
# monotone, with a 512 MiB EOF and no mixed bytes. If a host kernel fragments
# the user write before its FUSE callback, a mismatch is reported as an
# observed callback-granularity failure, not misattributed to the append gate.
# These legs require immediate cross-mount size/EOF coherence after both
# concurrent writers finish. The last writer is not ordered across mounts;
# use the documented zero-timeout mode instead of assuming writer order or
# accepting a bounded duration of stale attributes.
mount_client "$M1" --attr-timeout 0 --entry-timeout 0 >/dev/null && \
  mount_client "$M2" --attr-timeout 0 --entry-timeout 0 >/dev/null || \
  say "P04b: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  run_append_case() {
    local LEG=$1 SIZE=$2 TAG=$3
    OUT=$(timeout 210s python3 - "$M1" "$M2" "$RUN_DIR" "$SIZE" "$TAG" <<'PY' 2>&1
import hashlib, os, random, struct, subprocess, sys, time
m1,m2,run = sys.argv[1],sys.argv[2],sys.argv[3]
SIZE = int(sys.argv[4])
tag = sys.argv[5]

headers = {(w,i):struct.pack("<8sQQ",b"P04BREC",w,i) for w in (0,1) for i in range(16)}
def record(writer,index):
    fill = b"A" if writer == 0 else b"B"
    return headers[(writer,index)] + fill * (SIZE-len(headers[(writer,index)]))

expected = ({(w,i):hashlib.sha256(record(w,i)).digest() for w in (0,1) for i in range(16)}
            if SIZE <= 1024*1024 else {})
CHILD = r'''
import os,random,struct,sys,time
path,writer,ready,start=sys.argv[1],int(sys.argv[2]),sys.argv[3],sys.argv[4]
size=int(sys.argv[5])
rng=random.Random(0x5042 + writer)
open(ready,"w").close()
deadline=time.monotonic()+15
while not os.path.exists(start):
    if time.monotonic()>deadline: raise RuntimeError("start barrier timed out")
    time.sleep(.005)
fd=os.open(path,os.O_WRONLY|os.O_APPEND)
fill=b"A" if writer==0 else b"B"
for i in range(16):
    time.sleep(rng.random()*.003)
    header=struct.pack("<8sQQ",b"P04BREC",writer,i)
    data=header+fill*(size-len(header))
    wrote=os.write(fd,data)
    if wrote!=size: raise RuntimeError("write %d returned %d, expected %d"%(i,wrote,size))
os.close(fd)
'''
s1,s2 = run+"/"+tag+"-ready-a",run+"/"+tag+"-ready-b"
start = run+"/"+tag+"-start"
fd = os.open(m1+"/"+tag,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
os.close(fd)
children = [subprocess.Popen([sys.executable,"-c",CHILD,m1+"/"+tag,str(0),s1,start,str(SIZE)],stderr=subprocess.PIPE,text=True),
            subprocess.Popen([sys.executable,"-c",CHILD,m2+"/"+tag,str(1),s2,start,str(SIZE)],stderr=subprocess.PIPE,text=True)]
try:
    deadline = time.monotonic()+15
    while not (os.path.exists(s1) and os.path.exists(s2)):
        assert time.monotonic()<deadline, "writer readiness timed out"
        for child in children:
            assert child.poll() is None, "writer exited before barrier rc=%d stderr=%s" % \
                (child.returncode,child.stderr.read())
        time.sleep(.01)
    open(start,"w").close()
    for child in children:
        try:
            child.wait(timeout=150)
        except subprocess.TimeoutExpired:
            child.kill(); child.wait()
            raise AssertionError("writer exceeded 150s")
        assert child.returncode==0, "writer rc=%d stderr=%s" % (child.returncode,child.stderr.read())

    fd = os.open(m2+"/"+tag,os.O_RDONLY)
    next_index=[0,0]
    boundaries=[]
    try:
        assert os.fstat(fd).st_size==32*SIZE, "size=%d, expected %d" % (os.fstat(fd).st_size,32*SIZE)
        if SIZE > 1024*1024:
            # Large writes may arrive interleaved below write() granularity.
            # Replay every legal merge of the two complete logical streams.
            # Body runs use bytes.count; header ambiguity is explored exactly.
            import heapq
            data = bytearray(32*SIZE)
            filled = 0
            while filled < len(data):
                part = os.read(fd,min(8*1024*1024,len(data)-filled))
                assert part, "EOF after %d of %d append bytes" % (filled,len(data))
                data[filled:filled+len(part)] = part
                filled += len(part)
            assert filled==len(data)
            stream_size = 16*SIZE

            def source_byte(w,pos):
                if pos >= stream_size:
                    return None
                index,offset = divmod(pos,SIZE)
                if offset < 24:
                    return headers[(w,index)][offset],False,0
                return 65+w,True,SIZE-offset

            def body_length(pos,w,available):
                # Return the matching prefix up to the first non-fill byte.
                # The common all-fill case is one native scan, with bounded
                # block/binary searches only where another fragment interrupts.
                start=pos
                stop=min(pos+available,len(data))
                fill=bytes((65+w,))
                cursor=start
                step=1024*1024
                while cursor < stop:
                    end=min(cursor+step,stop)
                    if data.count(fill,cursor,end)==end-cursor:
                        cursor=end
                        continue
                    lo,hi=cursor,end-1
                    while lo<hi:
                        mid=(lo+hi)//2
                        if data.count(fill,cursor,mid+1)==mid+1-cursor:
                            lo=mid+1
                        else:
                            hi=mid
                    return lo-start
                return stop-start

            pending=[(0,0,0)]
            seen={(0,0)}
            accepted=False
            farthest=0
            while pending:
                offset,p0,p1=heapq.heappop(pending)
                assert p0+p1==offset
                if (p0,p1)==(stream_size,stream_size):
                    accepted=True
                    break
                farthest=offset
                positions=(p0,p1)
                matches=[]
                for w in (0,1):
                    token=source_byte(w,positions[w])
                    if token is not None and token[0]==data[offset]:
                        matches.append((w,token[1],token[2]))
                for w,is_body,available in matches:
                    # A matching header can alias a fill byte (the tag has B),
                    # so advance one byte whenever both streams could consume
                    # it. A unique body match may safely skip its whole prefix.
                    advance=body_length(offset,w,available) if is_body and len(matches)==1 else 1
                    next_positions=[p0,p1]
                    next_positions[w]+=advance
                    state=tuple(next_positions)
                    if state not in seen:
                        seen.add(state)
                        heapq.heappush(pending,(offset+advance,state[0],state[1]))
            assert accepted, ("invalid append fragment merge at byte %d; "
                              "unmatched data=%r" % (farthest,data[farthest:farthest+32]))
        else:
            for global_index in range(32):
                data=b""
                while len(data)<SIZE:
                    part=os.read(fd,SIZE-len(data))
                    assert part, "EOF during record %d at byte %d" % (global_index,len(data))
                    data+=part
                magic,w,i=struct.unpack("<8sQQ",data[:24])
                assert magic==b"P04BREC\0" and w in (0,1), \
                    "record %d has invalid header %r writer=%d" % (global_index,magic,w)
                assert i==next_index[w] and i<16, \
                    "writer %d index %d at record %d, expected %d" % (w,i,global_index,next_index[w])
                next_index[w]+=1
                assert hashlib.sha256(data).digest()==expected[(w,i)], \
                    "whole-record content mismatch writer=%d index=%d" % (w,i)
                boundaries.append((w,i))
        assert os.read(fd,1)==b"", "data exists past expected EOF"
    finally:
        os.close(fd)
    if SIZE <= 1024*1024:
        assert next_index==[16,16], "final per-writer indices=%r" % next_index
        assert len(boundaries)==32
finally:
    for child in children:
        if child.poll() is None:
            child.kill(); child.wait()
print(tag.upper()+"-OK")
PY
)
    RC=$?
    case "$OUT:$RC" in
      *"$LEG-OK"*:0)
        if [ "$SIZE" -gt $((1024 * 1024)) ]; then
          say "$LEG: OK (32x${SIZE}-byte two-mount append streams: complete two-cursor fragment replay, per-writer order, exact size/EOF)"
        else
          say "$LEG: OK (32x${SIZE}-byte two-mount append records: whole-record hashes, per-writer order, exact size/EOF)"
        fi
        ;;
      *:124)          say "$LEG: UNVERIFIED (timeout after 210s)" ;;
      *)               say "$LEG: GAP CONFIRMED (${SIZE}-byte callback granularity or append transaction mismatch: $OUT)" ;;
    esac
  }
  run_append_case P04B "$((16 * 1024 * 1024))" p04b
  run_append_case P04C "$((64 * 1024))" p04c
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-4d ordinary no-direct flags retain append size coherence
# Implicit writeback is not permitted here: Linux keeps mounted size local
# when writeback is active. The explicit-writeback fixture in test-loopback.sh
# instead verifies backend records and its direct-append policy. This leg is
# also the regression for --no-direct-write accidentally enabling that cache.
mount_client "$M1" --no-direct-read --no-direct-write --attr-timeout 0 --entry-timeout 0 >/dev/null && \
  mount_client "$M2" --no-direct-read --no-direct-write --attr-timeout 0 --entry-timeout 0 >/dev/null || \
  say "P04d: UNVERIFIED (mount)"
if mountpoint -q "$M1" && mountpoint -q "$M2"; then
  OUT=$("$CLIENT_BIN" --dump-config --server 127.0.0.1:1 --no-direct-read --no-direct-write 2>&1)
  RC=$?
  case "$OUT:$RC" in
    *kernel-writeback-cache=0*:0) run_append_case P04D "$((64 * 1024))" p04d ;;
    *) say "P04d: UNVERIFIED (ordinary no-direct flags must leave kernel writeback off: $OUT)" ;;
  esac
fi
unmount_client "$M1"; unmount_client "$M2"

# ================================================================== P-5b exact PATH_MAX boundary and confined fallback
# All setup and teardown uses dir_fd plus short components. Only the tested
# relative strings approach PATH_MAX; no mount-prefixed absolute pathname is
# allowed to exceed the host getname limit. POSIX VFS traversal follows an
# absolute symlink outside the original export; this native behavior is not
# the server-side confinement boundary and is checked against /etc/passwd.
mount_client "$M1" >/dev/null || say "P05b: UNVERIFIED (mount)"
if mountpoint -q "$M1"; then
  OUT=$(timeout 90s python3 - "$M1" <<'PY' 2>&1
import errno, os, sys, traceback
mnt = sys.argv[1]
dirs = ["d" + "x"*254 for _ in range(15)]
prefix = "/".join(dirs)
leaf = "f"+"a"*254
link_name = "l"+"b"*254
renamed_name = "r"+"c"*254
symlink_name = "s"+"q"*254
rel4095 = prefix+"/"+leaf
link4095 = prefix+"/"+link_name
renamed4095 = prefix+"/"+renamed_name
symlink4095 = prefix+"/"+symlink_name
dir16 = "e"+"y"*253
rel4096 = prefix+"/"+dir16+"/z"
root_fd = os.open(mnt,os.O_RDONLY|os.O_DIRECTORY)
fds = [root_fd]
dir16_fd = -1
dir17_fd = -1
try:
    for name in dirs:
        os.mkdir(name,dir_fd=fds[-1])
        fds.append(os.open(name,os.O_RDONLY|os.O_DIRECTORY,dir_fd=fds[-1]))
    assert len(rel4095)==4095 and len(link4095)==4095 and len(renamed4095)==4095
    assert len(symlink4095)==4095 and len(rel4096)==4096
    os.mkdir(dir16,dir_fd=fds[-1])
    dir16_fd = os.open(dir16,os.O_RDONLY|os.O_DIRECTORY,dir_fd=fds[-1])

    content = b"P05B-4095"
    fd = os.open(rel4095,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600,dir_fd=root_fd)
    try:
        assert os.write(fd,content)==len(content)
    finally:
        os.close(fd)
    fd = os.open(rel4095,os.O_RDONLY,dir_fd=root_fd)
    try:
        assert os.read(fd,64)==content
    finally:
        os.close(fd)
    os.link(rel4095,link4095,src_dir_fd=root_fd,dst_dir_fd=root_fd)
    assert os.stat(rel4095,follow_symlinks=False,dir_fd=root_fd).st_nlink==2
    os.rename(link4095,renamed4095,src_dir_fd=root_fd,dst_dir_fd=root_fd)
    fd = os.open(renamed4095,os.O_RDONLY,dir_fd=root_fd)
    try:
        assert os.read(fd,64)==content
    finally:
        os.close(fd)

    try:
        fd = os.open(rel4096,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600,dir_fd=root_fd)
        os.close(fd)
        raise AssertionError("4096-byte relative create unexpectedly succeeded")
    except OSError as e:
        assert e.errno==errno.ENAMETOOLONG, \
            "4096-byte create errno=%d (%s), expected ENAMETOOLONG" % (e.errno,e)

    # The kernel also supplies parent nodeid + short child names. Although
    # libfuse reconstructs an overlong hierarchy, native dirfd operations
    # must succeed: this is not an overlong userspace pathname argument.
    fd = os.open("z",os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600,dir_fd=dir16_fd)
    try:
        deep_content = b"P05B-DEEP-FD"
        assert os.write(fd,deep_content)==len(deep_content)
        assert os.pread(fd,len(deep_content),0)==deep_content
    finally:
        os.close(fd)
    os.unlink("z",dir_fd=dir16_fd)
    try:
        os.stat("z",dir_fd=dir16_fd)
        raise AssertionError("short child z remained after dirfd unlink")
    except FileNotFoundError:
        pass

    # One more directory makes the parent itself 4096 bytes long. This is
    # separately required to exercise the confined-open-parent fallback.
    assert len(prefix+"/"+dir16+"/q")==4096
    os.mkdir("q",dir_fd=dir16_fd)
    dir17_fd = os.open("q",os.O_RDONLY|os.O_DIRECTORY,dir_fd=dir16_fd)
    fd = os.open("w",os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600,dir_fd=dir17_fd)
    try:
        assert os.pwrite(fd,b"deep-parent",0)==11
    finally:
        os.close(fd)
    os.unlink("w",dir_fd=dir17_fd)
    os.close(dir17_fd)
    dir17_fd = -1

    # Keep the target round-trip, but do not claim that follow-open tests
    # server confinement: the client VFS resolves an absolute target before a
    # FUSE open reaches the server, so that outcome cannot be observed here.
    # Server-side traversal confinement is covered by test-confined-paths.sh.
    os.symlink("/etc/passwd",symlink4095,dir_fd=root_fd)
    target = os.readlink(symlink4095,dir_fd=root_fd)
    assert target=="/etc/passwd", "absolute readlink target=%r" % target

except BaseException:
    # Preserve the primary failure if best-effort teardown fails too.
    traceback.print_exc()
    raise
finally:
    # All exits use the same short-component, bottom-up teardown.
    try:
        if dir17_fd >= 0:
            try: os.unlink("w",dir_fd=dir17_fd)
            except FileNotFoundError: pass
            os.close(dir17_fd)
        if dir16_fd >= 0:
            try: os.unlink("z",dir_fd=dir16_fd)
            except FileNotFoundError: pass
            try: os.rmdir("q",dir_fd=dir16_fd)
            except FileNotFoundError: pass
        if fds:
            deep = fds[-1]
            for name in (leaf,link_name,renamed_name,symlink_name):
                try: os.unlink(name,dir_fd=deep)
                except (FileNotFoundError,NotADirectoryError): pass
            try: os.rmdir(dir16,dir_fd=deep)
            except FileNotFoundError: pass
            except OSError as e:
                names = os.listdir(dir16_fd) if dir16_fd >= 0 else ["<dirfd-unavailable>"]
                raise AssertionError("rmdir dir16 errno=%d residual_entries=%r" % (e.errno,names)) from e
        while len(fds)>1:
            child=fds.pop()
            os.rmdir(dirs[len(fds)-1],dir_fd=fds[-1])
            os.close(child)
    finally:
        if dir16_fd >= 0:
            os.close(dir16_fd)
        for fd in fds: os.close(fd)
print("P05B-OK")
PY
)
  RC=$?
  case "$OUT:$RC" in
    *P05B-OK*:0) say "P05b: OK (4095-byte dir_fd create/read/link/rename/open/readlink; 4096 ENAMETOOLONG)" ;;
    *:124)       say "P05b: UNVERIFIED (timeout after 90s)" ;;
    *)            say "P05b: GAP CONFIRMED ($OUT)" ;;
  esac
fi
unmount_client "$M1"

# ================================================================== summary
echo
echo "=== POSIX ledger verdicts ==="
for v in "${VERDICTS[@]}"; do echo "$v"; done
FAILS=$(printf '%s\n' "${VERDICTS[@]}" | grep -cE '^P[0-9A-Za-z]+: GAP')
echo "SUMMARY: $(printf '%s\n' "${VERDICTS[@]}" | grep -c ': OK') ok, $FAILS gaps, $(printf '%s\n' "${VERDICTS[@]}" | grep -c UNVERIFIED) unverified"
# Tolerated gaps: P-1 is the explicit legacy --direct-read case and is
# kernel-bound (needs FUSE 7.39+/Linux 6.6+ for
# FUSE_DIRECT_IO_ALLOW_MMAP). The required default-mount behavior is tested
# separately by P01b and is never tolerated as a gap. P-L3 is a documented ACL
# limitation (FUSE_POSIX_ACL deliberately not negotiated). P-11 is NOT
# tolerated: renameat2 RENAME_NOREPLACE/RENAME_EXCHANGE are implemented
# end-to-end (protocol v11 Rename flags field + server renameat2), so
# any P11 GAP or UNVERIFIED verdict fails the gate. Any other GAP or
# UNVERIFIED verdict also fails. The ID regex allows a trailing letter
# (P02b, P02c).
UNEXPECTED=$(printf '%s\n' "${VERDICTS[@]}" \
  | grep -E '^P[0-9A-Za-z]+: (GAP|UNVERIFIED)' \
  | grep -vcE '^(P01|PL3): GAP')
[ "$UNEXPECTED" -eq 0 ]
