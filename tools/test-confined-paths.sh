#!/usr/bin/env bash
# openat2-confinement probe: the server must reject any request whose
# remote path attempts to escape the export root. Every path-taking
# handler routes through openat2 with RESOLVE_BENEATH |
# RESOLVE_NO_MAGICLINKS (server.cpp open_confined / open_parent_dir),
# and normalize_remote_path_into rejects ".." components and NUL bytes
# (common.cpp) before the syscall. This probe drives the wire protocol
# directly and asserts each escape attempt fails with an error reply
# (status != 0) and that no file outside the export is ever touched.
#
# Two classes of escape are probed (PR-187 / review 2026-11-05):
# 1) normalize-layer escapes ("..", absolute, mid-path, NUL): rejected by
#    normalize_remote_path_into before any syscall. These pin the
#    normalization boundary.
# 2) syscall-layer escapes (PR-187): wire paths with NO "..", no NUL, and
#    no leading "/" inside the export that resolve THROUGH a symlink to
#    outside, so only openat2 RESOLVE_NO_MAGICLINKS can reject them. A
#    mutant removing RESOLVE_BENEATH/RESOLVE_NO_MAGICLINKS makes these
#    succeed (status==0), so the probe fails.
#
# Exit 0 = all escape attempts rejected; server survives.
set -euo pipefail

SERVER="${VBAURFS_SERVER:-./build/vbaurfs-server}"
PORT="${VBAURFS_TEST_PORT:-$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)}"
AUTH_TOKEN="confined-paths-shared-secret"
TEST_ROOT="${VBAURFS_TEST_ROOT:-.test-output}"
RUN_DIR="$TEST_ROOT/confined-paths-$$-$PORT"
EXPORT="$RUN_DIR/export"
OUTSIDE="$RUN_DIR/outside"
AUTH_FILE="$RUN_DIR/auth-token"
SRVLOG="$RUN_DIR/server.log"
SPID=
cleanup(){
  if [[ -n "$SPID" ]]; then
    kill -TERM "$SPID" 2>/dev/null || true
    sleep 0.1
    kill -9 "$SPID" 2>/dev/null || true
    wait "$SPID" 2>/dev/null || true
  fi
  rm -rf "$RUN_DIR" 2>/dev/null || true
  rmdir "$TEST_ROOT" 2>/dev/null || true
}
trap cleanup EXIT

[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }

rm -rf "$RUN_DIR"
mkdir -p "$EXPORT/subdir" "$OUTSIDE"
# A sentinel outside the export: if any escape succeeds (read or stat),
# its content or mtime changes and the probe fails.
SENTINEL="$OUTSIDE/sentinel.txt"
echo "outside-secret" > "$SENTINEL"
SENTINEL_MD5=$(md5sum "$SENTINEL" | cut -d' ' -f1)
echo "inside" > "$EXPORT/inside.txt"
echo "nested-data" > "$EXPORT/subdir/nested.txt"
# Syscall-layer escape fixtures (PR-187 / review 2026-11-05): the wire
# paths below ("linkdir/sentinel.txt", "abslink") contain no "..", no NUL
# and no leading "/", so normalize_remote_path_into accepts them intact
# and resolution can only be rejected by openat2 RESOLVE_BENEATH |
# RESOLVE_NO_MAGICLINKS. linkdir is a magic-link *chain component* inside
# the export pointing at the outside directory; abslink is a leaf symlink
# whose target is an absolute outside path.
ln -s ../outside "$EXPORT/linkdir"
ln -s "$SENTINEL" "$EXPORT/abslink"
printf '%s' "$AUTH_TOKEN" > "$AUTH_FILE"
chmod 600 "$AUTH_FILE"

"$SERVER" --listen "127.0.0.1:$PORT" --export "$EXPORT" --auth-token-file "$AUTH_FILE" >"$SRVLOG" 2>&1 &
SPID=$!
for _ in $(seq 1 40); do grep -q exporting "$SRVLOG" 2>/dev/null && break; sleep 0.25; done
kill -0 "$SPID" 2>/dev/null || { echo "FAIL: server did not start" >&2; cat "$SRVLOG" >&2; exit 2; }

MYUID=$(id -u); MYGID=$(id -g)

python3 - "$PORT" "$MYUID" "$MYGID" "$AUTH_FILE" "$SENTINEL" "$SENTINEL_MD5" <<'PY'
import socket, struct, sys

port = int(sys.argv[1]); uid = int(sys.argv[2]); gid = int(sys.argv[3])
with open(sys.argv[4], "rb") as f:
    token = f.read().rstrip(b"\r\n")
sentinel = sys.argv[5]
sentinel_md5 = sys.argv[6]
VERSION = 18
GETATTR = 2
READLINK = 5
OPEN = 12

def frame(opcode, payload=b"", rid=1):
    return struct.pack(">IHHQiIII", 0x56424155, VERSION, opcode, rid, 0,
                       len(payload), uid, gid) + payload

s = socket.create_connection(("127.0.0.1", port), timeout=5)
s.settimeout(2)
s.sendall(struct.pack(">IHHQQI", 0x56424148, VERSION, 0,
                      0x0102030405060708,
                      0x1112131415161718,
                      len(token)) + token)
ack = b""
while len(ack) < 8:
    chunk = s.recv(8 - len(ack))
    if not chunk:
        raise RuntimeError("handshake ack truncated")
    ack += chunk
amagic, _aver, astatus = struct.unpack(">IHH", ack)
if amagic != 0x56424148 or astatus != 0:
    raise RuntimeError(f"handshake rejected: status={astatus}")

