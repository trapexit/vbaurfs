#!/usr/bin/env python3
"""Mounted correctness fixture for the opt-in buffered O_APPEND mode."""

import argparse
import errno
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

GROUP = 256 * 1024
EFBIG_LIMIT = 1024 * 1024
CASE_TIMEOUT = 45
CLIENT = None
SERVER = None
FUSERMOUNT = None
FIXTURES = []


def block(tag, size=GROUP):
    if tag > 255 or size < 8:
        raise ValueError("invalid test block")
    return tag.to_bytes(8, "little") + bytes([tag]) * (size - 8)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_exact(path):
    with open(path, "rb") as stream:
        return stream.read()


def wait_remote(path, expected, label, timeout=10):
    deadline = time.monotonic() + timeout
    actual = None
    while time.monotonic() < deadline:
        try:
            actual = read_exact(path)
            if actual == expected:
                return
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    detail = "missing" if actual is None else "%d bytes, expected %d" % (len(actual), len(expected))
    raise AssertionError("%s did not propagate while fd remained open: %s" % (label, detail))


class Call:
    """Run one potentially blocking operation on a daemon thread."""

    def __init__(self, fn, *args):
        self.fn = fn
        self.args = args
        self.error = None
        self.value = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            self.value = self.fn(*self.args)
        except BaseException as error:
            self.error = error
        finally:
            self.done.set()

    def start(self):
        self.thread.start()
        return self

    def outcome(self, timeout, label):
        require(self.done.wait(timeout), "%s did not complete within %.1fs" % (label, timeout))
        return self.error

    def finish(self, timeout, label):
        error = self.outcome(timeout, label)
        if error is not None:
            raise error
        return self.value

    def require_blocked(self, duration, label):
        require(not self.done.wait(duration), "%s completed while the server was paused: %r" %
                (label, self.error or self.value))


def write_groups(fd, groups):
    for data in groups:
        written = os.write(fd, data)
        require(written == len(data), "short append: %d of %d" % (written, len(data)))


def process_state(pid):
    try:
        with open("/proc/%d/status" % pid, "r") as stream:
            for line in stream:
                if line.startswith("State:"):
                    return line.split()[1]
    except FileNotFoundError:
        return "missing"
    return "unknown"


def stop_server(pid):
    os.kill(pid, signal.SIGSTOP)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = process_state(pid)
        if state in ("T", "t"):
            return
        require(state not in ("Z", "missing"), "server exited while being paused")
        time.sleep(0.01)
    raise AssertionError("server did not enter stopped state")


def resume_server(pid):
    try:
        os.kill(pid, signal.SIGCONT)
    except ProcessLookupError:
        pass


def wait_path(path, timeout, label):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return
        time.sleep(0.02)
    raise AssertionError("%s did not appear within %.1fs" % (label, timeout))


