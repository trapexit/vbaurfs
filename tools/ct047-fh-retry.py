#!/usr/bin/env python3
"""CT-047 leg: non-idempotent fh ops survive a server restart through an
open fd via the EBADF reopen-retry. Usage: ct047-fh-retry.py SERVER
CLIENT OP EXPORT_DIR. OP is write|truncate. The op is exercised through
an fd opened before the restart; content is verified via the mount AND
the export directory."""
import os, signal, subprocess, sys, time

server_bin, client_bin, op = sys.argv[1], sys.argv[2], sys.argv[3]
exp = sys.argv[4]
mnt = exp + ".mnt"
work = exp + ".work"
os.makedirs(work, exist_ok=True)
os.makedirs(mnt, exist_ok=True)

port = subprocess.run(
    ["python3", "-c",
     "import socket;s=socket.socket();s.bind(('127.0.0.1',0));"
     "print(s.getsockname()[1]);s.close()"],
    capture_output=True, text=True).stdout.strip()
tok = work + "/token"
with open(tok, "w") as f:
    f.write(os.urandom(16).hex() + "\n")
os.chmod(tok, 0o600)
srvlog = work + "/srv.log"

def mounted(path):
    # os.path.ismount can return False for a dead FUSE endpoint (ENOTCONN),
    # which skips cleanup exactly when the mount still needs detaching.
    target = os.fsencode(os.path.abspath(path))
    with open("/proc/self/mountinfo", "rb") as mountinfo:
        return any(line.split()[4] == target for line in mountinfo)

def wait_srv_log(marker):
    for _ in range(50):
        try:
            if marker in open(srvlog).read():
                return True
        except OSError:
            pass
        time.sleep(0.1)
    return False

srv = subprocess.Popen(
    [server_bin, "--listen", f"127.0.0.1:{port}", "--export", exp,
     "--auth-token-file", tok],
    stdout=open(srvlog, "w"), stderr=subprocess.STDOUT)
srv2 = None
cli = None
rc = 0
try:
    if not wait_srv_log("exporting"):
        print("FAIL: server never started")
        sys.exit(2)
    cli = subprocess.Popen(
        [client_bin, "--server", f"127.0.0.1:{port}", "--mount", mnt,
         "--auth-token-file", tok, "--foreground"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if mounted(mnt):
            break
        time.sleep(0.1)
    if not mounted(mnt):
        print("FAIL: mount never came up")
        sys.exit(2)
    with open(mnt + "/f", "w") as f:
        f.write("hello")
    fd = os.open(mnt + "/f", os.O_RDWR)
    srv.send_signal(signal.SIGKILL)
    srv.wait()
    open(srvlog, "w").close()
    srv2 = subprocess.Popen(
        [server_bin, "--listen", f"127.0.0.1:{port}", "--export", exp,
         "--auth-token-file", tok],
        stdout=open(srvlog, "w"), stderr=subprocess.STDOUT)
    if not wait_srv_log("exporting"):
        print("FAIL: restarted server never started")
        sys.exit(2)
    if op == "write":
        os.lseek(fd, 0, 0)
        n = os.write(fd, b"XY")
        if n != 2:
            print(f"FAIL: first write returned {n}, expected 2")
            rc = 1
        got = os.pread(fd, 8, 0)
        with open(exp + "/f", "rb") as f:
            raw = f.read(8)
        if got == b"XYllo" and raw == b"XYllo":
            print("PASS: write through stale fd self-heals")
        else:
            print(f"FAIL: mount={got!r} export={raw!r}")
            rc = 1
    elif op == "truncate":
        os.ftruncate(fd, 2)
        got = os.pread(fd, 8, 0)
        with open(exp + "/f", "rb") as f:
            raw = f.read(8)
        if got == b"he" and raw == b"he":
            print("PASS: truncate through stale fd self-heals")
        else:
            print(f"FAIL: mount={got!r} export={raw!r}")
            rc = 1
    elif op == "reopen-fail":
        # Unlink server-side so the reopen after EBADF fails with ENOENT;
        # the write must surface a clean errno (no hang, no system_error)
        # and the mount must stay usable. fsync forces the buffered write
        # through the flush path so the stale-fh EBADF actually engages.
        os.unlink(exp + "/f")
        err = None
        try:
            os.lseek(fd, 1, 0)
            os.write(fd, b"Y")
            os.fsync(fd)
        except OSError as e:
            err = e.errno
        if err not in (2, 9):
            print(f"FAIL: reopen-failure write accepted (err={err}, expected ENOENT or EBADF)")
            rc = 1
        else:
            print(f"PASS: reopen-failure write surfaces cleanly (err={err})")
        # The fd must still be readable afterwards (no wedged session);
        # a pread on the unlinked file's stale handle returning EOF or a
        # clean error is fine - a hang would trip the outer timeout.
        try:
            got = os.pread(fd, 8, 0)
            print(f"pread after failure: {got!r}")
        except OSError as e:
            print(f"pread after failure: errno={e.errno}")
        try:
            with open(mnt + "/fresh", "w") as f:
                f.write("ok")
            print("PASS: mount still usable after reopen failure")
        except OSError as e:
            print(f"FAIL: mount wedged after reopen failure: errno={e.errno}")
            rc = 1
    else:
        print(f"FAIL: unknown op {op}")
        rc = 2
    os.close(fd)
finally:
    if cli is not None:
        cli.kill()
        cli.wait(timeout=10)
    if srv2 is not None:
        srv2.kill()
        srv2.wait(timeout=10)
    elif srv is not None:
        srv.kill()
        srv.wait(timeout=10)
    deadline = time.monotonic() + 10
    # Do not mask a startup failure with an unmount error for a plain directory.
    while mounted(mnt):
        unmount = subprocess.run(["fusermount3", "-u", mnt], capture_output=True)
        if unmount.returncode == 0:
            break
        if b"Device or resource busy" not in unmount.stderr or time.monotonic() >= deadline:
            raise RuntimeError("failed to unmount %s: %r" % (mnt, unmount.stderr))
        time.sleep(0.05)
    if mounted(mnt):
        raise RuntimeError("mnt is still mounted after umount: " + mnt)
    subprocess.run(["rm", "-rf", mnt], check=True)
sys.exit(rc)
