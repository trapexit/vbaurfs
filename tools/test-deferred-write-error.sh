#!/usr/bin/env bash
# No-drain write window regression legs.
#
# write_fh returns once its data is buffered or in flight; the window is
# retired later by the writer itself, by another operation's settle pass
# (settle_deferred_writes), or by close. This test pins the two contracts:
#
#   leg 1 (visibility): with the writer fd held open, a reader in another
#     process sees every byte of write() calls that already returned
#     (settle before the read), and does not hang.
#   leg 2 (no dropped errors): the server runs under `ulimit -f 1024`
#     (1 MiB cap, SIGXFSZ ignored). The writer writes 1.25 MiB in 256 KiB
#     chunks, so only the LAST chunk fails server-side - usually after its
#     write() already returned. Another process then reads the file, which
#     settles (and latches) the failure on the writer's handle. The writer
#     then closes WITHOUT another write, so close (flush/release) is the
#     only call left that can report it. Close succeeding is a FAIL.
#   leg 3 (later write): same trigger, but the writer issues one more
#     write after the settling read; that write must report the latched
#     failure.
#
# Mutant checks: commenting out the latched-error reporting in both flush_fh
# and release_fh fails leg 2; removing write_fh's
# throw_latched_write_error_locked fails leg 3. Leg 2 also pins flush_fh
# NOT clearing the latch: the settling reader is a fork child whose
# inherited writer-fd copy is closed at exec, sending a FLUSH for the
# writer's handle that must not consume the error. Leg 4 (fsync with no
# reader in between) fails when fsync_fh's throw_latched_write_error_locked
# is removed: fsync then returns success after the failed async write.
#
# Pattern: tools/test-ct027-drain-efbig.sh (skip-77 FUSE preflight).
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

SERVER_WRAPPER=$(mktemp /tmp/vbaurfs-deferred-srv.XXXXXX.sh)
cat > "$SERVER_WRAPPER" <<WRAPEOF
#!/usr/bin/env bash
trap '' XFSZ
ulimit -f 1024
exec "$SERVER" "\$@"
WRAPEOF
chmod +x "$SERVER_WRAPPER"

exec python3 - "$SERVER_WRAPPER" "$CLIENT" <<'PYEOF'
import subprocess, os, sys, time, tempfile, shutil, errno, hashlib, signal, stat, threading, mmap
server_wrapper, client_bin = sys.argv[1], sys.argv[2]
port = subprocess.run(["python3","-c","import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()"],capture_output=True,text=True).stdout.strip()
test_root = os.environ.get("VBAURFS_TEST_ROOT")
if test_root:
    # Other serial gate legs are allowed to consume and remove their TEST_ROOT.
    os.makedirs(test_root, mode=0o700, exist_ok=True)
out = tempfile.mkdtemp(prefix="vbaurfs-deferred.", dir=test_root)
# Root-squashed NFS helpers must traverse this directory.
os.chmod(out, 0o711)
exp, mnt = f"{out}/export", f"{out}/mnt"
os.makedirs(exp); os.makedirs(mnt)
tok = f"{out}/token"
open(tok,"w").write(os.urandom(16).hex()+"\n"); os.chmod(tok,0o600)
srv = subprocess.Popen(["bash",server_wrapper,"--listen",f"127.0.0.1:{port}","--export",exp,"--auth-token-file",tok],
                       stdout=open(f"{out}/srv.log","w"),stderr=subprocess.STDOUT)
for _ in range(80):
    if "exporting" in open(f"{out}/srv.log").read():
        break
    time.sleep(0.1)
else:
    print("FAIL: server never became ready"); srv.kill()
    print(open(f"{out}/srv.log").read(), flush=True)
    sys.exit(2)
cli = subprocess.Popen([client_bin,"--server",f"127.0.0.1:{port}","--mount",mnt,"--auth-token-file",tok,"--foreground",
                        "--min-connections","8",
                        "--write-max-in-flight","8","--write-coalesce-size","262144"],
                       stdout=open(f"{out}/cli.log","w"),stderr=subprocess.STDOUT)
for _ in range(80):
    if os.path.ismount(mnt):
        break
    if cli.poll() is not None:
        break
    time.sleep(0.1)
