#!/usr/bin/env bash
# CT-027 / PR-115 regression leg: a failed multi-inflight async write must
# not wedge the handle's read-cache mutation flag. Trigger without fault
# injection: run the SERVER under `ulimit -f 1024` (1 MiB file-size cap)
# with SIGXFSZ ignored, so server-side writes past the cap fail with EFBIG.
# Mount with --write-max-in-flight 8 --write-coalesce-size 262144 and write
# ~4 MiB to one fd: several async writes are in flight past the cap and the
# write path must fail. The client's abort_read_cache_mutation_locked drain
# (client.cpp:1400-1437) must then pop every inflight (swallowing the
# failures) and CLEAR the flag, so a read on the same handle AND a read on
# an unrelated file both complete instead of hanging.
#
# Mutant check (documented in the CT-027 record): reverting the drain makes
# both reads hang until their timeouts.
#
# Pattern: tools/test-fh-revalidate.sh (skip-77 FUSE preflight, python driver).
set -uo pipefail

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

# The server must run under the file-size cap with XFSZ ignored; bash can't
# combine ulimit and signal disposition portably, so wrap it.
SERVER_WRAPPER=$(mktemp /tmp/vbaurfs-ct027-srv.XXXXXX.sh)
cat > "$SERVER_WRAPPER" <<WRAPEOF
#!/usr/bin/env bash
trap '' XFSZ
ulimit -f 1024
exec "$SERVER" "\$@"
WRAPEOF
chmod +x "$SERVER_WRAPPER"

exec python3 - "$SERVER_WRAPPER" "$CLIENT" <<'PYEOF'
import subprocess, os, sys, time, tempfile, shutil, errno, stat
server_wrapper, client_bin = sys.argv[1], sys.argv[2]
port = subprocess.run(["python3","-c","import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()"],capture_output=True,text=True).stdout.strip()
test_root = os.environ.get("VBAURFS_TEST_ROOT")
if test_root:
    os.makedirs(test_root, mode=0o700, exist_ok=True)
out = tempfile.mkdtemp(prefix="vbaurfs-ct027.", dir=test_root)
# Root-squashed NFS helpers must traverse this directory.
os.chmod(out, 0o711)
exp, mnt = f"{out}/export", f"{out}/mnt"
os.makedirs(exp); os.makedirs(mnt)
tok = f"{out}/token"
open(tok,"w").write(os.urandom(16).hex()+"\n"); os.chmod(tok,0o600)
srv_log = open(f"{out}/srv.log","w")
srv = subprocess.Popen(["bash",server_wrapper,"--listen",f"127.0.0.1:{port}","--export",exp,"--auth-token-file",tok],stdout=srv_log,stderr=subprocess.STDOUT)
ok = False
for _ in range(80):
    if "exporting" in open(f"{out}/srv.log").read():
        ok = True
        break
    time.sleep(0.1)
if not ok:
    print("FAIL: server never became ready"); sys.exit(2)
cli_log = open(f"{out}/cli.log","w")
cli = subprocess.Popen([client_bin,"--server",f"127.0.0.1:{port}","--mount",mnt,"--auth-token-file",tok,"--foreground",
                        "--write-max-in-flight","8","--write-coalesce-size","262144"],
                       stdout=cli_log,stderr=subprocess.STDOUT)
mounted = False
for _ in range(80):
    if os.path.ismount(mnt):
        mounted = True
        break
    time.sleep(0.1)
if not mounted:
    print("SKIP: mount never appeared (FUSE unavailable in this sandbox)")
    cli.kill(); cli.wait(timeout=10)
    srv.kill(); srv.wait(timeout=10)
    srv_log.close(); cli_log.close()
    shutil.rmtree(out, ignore_errors=True); os.unlink(server_wrapper)
    sys.exit(77)