def case_streams(args):
    name = "streams.bin"
    paths = [os.path.join(args.mnt, name), os.path.join(args.mnt2, name)]
    backing = os.path.join(args.export, name)
    fd = os.open(paths[0], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    os.close(fd)
    require(os.stat(paths[0]).st_size == 0 and os.stat(paths[1]).st_size == 0,
            "cross-mount empty-file stat failed")
    prefix = b"REMOTE-PREFIX-SELECTED-AT-EOF\n"
    with open(backing, "r+b") as stream:
        stream.write(prefix)
        stream.flush()
        os.fsync(stream.fileno())

    per_writer = 128
    record_size = 16 * 1024

    def record(index):
        return index.to_bytes(8, "little") + bytes([index % 251]) * (record_size - 8)

    def writer(path, first):
        writer_fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            for index in range(first, first + per_writer):
                data = record(index)
                require(os.write(writer_fd, data) == len(data), "short tagged append")
            os.fsync(writer_fd)
        finally:
            os.close(writer_fd)

    workers = [Call(writer, paths[0], 0).start(), Call(writer, paths[1], per_writer).start()]
    for worker in workers:
        worker.finish(35, "tagged long stream")
    payload = read_exact(backing)
    require(payload.startswith(prefix), "an append overwrote the remote prefix")
    payload = payload[len(prefix):]
    require(len(payload) == 2 * per_writer * record_size, "tagged stream has wrong length")
    seen = set()
    previous = {0: -1, per_writer: per_writer - 1}
    for position in range(2 * per_writer):
        data = payload[position * record_size:(position + 1) * record_size]
        require(len(data) == record_size, "truncated tagged record")
        index = int.from_bytes(data[:8], "little")
        require(index < 2 * per_writer and index not in seen, "duplicate or invalid record %d" % index)
        require(data == record(index), "corrupt tagged record %d" % index)
        owner = (index // per_writer) * per_writer
        require(index > previous[owner], "per-writer order violation at record %d" % index)
        previous[owner] = index
        seen.add(index)
    require(seen == set(range(2 * per_writer)), "incomplete tagged record set")
    print("PASS: long tagged streams, remote prefix, cross-mount uniqueness and per-writer order")


def case_backpressure(args):
    backing = os.path.join(args.export, "backpressure.bin")
    fd = os.open(os.path.join(args.mnt, "backpressure.bin"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    groups = [block(10), block(11), block(12)]
    accepted = []
    errors = []
    done = threading.Event()
    stopped = True
    stop_server(args.server_pid)

    def writer():
        try:
            for index, data in enumerate(groups):
                require(os.write(fd, data) == len(data), "short backpressure append")
                accepted.append(index)
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()

    worker = threading.Thread(target=writer, daemon=True)
    try:
        worker.start()
        deadline = time.monotonic() + 2
        while len(accepted) < 2 and not done.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        require(len(accepted) == 2 and not done.is_set(),
                "first two whole callbacks were not accepted locally: %r %r" % (accepted, errors))
        require(not done.wait(0.5) and accepted == [0, 1],
                "third callback did not encounter bounded backpressure: %r" % accepted)
        print("PASS: two 256 KiB callbacks returned early; third blocked behind bounded queue")
        resume_server(args.server_pid)
        stopped = False
        require(done.wait(15), "paused writer did not finish after server resume")
        require(not errors, "backpressure writer failed: %r" % errors)
        require(accepted == [0, 1, 2], "writer completion set differs after resume")
        Call(os.fsync, fd).start().finish(10, "backpressure fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(fd)
    require(read_exact(backing) == b"".join(groups), "backpressure readback mismatch")
    print("PASS: resumed queue drained without loss or reordering")


def case_idle(args):
    backing = os.path.join(args.export, "idle.bin")
    fd = os.open(os.path.join(args.mnt, "idle.bin"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    try:
        initial_groups = [block(20), block(21), block(22)]
        initial = b"".join(initial_groups)
        Call(write_groups, fd, initial_groups).start().finish(10, "idle initial writes")
        wait_remote(backing, initial, "initial idle propagation")
        tail = block(23, 64 * 1024)
        Call(write_groups, fd, [tail]).start().finish(10, "idle tail write")
        wait_remote(backing, initial + tail, "tail idle propagation")
        print("PASS: idle dispatch reached remote EOF twice while writer fd stayed open")
    finally:
        os.close(fd)


def one_drain(args, use_close, tag):
    label = "close" if use_close else "fsync"
    name = "drain-%s.bin" % label
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    groups = [block(tag), block(tag + 1)]
    stopped = True
    stop_server(args.server_pid)
    drain = None
    try:
        Call(write_groups, fd, groups).start().finish(2, "%s early queue" % label)
        drain = Call(os.close if use_close else os.fsync, fd).start()
        drain.require_blocked(0.35, label)
        resume_server(args.server_pid)
        stopped = False
        drain.finish(15, label + " drain")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if not use_close:
            os.close(fd)
    require(read_exact(backing) == b"".join(groups), "%s drain bytes differ" % label)
    print("PASS: %s blocked while paused, then drained exact queued bytes" % label)


def case_drain(args):
    one_drain(args, False, 30)
    one_drain(args, True, 32)


def one_sync(args, sync_flag, label, tag):
    name = label + ".bin"
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | sync_flag, 0o600)
    data = block(tag)
    stopped = True
    stop_server(args.server_pid)
    try:
        writer = Call(write_groups, fd, [data]).start()
        writer.require_blocked(0.5, label + " write")
        resume_server(args.server_pid)
        stopped = False
        writer.finish(15, label + " strict write")
        Call(os.fsync, fd).start().finish(10, label + " fsync")
    finally:
        if stopped:
            resume_server(args.server_pid)
        os.close(fd)
    require(read_exact(backing) == data, label + " payload differs")
    print("PASS: %s did not return before a server response" % label)


def case_sync(args):
    one_sync(args, os.O_SYNC, "O_SYNC", 40)
    one_sync(args, os.O_DSYNC, "O_DSYNC", 41)


def case_disconnect(args):
    name = "disconnect.bin"
    path = os.path.join(args.mnt, name)
    backing = os.path.join(args.export, name)
    prefix = block(50, 64 * 1024)
    abandoned = [block(51), block(52)]
    after = block(53, 64 * 1024)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    Call(write_groups, fd, [prefix]).start().finish(10, "disconnect prefix write")
    Call(os.fsync, fd).start().finish(10, "disconnect prefix fsync")

    stopped = True
    stop_server(args.server_pid)
    fsync = None
    fd_open = True
    try:
        Call(write_groups, fd, abandoned).start().finish(2, "disconnect abandoned writes")
        fsync = Call(os.fsync, fd).start()
        fsync.require_blocked(0.25, "ambiguous fsync")
        os.kill(args.server_pid, signal.SIGKILL)
        stopped = False
        wait_path(args.restart_marker, 15, "replacement server marker")
        sync_error = fsync.outcome(15, "disconnect fsync")
        close_error = Call(os.close, fd).start().outcome(10, "disconnect close")
        fd_open = False
        require(isinstance(sync_error, OSError) or isinstance(close_error, OSError),
                "disconnect ambiguity was not reported by fsync or close")
        print("PASS: disconnected queued writes reported ambiguity at fsync/close")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass

    new_fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        Call(write_groups, new_fd, [after]).start().finish(15, "post-reconnect append")
        Call(os.fsync, new_fd).start().finish(10, "post-reconnect fsync")
    finally:
        os.close(new_fd)
    require(read_exact(backing) == prefix + after,
            "abandoned writes were replayed or committed across disconnect")
    print("PASS: reconnect preserved prefix plus new append, with no abandoned-write replay")


def case_efbig(args):
    name = "efbig.bin"
    backing = os.path.join(args.export, name)
    fd = os.open(os.path.join(args.mnt, name),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    prefix_groups = [block(tag) for tag in range(60, 64)]
    prefix = b"".join(prefix_groups)
    require(len(prefix) == EFBIG_LIMIT, "internal EFBIG prefix size error")
    stopped = False
    fd_open = True
    try:
        Call(write_groups, fd, prefix_groups).start().finish(15, "EFBIG prefix writes")
        Call(os.fsync, fd).start().finish(10, "EFBIG prefix fsync")
        require(read_exact(backing) == prefix, "EFBIG initial prefix differs")

        stop_server(args.server_pid)
        stopped = True
        Call(write_groups, fd, [block(64)]).start().finish(2, "early over-limit append")
        fsync = Call(os.fsync, fd).start()
        fsync.require_blocked(0.35, "deferred EFBIG fsync")
        resume_server(args.server_pid)
        stopped = False
        sync_error = fsync.outcome(15, "EFBIG fsync drain")
        close_error = Call(os.close, fd).start().outcome(10, "EFBIG close drain")
        fd_open = False
        errors = [error for error in (sync_error, close_error) if error is not None]
        require(any(isinstance(error, OSError) and error.errno == errno.EFBIG for error in errors),
                "deferred EFBIG was not reported at fsync/close: %r" % errors)
        actual = read_exact(backing)
        require(actual == prefix,
                "EFBIG left a non-prefix/corrupt payload: %d of %d bytes" % (len(actual), len(prefix)))
        print("PASS: over-limit write returned early; fsync/close reported real EFBIG")
        print("PASS: RLIMIT_FSIZE backend retained the exact contiguous 1 MiB prefix")
    finally:
        if stopped:
            resume_server(args.server_pid)
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass


CASES = {
    "streams": case_streams,
    "backpressure": case_backpressure,
    "idle": case_idle,
    "drain": case_drain,
    "sync": case_sync,
    "disconnect": case_disconnect,
    "efbig": case_efbig,
}


def clean_child_env():
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("VBAURFS_"):
            del env[key]
    return env


def free_port():
    import socket
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class Fixture:
    def __init__(self, label, mounts, file_limit=None):
        base = os.environ.get("VBAURFS_TEST_ROOT") or os.environ.get("TMPDIR")
        if base:
            os.makedirs(base, mode=0o700, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix="vbaurfs-buffered-%s." % label, dir=base)
        os.chmod(self.root, 0o711)
        self.export = os.path.join(self.root, "export")
        self.mnt = os.path.join(self.root, "mnt")
        self.mnt2 = os.path.join(self.root, "mnt2") if mounts == 2 else None
        os.mkdir(self.export)
        os.mkdir(self.mnt)
        if self.mnt2:
            os.mkdir(self.mnt2)
        self.token = os.path.join(self.root, "token")
        with open(self.token, "w") as stream:
            stream.write(os.urandom(32).hex() + "\n")
        os.chmod(self.token, 0o600)
        self.port = free_port()
        self.file_limit = file_limit
        self.server = None
        self.server_generation = 0
        self.clients = []
        self.mounts = []
        self.case_processes = []
        self.restart_marker = os.path.join(self.root, "server-restarted")
        self.closed = False
        self.cleanup_errors = []

    def start_server(self):
        generation = self.server_generation
        self.server_generation += 1
        log_path = os.path.join(self.root, "server-%d.log" % generation)
        argv = [SERVER, "--listen", "127.0.0.1:%d" % self.port,
                "--export", self.export, "--auth-token-file", self.token]
        kwargs = {"env": clean_child_env(), "start_new_session": True}
        # The log is inherited by the child; the parent does not retain an NFS FD.
        log = open(log_path, "w")
        kwargs["stdout"] = log
        kwargs["stderr"] = subprocess.STDOUT
        try:
            if self.file_limit is None:
                self.server = subprocess.Popen(argv, **kwargs)
            else:
                old_limit = resource.getrlimit(resource.RLIMIT_FSIZE)

                def set_soft_limit():
                    resource.setrlimit(resource.RLIMIT_FSIZE, (self.file_limit, old_limit[1]))

                old_handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                try:
                    self.server = subprocess.Popen(argv, restore_signals=False,
                                                   preexec_fn=set_soft_limit, **kwargs)
                finally:
                    signal.signal(signal.SIGXFSZ, old_handler)
                require(resource.getrlimit(resource.RLIMIT_FSIZE) == old_limit,
                        "parent RLIMIT_FSIZE changed during server spawn")
        finally:
            log.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                raise RuntimeError("server exited during startup: %s" % read_exact(log_path).decode(errors="replace"))
            if "exporting" in read_exact(log_path).decode(errors="replace"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("server readiness timed out: %s" % read_exact(log_path).decode(errors="replace"))
        if self.file_limit is not None:
            self.verify_file_limit()

    def verify_file_limit(self):
        with open("/proc/%d/limits" % self.server.pid, "r") as stream:
            rows = stream.read().splitlines()
        row = next((line for line in rows if line.startswith("Max file size")), None)
        require(row is not None, "server Max file size row missing")
        fields = row.split()
        require(fields[3] == str(self.file_limit) and fields[5] == "bytes",
                "server soft RLIMIT_FSIZE was not installed: %s" % row)
        with open("/proc/%d/status" % self.server.pid, "r") as stream:
            status = stream.read().splitlines()
        ignored = next((line for line in status if line.startswith("SigIgn:")), None)
        require(ignored is not None and
                (int(ignored.split()[1], 16) & (1 << (signal.SIGXFSZ - 1))) != 0,
                "server does not ignore SIGXFSZ")

    def start_clients(self):
        for mount in ([self.mnt, self.mnt2] if self.mnt2 else [self.mnt]):
            index = len(self.clients)
            log_path = os.path.join(self.root, "client-%d.log" % index)
            argv = [CLIENT, "--server", "127.0.0.1:%d" % self.port,
                    "--mount", mount, "--auth-token-file", self.token,
                    "--foreground", "--buffered-append"]
            with open(log_path, "w") as log:
                client = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                          env=clean_child_env(), start_new_session=True)
            self.clients.append(client)
            self.mounts.append(mount)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not os.path.ismount(mount):
                require(client.poll() is None,
                        "client exited before mount: %s" % read_exact(log_path).decode(errors="replace"))
                time.sleep(0.05)
            require(os.path.ismount(mount),
                    "client did not mount: %s" % read_exact(log_path).decode(errors="replace"))

    def unmount_one(self, mount):
        deadline = time.monotonic() + 8
        lazy = False
        last_error = b""
        while time.monotonic() < deadline:
            if not os.path.ismount(mount):
                return
            try:
                command = [FUSERMOUNT, "-uz" if lazy else "-u", mount]
                result = subprocess.run(command, capture_output=True, timeout=3)
                if result.returncode == 0:
                    return
                last_error = result.stderr
                text = last_error.decode(errors="replace")
                if "Permission denied" in text:
                    lazy = True
                elif "Device or resource busy" not in text and lazy:
                    break
            except subprocess.TimeoutExpired as error:
                last_error = str(error).encode()
            if time.monotonic() + 1 >= deadline:
                lazy = True
            time.sleep(0.05)
        self.cleanup_errors.append("unmount %s failed: %s" %
                                   (mount, last_error.decode(errors="replace")))

    @staticmethod
    def reap(process, label, errors):
        if process is None:
            return
        try:
            if process.poll() is None:
                process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                if label == "server":
                    resume_server(process.pid)
                process.terminate()
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    errors.append("%s pid %d did not reap" % (label, process.pid))
            except ProcessLookupError:
                pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        # Unmount before signaling any endpoint so flush/release can complete.
        for mount in reversed(self.mounts):
            self.unmount_one(mount)
        for child in reversed(self.case_processes):
            self.reap(child, "case", self.cleanup_errors)
        for client in reversed(self.clients):
            self.reap(client, "client", self.cleanup_errors)
        self.reap(self.server, "server", self.cleanup_errors)
        for mount in self.mounts:
            if os.path.ismount(mount):
                self.cleanup_errors.append("mount remains: %s" % mount)
        if self.cleanup_errors:
            raise RuntimeError("fixture cleanup failed: %s" % self.cleanup_errors)

    def remove_root(self):
        require(self.closed, "cannot remove live fixture root")
        if os.path.ismount(self.root) or any(os.path.ismount(mount) for mount in self.mounts):
            raise RuntimeError("refusing to delete a mounted fixture root: %s" % self.root)
        shutil.rmtree(self.root)

    def run_case(self, name, restart_server=False):
        print("CASE: " + name, flush=True)
        argv = [sys.executable, os.path.abspath(__file__), "--run-case", name,
                "--export", self.export, "--mnt", self.mnt,
                "--server-pid", str(self.server.pid), "--restart-marker", self.restart_marker]
        if self.mnt2:
            argv += ["--mnt2", self.mnt2]
        child = subprocess.Popen(argv, env=clean_child_env())
        self.case_processes.append(child)
        deadline = time.monotonic() + CASE_TIMEOUT
        restarted = False
        try:
            while True:
                result = child.poll()
                if result is not None:
                    require(result == 0, "case %s exited %d; logs: %s" % (name, result, self.root))
                    require(not restart_server or restarted,
                            "disconnect case completed without a server restart")
                    return
                server_result = self.server.poll()
                if server_result is not None:
                    self.server.wait()
                    require(restart_server and not restarted,
                            "server exited %s during case %s" % (server_result, name))
                    self.start_server()
                    with open(self.restart_marker, "x") as marker:
                        marker.write("ready\n")
                    restarted = True
                require(time.monotonic() < deadline, "case %s exceeded %ds" % (name, CASE_TIMEOUT))
                time.sleep(0.02)
        except BaseException:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # close() retries the same exact PID after lazy unmount releases
                # any fatal FUSE request; never wait forever on a wedged case.
                pass
            raise


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-case", choices=sorted(CASES), help=argparse.SUPPRESS)
    parser.add_argument("--export", help=argparse.SUPPRESS)
    parser.add_argument("--mnt", help=argparse.SUPPRESS)
    parser.add_argument("--mnt2", help=argparse.SUPPRESS)
    parser.add_argument("--server-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--restart-marker", default="", help=argparse.SUPPRESS)
    return parser.parse_args()


def preflight():
    global CLIENT, SERVER, FUSERMOUNT
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    CLIENT = os.path.realpath(os.environ.get("VBAURFS_CLIENT", os.path.join(root, "build", "vbaurfs-client")))
    SERVER = os.path.realpath(os.environ.get("VBAURFS_SERVER", os.path.join(root, "build", "vbaurfs-server")))
    for label, path in (("client", CLIENT), ("server", SERVER)):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise RuntimeError("%s binary not executable: %s" % (label, path))
    FUSERMOUNT = shutil.which("fusermount3") or shutil.which("fusermount")
    if not FUSERMOUNT or not os.path.exists("/dev/fuse"):
        print("SKIP: FUSE device or fusermount unavailable", file=sys.stderr)
        return False
    return True


def main():
    args = parse_args()
    if args.run_case:
        CASES[args.run_case](args)
        return 0
    if not preflight():
        return 77
    result = 0
    try:
        normal = Fixture("normal", mounts=2)
        FIXTURES.append(normal)
        normal.start_server()
        normal.start_clients()
        for name in ("streams", "backpressure", "idle", "drain", "sync"):
            normal.run_case(name)
        normal.run_case("disconnect", restart_server=True)
        normal.close()

        limited = Fixture("efbig", mounts=1, file_limit=EFBIG_LIMIT)
        FIXTURES.append(limited)
        limited.start_server()
        limited.start_clients()
        limited.run_case("efbig")
        limited.close()
        print("PASS: buffered append mounted regression")
    except BaseException:
        traceback.print_exc()
        result = 2
    finally:
        for fixture in reversed(FIXTURES):
            try:
                fixture.close()
            except BaseException as error:
                print("FAIL: %s" % error, file=sys.stderr)
                result = 2
        if result == 0:
            for fixture in FIXTURES:
                try:
                    fixture.remove_root()
                except BaseException as error:
                    print("FAIL: fixture residue %s: %s" % (fixture.root, error), file=sys.stderr)
                    result = 2
        else:
            for fixture in FIXTURES:
                print("LOGS: %s" % fixture.root, file=sys.stderr)
    return result


if __name__ == "__main__":
    sys.exit(main())