if not os.path.ismount(mnt):
    # FUSE and fusermount were present. A mount failure here is a test failure,
    # not evidence that this sandbox lacks FUSE: losing this distinction would
    # let a client regression masquerade as optional coverage. Always emit both
    # endpoint logs before cleaning up so the cause survives the test.
    print("FAIL: client did not mount (cli_exit=%r)" % cli.poll(), flush=True)
    if cli.poll() is None:
        cli.kill()
    srv.kill()
    cli.wait(timeout=10); srv.wait(timeout=10)
    for name in ("cli.log", "srv.log"):
        print("--- %s ---" % name, file=sys.stderr, flush=True)
        with open(f"{out}/{name}") as log:
            print(log.read(), file=sys.stderr, flush=True)
    shutil.rmtree(out, ignore_errors=True)
    os.unlink(server_wrapper)
    sys.exit(2)

reader = (
    "import os,sys,hashlib\n"
    "fd=os.open(sys.argv[1],os.O_RDONLY)\n"
    "n=int(sys.argv[2]);buf=b''\n"
    "while len(buf)<n:\n"
    "    b=os.pread(fd,n-len(buf),len(buf))\n"
    "    if not b: break\n"
    "    buf+=b\n"
    "print(len(buf),hashlib.sha256(buf).hexdigest())\n"
)
def child_read(path, n):
    run = subprocess.run([sys.executable,"-c",reader,path,str(n)],capture_output=True,text=True,timeout=15)
    return (run.stdout or "").strip()

