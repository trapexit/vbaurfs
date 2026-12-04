#!/usr/bin/env bash
# CT-012 regression leg: a stale remote fh (server restarted under an open
# fd) must self-heal on the next fh read - pread on the SAME fd returns the
# original bytes instead of failing with EBADF.
#
# Mechanics: mount, write "data", open an fd, pread (prime the fh), SIGKILL
# the server, restart it on the same port, pread the SAME fd at offset 0.
# Fixed client: reopen-by-path + one retry -> b'data'. Pre-fix client: EBADF.
set -euo pipefail

BUILD_DIR="${VBAURFS_BUILD_DIR:-build}"
SERVER="${VBAURFS_SERVER:-$BUILD_DIR/vbaurfs-server}"
CLIENT="${VBAURFS_CLIENT:-$BUILD_DIR/vbaurfs-client}"
[[ -x "$SERVER" ]] || { echo "FAIL: server binary not found: $SERVER" >&2; exit 2; }
[[ -x "$CLIENT" ]] || { echo "FAIL: client binary not found: $CLIENT" >&2; exit 2; }
if ! command -v python3 > /dev/null 2>&1; then
  echo "SKIP: python3 unavailable" >&2
  exit 77
fi
if ! command -v fusermount3 > /dev/null 2>&1 && ! command -v fusermount > /dev/null 2>&1; then
  echo "SKIP: fusermount unavailable" >&2
  exit 77
fi

exec python3 - "$SERVER" "$CLIENT" <<'PYEOF'
import subprocess, os, sys, time, signal
server_bin, client_bin = sys.argv[1], sys.argv[2]
port = subprocess.run(["python3","-c","import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()"],capture_output=True,text=True).stdout.strip()
out = subprocess.run(["mktemp","-d","/tmp/vbaurfs-fhr.XXXXXX"],capture_output=True,text=True).stdout.strip()
exp, mnt = f"{out}/export", f"{out}/mnt"
os.makedirs(exp); os.makedirs(mnt)
tok = f"{out}/token"
open(tok,"w").write(os.urandom(16).hex()+"\n"); os.chmod(tok,0o600)
srv = subprocess.Popen([server_bin,"--listen",f"127.0.0.1:{port}","--export",exp,"--auth-token-file",tok],stdout=open(f"{out}/srv.log","w"),stderr=subprocess.STDOUT)
for _ in range(50):
    if "exporting" in open(f"{out}/srv.log").read(): break
    time.sleep(0.1)
cli = subprocess.Popen([client_bin,"--server",f"127.0.0.1:{port}","--mount",mnt,"--auth-token-file",tok,"--foreground"],stdout=open(f"{out}/cli.log","w"),stderr=subprocess.STDOUT)
for _ in range(50):
    if os.path.ismount(mnt): break
    time.sleep(0.1)
rc = 0
try:
    with open(f"{mnt}/f","w") as f:
        f.write("data")
    fd = os.open(f"{mnt}/f", os.O_RDONLY)
    if os.pread(fd,4,0) != b"data":
        print("FAIL: priming pread mismatch"); rc = 2
    srv.send_signal(signal.SIGKILL)
    srv.wait(timeout=10)
    srv2 = subprocess.Popen([server_bin,"--listen",f"127.0.0.1:{port}","--export",exp,"--auth-token-file",tok],stdout=open(f"{out}/srv2.log","w"),stderr=subprocess.STDOUT)
    for _ in range(50):
        if "exporting" in open(f"{out}/srv2.log").read(): break
        time.sleep(0.1)
    try:
        got = os.pread(fd,4,0)
        if got != b"data":
            print(f"FAIL: pread after restart got {got!r}"); rc = 2
        else:
            print("PASS: stale fh self-heals (same-fd pread returns data after server restart)")
    except OSError as e:
        print(f"FAIL: pread after restart errno={e.errno} (expected self-heal)"); rc = 1
    finally:
        os.close(fd)
finally:
    cli.kill()
    cli.wait(timeout=10)
    try:
        srv2.kill()
    except Exception:
        pass
    if "srv2" in locals():
        srv2.wait(timeout=10)
    deadline = time.monotonic() + 10
    while True:
        unmount = subprocess.run(["fusermount3","-u",mnt],capture_output=True)
        if unmount.returncode == 0:
            break
        if b"Device or resource busy" not in unmount.stderr or time.monotonic() >= deadline:
            raise RuntimeError("failed to unmount %s: %r" % (mnt, unmount.stderr))
        time.sleep(0.05)
    if os.path.ismount(mnt):
        raise RuntimeError("mnt is still mounted after umount: " + mnt)
    subprocess.run(["rm","-rf",out],check=True)
sys.exit(rc)
PYEOF