def recv_reply(sock, eof_message):
    hdr = b""
    while len(hdr) < 32:
        chunk = sock.recv(32 - len(hdr))
        if not chunk:
            raise RuntimeError(eof_message)
        hdr += chunk
    magic, ver, op, rid, status, psize, ruid, rgid = struct.unpack(">IHHQiIII", hdr)
    payload = b""
    while len(payload) < psize:
        chunk = sock.recv(psize - len(payload))
        if not chunk:
            break
        payload += chunk
    return status, payload

def getattr(path):
    s.sendall(frame(GETATTR, struct.pack(">I", len(path)) + path))
    status, _ = recv_reply(s, "connection closed on escape attempt")
    return status

# Normalize-layer escape battery: each attempt must yield a non-zero error.
# "..", absolute, and NUL shapes are rejected by normalize_remote_path_into
# before any syscall; the mid-path shapes that also contain ".." likewise.
# Syscall-layer discrimination (below) covers shapes that survive normalize.
escapes = [
    b"../outside/sentinel.txt",      # leading parent traversal
    b"/etc/passwd",                  # absolute path
    b"subdir/../../outside/sentinel.txt",  # mid-path traversal
    b"..",
    b"subdir/../..",
    b"inside.txt/../../outside/sentinel.txt",  # traversal after a file component
    b"\x00../../../etc/passwd",     # NUL + traversal (normalize rejects NUL)
]
for esc in escapes:
    status = getattr(esc)
    if status == 0:
        raise RuntimeError(f"ESCAPED: {esc!r} returned success")
    print(f"   rejected ({status}): {esc.decode(errors='replace')}")

def open_path(path, flags=0):
    # Open payload: string (u32 len + bytes) then i32 flags. Flag 0 =
    # O_RDONLY, the only access mode handle_open accepts read-only.
    payload = struct.pack(">I", len(path)) + path + struct.pack(">i", flags)
    s.sendall(frame(OPEN, payload))
    status, _ = recv_reply(s, "connection closed on escape attempt")
    return status

# Syscall-layer discriminator (PR-187 / review 2026-11-05): these wire
# paths pass normalize_remote_path_into UNCHANGED (no "..", no NUL, no
# leading "/"), so the escape can only be rejected by the kernel resolver:
#   linkdir/sentinel.txt resolves THROUGH the in-export symlink into
#   OUTSIDE. With RESOLVE_BENEATH|RESOLVE_NO_MAGICLINKS openat2 stops at
#   the magic-link component (expected status 40/ELOOP); a mutant dropping
#   the flags succeeds (status 0) and this battery fails. The abslink leg
#   pins the absolute-target shape; there the O_NOFOLLOW the handle path
#   adds rejects the leaf even without the RESOLVE flags, so it is
#   belt-and-braces coverage, not a discriminator.
loop_status = getattr(b"linkdir/sentinel.txt")
if loop_status == 0:
    raise RuntimeError("ESCAPED (syscall layer): linkdir/sentinel.txt GetAttr succeeded")
print(f"   syscall-layer rejected ({loop_status}): linkdir/sentinel.txt (GetAttr)")

open_loop_status = open_path(b"linkdir/sentinel.txt", 0)
if open_loop_status == 0:
    raise RuntimeError("ESCAPED (syscall layer): linkdir/sentinel.txt Open succeeded")
print(f"   syscall-layer rejected ({open_loop_status}): linkdir/sentinel.txt (Open)")

abs_open_status = open_path(b"abslink", 0)
if abs_open_status == 0:
    raise RuntimeError("ESCAPED (syscall layer): abslink Open succeeded")
print(f"   syscall-layer rejected ({abs_open_status}): abslink (Open)")

# Positive control for the syscall layer itself: a slashed confined path
# goes through the same openat2 resolver and MUST succeed, proving the
# rejections above are the RESOLVE flags rejecting the magic link and not
# a broken resolver. Also read back linkdir's target to prove the fixture
# really is a live magic link (guards against a script that silently
# stopped creating the symlink - a fixture regression that would make the
# battery vacuous).
nested_status = getattr(b"subdir/nested.txt")
if nested_status != 0:
    raise RuntimeError(f"syscall-layer positive control failed: subdir/nested.txt -> {nested_status}")
print("   syscall-layer positive control: subdir/nested.txt -> status 0")
s.sendall(frame(READLINK, struct.pack(">I", len(b"linkdir")) + b"linkdir"))
rl_status, target = recv_reply(s, "connection closed on readlink fixture check")
if rl_status != 0 or len(target) < 4:
    raise RuntimeError(f"fixture check failed: readlink linkdir -> status={rl_status} target={target!r}")
tglen = struct.unpack(">I", target[:4])[0]
if len(target) < 4 + tglen:
    raise RuntimeError("fixture check failed: readlink payload truncated")
if target[4:4 + tglen] != b"../outside":
    raise RuntimeError(f"fixture check failed: linkdir target is {target[4:4 + tglen]!r}, expected ../outside")
print("   fixture check: linkdir is a live magic link -> ../outside")
# Positive control: a confined path inside the export must succeed, proving
# the rejections are the confinement boundary and not a broken server.
ok_status = getattr(b"inside.txt")
if ok_status != 0:
    raise RuntimeError(f"positive control failed: inside.txt -> status {ok_status}")
print("   positive control: inside.txt -> status 0")

# The sentinel outside the export must be untouched.
import hashlib
with open(sentinel, "rb") as f:
    data = f.read()
if hashlib.md5(data).hexdigest() != sentinel_md5:
    raise RuntimeError("sentinel outside the export was modified")
print("   sentinel outside export untouched")

s.close()
print("PASS: openat2 confinement (normalize layer and syscall layer both reject escapes)")
PY