rc = 0
try:
    # leg 1: visibility of returned writes while the writer fd stays open.
    data = os.urandom(768 * 1024)
    fd = os.open(f"{mnt}/vis", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    for i in range(0, len(data), 256 * 1024):
        os.write(fd, data[i:i + 256 * 1024])
    try:
        got = child_read(f"{mnt}/vis", len(data))
        want = f"{len(data)} {hashlib.sha256(data).hexdigest()}"
        if got == want:
            print("PASS: reader on another fd sees every returned write (writer fd open)")
        else:
            print(f"FAIL: reader saw '{got}', expected '{want}'"); rc = 2
    except subprocess.TimeoutExpired:
        print("FAIL: reader HUNG behind an open write window"); rc = 2
    os.close(fd)

    def trigger(name, settle=True):
        fd = os.open(f"{mnt}/{name}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        if not settle:
            # Queue writes while no server reply can be produced. fsync blocks
            # until this timer resumes the server and drains that failure.
            os.kill(srv.pid, signal.SIGSTOP)
            os.waitpid(srv.pid, os.WUNTRACED)
            resume = threading.Timer(0.25, os.kill, args=(srv.pid, signal.SIGCONT))
            resume.daemon = True
            resume.start()
        chunk = os.urandom(256 * 1024)
        try:
            for _ in range(5):
                os.write(fd, chunk)
        except OSError as e:
            return fd, ("write", e.errno)
        if not settle:
            return fd, None
        try:
            child_read(f"{mnt}/{name}", 16)
        except subprocess.TimeoutExpired:
            return fd, ("hang", None)
        return fd, None

    def judge(leg, reported):
        global rc
        if reported is None:
            print(f"FAIL: {leg}: every writer call succeeded past the 1 MiB cap (async error dropped)"); rc = 2
        elif reported[0] == "hang":
            print(f"FAIL: {leg}: settling reader HUNG on a failed window"); rc = 2
        elif reported[1] not in (errno.EFBIG, errno.EIO):
            print(f"FAIL: {leg}: {reported[0]} reported unexpected errno={reported[1]}"); rc = 2
        else:
            print(f"PASS: {leg}: async write failure reported at {reported[0]} "
                  f"(errno={errno.errorcode.get(reported[1],'?')})")

    # leg 2: close is the only remaining reporter.
    fd, reported = trigger("big2")
    try:
        os.close(fd)
    except OSError as e:
        if reported is None:
            reported = ("close", e.errno)
    judge("close leg", reported)

    # leg 3: a later write reports the latched failure.
    fd, reported = trigger("big3")
    if reported is None:
        try:
            os.pwrite(fd, b"x", 0)
        except OSError as e:
            reported = ("later write", e.errno)
    try:
        os.close(fd)
    except OSError:
        pass
    judge("later-write leg", reported)

    # leg 4: fsync with no reader in between must report the failure of a
    # write whose write() already returned (fsync drains its own window).
    fd, reported = trigger("big4", settle=False)
    if reported is None:
        try:
            os.fsync(fd)
        except OSError as e:
            reported = ("fsync", e.errno)
    try:
        os.close(fd)
    except OSError:
        pass
    if reported is not None and reported[0] == "write":
        print("FAIL: fsync leg: failure surfaced at write, fsync path not exercised"); rc = 2
    else:
        judge("fsync leg", reported)

    # Leg 5: use a separate 4 KiB-coalescing mount so the first write is one
    # complete FUSE request and exactly fills the async start gate. Open each
    # file before pausing responses, leaving only WriteFH admission outstanding.
    range_mnt = f"{out}/mnt-range"
    os.makedirs(range_mnt)
    range_cli = None
    range_cli = subprocess.Popen(
        [client_bin,"--server",f"127.0.0.1:{port}","--mount",range_mnt,
         "--auth-token-file",tok,"--foreground","--min-connections","2",
         "--max-connections","2","--write-max-in-flight","8",
         "--write-coalesce-size","4096"],
        stdout=open(f"{out}/cli-range.log","w"),stderr=subprocess.STDOUT)
    for _ in range(80):
        if os.path.ismount(range_mnt) or range_cli.poll() is not None:
            break
        time.sleep(0.1)
    if not os.path.ismount(range_mnt):
        raise RuntimeError(f"range client did not mount (exit={range_cli.poll()})")

    # A disjoint positioned write can remain buffered while an earlier range
    # is outstanding, but an overlapping range must wait for that response.
    for label, other_offset, must_wait, reverse_prefix in (
            ("overlap", 0, True, False),
            ("disjoint", 512 * 1024, False, False),
            ("older-overlap", 4096, True, True)):
        path = f"{range_mnt}/ranges-{label}"
        # Match fio direct=1: client-kernel page-cache buffering must not
        # bypass the RemoteHandle window this regression test exercises.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_DIRECT, 0o644)
        first, other = mmap.mmap(-1, 4096), mmap.mmap(-1, 8192)
        first.write(b"A" * 4096)
        # Two complete buffers force admission while total < size. An exact
        # one-buffer final write could remain pending without testing dispatch.
        other.write(b"B" * 8192)
        paused = False
        worker = None
        try:
            os.kill(srv.pid, signal.SIGSTOP)
            paused = True
            os.waitpid(srv.pid, os.WUNTRACED)
            # Queue A at 4 KiB, then A at zero. The next write at 4 KiB
            # follows the newest range but must still wait for the oldest.
            if reverse_prefix and os.pwrite(fd, first, 4096) != len(first):
                raise RuntimeError("initial out-of-order range write returned short")
            if os.pwrite(fd, first, 0) != len(first):
                raise RuntimeError("first range write returned short")
            finished = threading.Event()
            write_errors = []

            def write_other():
                try:
                    if os.pwrite(fd, other, other_offset) != len(other):
                        write_errors.append("short write")
                except OSError as error:
                    write_errors.append(error)
                finally:
                    finished.set()

            worker = threading.Thread(target=write_other)
            worker.start()
            returned = finished.wait(0.5)
            if returned != (not must_wait):
                print(f"FAIL: {label}: return-before-response={returned}, expected {not must_wait}")
                rc = 2
            else:
                print(f"PASS: {label}: return-before-response={returned}, expected {not must_wait}")
        finally:
            if paused and srv.poll() is None:
                os.kill(srv.pid, signal.SIGCONT)
                paused = False
            if worker is not None and worker.ident is not None:
                worker.join(timeout=5)
            if worker is not None and worker.is_alive():
                raise RuntimeError(f"{label}: writer remained blocked after server resume")
            os.fsync(fd)
            os.close(fd)
        if write_errors:
            raise RuntimeError(f"{label}: write error: {write_errors[0]}")
        expected = (other[:] + first[len(other):] if other_offset == 0 else
                    first[:] + b"\0" * (other_offset - len(first)) + other[:])
        want = f"{len(expected)} {hashlib.sha256(expected).hexdigest()}"
        got = child_read(path, len(expected))
        if got != want:
            print(f"FAIL: {label}: readback saw '{got}', expected '{want}'")
            rc = 2
        else:
            print(f"PASS: {label}: fsync and readback preserved ordered bytes")

    # Leg 6: synchronous writes must not acknowledge completion while the
    # server is paused and cannot have committed the request. Each case is
    # self-contained so it cannot change the original overlapping/disjoint
    # leg above. A daemon worker bounds teardown even for a regression.
    def check_sync_flag(label, sync_flag):
        global rc
        path = f"{range_mnt}/{label}"
        payload = os.urandom(4096)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | sync_flag, 0o644)
        finished = threading.Event()
        errors = []
        paused = False

        def write_sync():
            try:
                if os.pwrite(fd, payload, 0) != len(payload):
                    errors.append("short synchronous write")
            except OSError as error:
                errors.append(error)
            finally:
                finished.set()

        worker = threading.Thread(target=write_sync, daemon=True)
        try:
            os.kill(srv.pid, signal.SIGSTOP)
            paused = True
            os.waitpid(srv.pid, os.WUNTRACED)
            worker.start()
            returned = finished.wait(0.5)
            if returned:
                print(f"FAIL: {label}: write returned before a server response could arrive")
                rc = 2
            else:
                print(f"PASS: {label}: write waited while the server could not respond")
        finally:
            if paused and srv.poll() is None:
                os.kill(srv.pid, signal.SIGCONT)
            worker.join(timeout=5)
            if worker.is_alive():
                print(f"FAIL: {label}: writer remained blocked after server resume")
                rc = 2
            else:
                try:
                    os.fsync(fd)
                except OSError as error:
                    errors.append(error)
                os.close(fd)
        if errors:
            print(f"FAIL: {label}: write/fsync error: {errors[0]}")
            rc = 2
        elif not worker.is_alive():
            want = f"{len(payload)} {hashlib.sha256(payload).hexdigest()}"
            got = child_read(path, len(payload))
            if got != want:
                print(f"FAIL: {label}: readback saw '{got}', expected '{want}'")
                rc = 2
            else:
                print(f"PASS: {label}: payload survived fsync and readback")

    for label, sync_flag in (("O_SYNC", os.O_SYNC), ("O_DSYNC", os.O_DSYNC)):
        check_sync_flag(label, sync_flag)

    # Leg 7: a single coalesced buffer that crosses the server's 1 MiB file
    # cap, with nothing in flight, takes the protocol-18 folded write+fsync
    # path. The server's pwrite stops at the cap (a short write, so it skips
    # the sync) and the client reports the short commit as EIO, as the
    # ordinary drain does. The first fsync must consume and report that
    # deferred-error latch. A later clean fsync may therefore succeed; this
    # leg does not pin repeated reporting of an error already consumed.
    fd = os.open(f"{mnt}/fold-efbig", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.pwrite(fd, b"F" * 4096, 1024 * 1024 - 2048)
        reported = None
        try:
            os.fsync(fd)
        except OSError as error:
            reported = ("fsync", error.errno)
        judge("folded fsync leg", reported)
        try:
            os.fsync(fd)
            # The first failing fsync consumed the latch; this is not a
            # repeated-error assertion. judge() above required that error.
        except OSError:
            pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
finally:
    mounted_clients = ((locals().get("range_cli"),locals().get("range_mnt")),(cli,mnt))
    try:
        # Unmount while each client is alive, so it can service flush/release.
        # If the bounded wait fails, try lazy unmount before killing anything.
        for mounted_cli, mounted_mnt in mounted_clients:
            if mounted_cli is None or mounted_mnt is None:
                continue
            deadline = time.monotonic() + 10
            lazy_unmount = False
            while True:
                unmount = subprocess.run(
                    ["fusermount3","-uz" if lazy_unmount else "-u",mounted_mnt],
                    capture_output=True)
                if unmount.returncode == 0:
                    break
                busy = b"Device or resource busy" in unmount.stderr
                denied = b"Permission denied" in unmount.stderr
                if not lazy_unmount and (denied or (busy and time.monotonic() >= deadline)):
                    lazy_unmount = True
                    continue
                if not busy or time.monotonic() >= deadline:
                    raise RuntimeError("failed to unmount %s: %r" % (mounted_mnt, unmount.stderr))
                time.sleep(0.05)
    finally:
        for mounted_cli, mounted_mnt in mounted_clients:
            if mounted_cli is not None:
                mounted_cli.kill()
                mounted_cli.wait(timeout=10)
        srv.kill()
        srv.wait(timeout=10)
    for mounted_cli, mounted_mnt in mounted_clients:
        if mounted_mnt is not None and os.path.ismount(mounted_mnt):
            raise RuntimeError("mount remains after umount: " + mounted_mnt)
    print("TEARDOWN: both clients and server reaped; no fixture mount remains")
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
                        if ((path not in (exp,mnt,locals().get("range_mnt"))) or os.path.islink(path) or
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