rc = 0
try:
    # Write ~4 MiB through the mount with 8-way in-flight and 256 KiB
    # coalescing: the server-side writes past the 1 MiB cap fail with
    # EFBIG, so the client's write path fails mid-flight. THE WRITER FD
    # STAYS OPEN for the reads below: closing it runs release, which
    # drains and clears write_inflights (client.cpp:3320) and would
    # hide the wedged-flag mechanism from the mutant.
    fd = os.open(f"{mnt}/big", os.O_WRONLY | os.O_CREAT, 0o644)
    # Create the unrelated-inode file BEFORE the big write so the
    # child reads have something to open.
    with open(f"{mnt}/warm","w") as wf:
        wf.write("warm\n")
    write_failed = False
    write_errno = None
    try:
        chunk = os.urandom(256 * 1024)
        for _ in range(16):
            os.write(fd, chunk)
        os.fsync(fd)
    except OSError as e:
        write_failed = True
        write_errno = e.errno
        print(f"   write failed with errno={e.errno} "
              f"({errno.errorcode.get(e.errno,'?')}) - writer fd held OPEN")
    if not write_failed:
        print("FAIL: 4 MiB write unexpectedly succeeded past the 1 MiB cap (trigger did not fire)")
        rc = 2
    elif write_errno not in (errno.EFBIG, errno.EIO, errno.EINTR):
        print(f"FAIL: write failed with unexpected errno={write_errno} "
              f"(expected EFBIG/EIO from the mount-mediated cap)")
        rc = 2
    else:
        print("   trigger fired: 4 MiB write failed server-side (EFBIG path); writer fd held open")
        # Each read runs in a CHILD PROCESS with timeout=10: a wedged
        # FUSE read cannot be interrupted from this thread, so a mutant
        # hang must surface as TimeoutExpired (FAIL); any completion
        # (value or errno) is a PASS. Both reads go through the SAME
        # client process's mount (the FUSE kernel routes to the client,
        # whose per-handle flag and global mutation counter live there).
        read_snippet = (
            "import os,sys\n"
            "path=sys.argv[1]\n"
            "try:\n"
            "    fd2=os.open(path,os.O_RDONLY)\n"
            "    os.pread(fd2,16,0)\n"
            "    print('completed-ok')\n"
            "except OSError as e:\n"
            "    print(f'completed-errno={e.errno}')\n"
        )
        for label, path in (("same-inode", f"{mnt}/big"),
                            ("unrelated-inode", f"{mnt}/warm")):
            try:
                run = subprocess.run(
                    [sys.executable,"-c",read_snippet,path],
                    capture_output=True,text=True,timeout=10)
                out_line = (run.stdout or "").strip().splitlines()
                verdict = out_line[-1] if out_line else "(no output)"
                print(f"PASS: {label} read completed: {verdict} (no hang)")
            except subprocess.TimeoutExpired:
                print(f"FAIL: {label} read HUNG for 10s (wedge reproduced)")
                rc = 2
finally:
    # Keep the writer open through the reads; close it only during teardown.
    if "fd" in locals():
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        # Unmount while the client is alive, so it can service flush/release.
        # If the bounded wait fails, try lazy unmount before killing anything.
        deadline = time.monotonic() + 10
        lazy_unmount = False
        while True:
            unmount = subprocess.run(
                ["fusermount3","-uz" if lazy_unmount else "-u",mnt],
                capture_output=True)
            if unmount.returncode == 0:
                break
            busy = b"Device or resource busy" in unmount.stderr
            denied = b"Permission denied" in unmount.stderr
            if not lazy_unmount and (denied or (busy and time.monotonic() >= deadline)):
                lazy_unmount = True
                continue
            if not busy or time.monotonic() >= deadline:
                raise RuntimeError("failed to unmount %s: %r" % (mnt, unmount.stderr))
            time.sleep(0.05)
    finally:
        cli.kill()
        cli.wait(timeout=10)
        srv.kill()
        srv.wait(timeout=10)
        srv_log.close()
        cli_log.close()
    if os.path.ismount(mnt):
        raise RuntimeError("mnt is still mounted after umount: " + mnt)
    try:
        subprocess.run(["rm","-rf",out],check=True)
    except subprocess.CalledProcessError as rm_failure:
        # A dead child can briefly leave NFS silly-renamed files after wait().
        # Retry only a fully inspected fixture containing the three known dirs
        # and regular .nfs<hex> files. Every other residue is a hard failure.
        def raise_walk_error(error):
            raise error
        cleanup_deadline = time.monotonic() + 2
        while True:
            residual = []
            unexpected = []
            try:
                for current,dirs,files in os.walk(out,onerror=raise_walk_error):
                    for name in dirs:
                        path = os.path.join(current,name)
                        relative = os.path.relpath(path,out)
                        residual.append(relative + "/")
                        if ((path not in (exp,mnt)) or os.path.islink(path) or
                            not os.path.isdir(path) or os.path.ismount(path)):
                            unexpected.append(relative + "/")
                    for name in files:
                        path = os.path.join(current,name)
                        relative = os.path.relpath(path,out)
                        residual.append(relative)
                        mode = os.lstat(path).st_mode
                        nfs_name = (name.startswith(".nfs") and (len(name) > 4) and
                                    all(char in "0123456789abcdefABCDEF" for char in name[4:]))
                        if not stat.S_ISREG(mode) or not nfs_name:
                            unexpected.append(relative)
            except OSError:
                print(f"TEARDOWN: traversal failed; residue={residual!r}",file=sys.stderr)
                raise rm_failure
            if os.path.ismount(out):
                unexpected.append(".")
            if unexpected:
                print(f"TEARDOWN: unexpected residue={unexpected!r}; "
                      f"all residue={residual!r}",file=sys.stderr)
                raise rm_failure
            removal = subprocess.run(["rm","-rf",out],capture_output=True)
            if removal.returncode == 0:
                break
            if time.monotonic() >= cleanup_deadline:
                print(f"TEARDOWN: persistent NFS residue={residual!r}",file=sys.stderr)
                raise rm_failure
            time.sleep(0.05)
    os.unlink(server_wrapper)
sys.exit(rc)
PYEOF
