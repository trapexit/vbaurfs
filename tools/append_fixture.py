"""Shared mounted-fixture supervisor and helpers for vbaurfs regressions.

One private server + N clients/mounts per fixture. The export and mounts
default to /dev/shm (VBAURFS_TEST_EXPORT_ROOT); logs go under TMPDIR
(VBAURFS_TEST_LOG_ROOT). Teardown unmounts before signaling any endpoint.

Verdict policies live in the individual test files; this module holds the
shared fixture lifecycle, data builders, and byte-exactness helpers.
"""

import os
import resource
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time

CHUNK = 1 << 20


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def fail(message):
    raise AssertionError(message)


def note(message):
    print("NOTE " + message, flush=True)


def read_exact(path):
    with open(path, "rb") as stream:
        return stream.read()


def tail(path, lines=12):
    try:
        with open(path, "rb") as handle:
            return b"\n".join(handle.read().splitlines()[-lines:]).decode(
                "ascii", "replace")
    except OSError as error:
        return "<unreadable: %s>" % error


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
        require(self.done.wait(timeout), "%s did not complete within %.1fs"
                % (label, timeout))
        return self.error

    def finish(self, timeout, label):
        error = self.outcome(timeout, label)
        if error is not None:
            raise error
        return self.value

    def require_blocked(self, duration, label):
        require(not self.done.wait(duration),
                "%s completed while it should have been blocked: %r"
                % (label, self.error or self.value))


def clean_child_env():
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("VBAURFS_"):
            del env[key]
    return env


def free_port():
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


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
    """SIGSTOP the server and verify the stop.

    Prefers waitpid(WUNTRACED) when this process is the server's parent;
    falls back to /proc state polling inside case subprocesses, which are
    not the server's parent.
    """
    os.kill(pid, signal.SIGSTOP)
    try:
        _, status = os.waitpid(pid, os.WUNTRACED)
        require(os.WIFSTOPPED(status),
                "server did not stop (status 0x%x)" % status)
    except ChildProcessError:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = process_state(pid)
            if state in ("T", "t"):
                return
            require(state not in ("Z", "missing"),
                    "server exited while being paused")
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


# ---------------------------------------------------------------- data ----

def nonzero_pattern(size, seed):
    """Deterministic bytes in 1..253, never zero, for the given length."""
    block = bytes(((seed + (i % 251)) % 253) + 1 for i in range(4096))
    reps, rem = divmod(size, len(block))
    return block * reps + block[:rem]


def append_record(index, size):
    header = struct.pack("<Q", index)
    body = bytes((((index * 7) + (j % 251)) % 253) + 1 for j in range(size - 8))
    return header + body


def first_mismatch(expected, actual):
    common = min(len(expected), len(actual))
    for index in range(common):
        if expected[index] != actual[index]:
            return ("byte %d: expected 0x%02x got 0x%02x"
                    % (index, expected[index], actual[index]))
    if len(expected) != len(actual):
        return ("length %d, expected %d" % (len(actual), len(expected)))
    return None


def require_exact_bytes(expected, actual, what):
    mismatch = first_mismatch(bytes(expected), bytes(actual))
    if mismatch is not None:
        fail("%s: returned bytes differ (%s)" % (what, mismatch))


# ------------------------------------------------------- verify helpers ----

def write_full(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def read_all_fd(fd, chunk=CHUNK):
    """pread the whole file to EOF without touching the shared offset."""
    chunks = []
    offset = 0
    while True:
        piece = os.pread(fd, chunk, offset)
        if not piece:
            break
        chunks.append(piece)
        offset += len(piece)
    return b"".join(chunks)


def prime_fd(fd, expected, what):
    seen = bytearray()
    offset = 0
    while True:
        piece = os.pread(fd, CHUNK, offset)
        if not piece:
            break
        seen += piece
        offset += len(piece)
    require_exact_bytes(bytes(expected), bytes(seen), what + " (priming read)")


def create_file(path, content, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        write_full(fd, content)
        os.fsync(fd)
    finally:
        os.close(fd)


def require_pair_identity(first, second, what):
    s1 = os.lstat(first)
    s2 = os.lstat(second)
    require(stat.S_ISREG(s1.st_mode), "%s: %s is not a regular file"
            % (what, first))
    require((s1.st_dev, s1.st_ino) == (s2.st_dev, s2.st_ino),
            "%s: the two names do not share one inode (a=(%d,%d) b=(%d,%d))"
            % (what, s1.st_dev, s1.st_ino, s2.st_dev, s2.st_ino))


def make_linked_pair(dir_a, dir_b, name, content):
    first = os.path.join(dir_a, name)
    second = os.path.join(dir_b, name)
    create_file(first, content)
    os.link(first, second)
    require_pair_identity(first, second, "hardlink pair %s" % name)
    return first, second


def require_exact_fd(fd, expected, what, deadline=15.0):
    """Whole-file read on an existing fd must complete and be exact."""
    data = Call(read_all_fd, fd).start().finish(deadline, what)
    require_exact_bytes(bytes(expected), data, what)


def _fresh_open_read(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        return read_all_fd(fd)
    finally:
        os.close(fd)


def require_fresh(arm, path, expected, what, deadline=15.0,
                  allow_block=False):
    """Fresh ordinary open of a path must return the exact bytes.

    With allow_block (buffered arm), a read still blocked at the deadline
    is accepted and verified after flush instead.
    """
    call = Call(_fresh_open_read, path)
    call.start()
    if not call.done.wait(deadline):
        require(allow_block, "%s: fresh open read did not complete within "
                             "%.1fs" % (what, deadline))
        note("%s: fresh open read blocked within the %.1fs window "
             "(accepted; verified after flush)" % (what, deadline))
        return
    require_exact_bytes(bytes(expected), call.finish(deadline, what), what)


def require_stat_size(path, expected, what):
    size = os.stat(path).st_size
    require(size == len(expected), "%s: %s size %d, expected %d"
            % (what, path, size, len(expected)))


def require_backend(fixture, mount_path, expected, what):
    backend = fixture.backend_path(mount_path)
    with open(backend, "rb") as handle:
        actual = handle.read()
    require_exact_bytes(bytes(expected), actual,
                        what + " (server export readback %s)" % backend)


def policy_read_fd(arm, fd, expected, what, window=4.0):
    """At-write-return read of an O_APPEND/buffered handle.

    strict: exact bytes required immediately. buffered: exact bytes or a
    bounded block; staleness and partial views fail in both arms.
    """
    if arm.strict:
        require_exact_fd(fd, expected, what)
        return "exact"
    call = Call(read_all_fd, fd)
    call.start()
    if call.done.wait(window):
        require_exact_bytes(bytes(expected), call.finish(window, what), what)
        return "exact"
    note("%s: primed alias read blocked within the %.1fs window while "
         "buffered data is unflushed (accepted; verified after flush)"
         % (what, window))
    return "blocked"


def policy_fresh(arm, path, expected, what):
    require_fresh(arm, path, expected, what, deadline=4.0,
                  allow_block=not arm.strict)


# ----------------------------------------------------------- supervisor ----

def _fixture_base(override_env, fallback):
    base = os.environ.get(override_env) or fallback
    if base and not os.path.isdir(base):
        base = None
    return base


class Fixture:
    """One private vbaurfs server plus one or two clients/mounts.

    The export, mounts, and token live under a private tmpfs root
    (/dev/shm by default); every log lives under a separate TMPDIR root.
    Teardown unmounts before terminating any endpoint and raises only
    after recording every cleanup failure.
    """

    def __init__(self, label, server_bin, client_bin, mounts=1,
                 file_limit=None, client_args=None, fusermount=None):
        data_base = _fixture_base("VBAURFS_TEST_EXPORT_ROOT", "/dev/shm")
        self.root = tempfile.mkdtemp(prefix="vbaurfs-fixture-%s." % label,
                                     dir=data_base)
        os.chmod(self.root, 0o711)
        log_base = _fixture_base("VBAURFS_TEST_LOG_ROOT",
                                 os.environ.get("TMPDIR"))
        if log_base:
            self.log_root = tempfile.mkdtemp(
                prefix="vbaurfs-fixture-%s-logs." % label, dir=log_base)
        else:
            self.log_root = os.path.join(self.root, "logs")
            os.mkdir(self.log_root)
        self.label = label
        self.server_bin = server_bin
        self.client_bin = client_bin
        self.fusermount = fusermount or (shutil.which("fusermount3")
                                         or shutil.which("fusermount"))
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
        self.client_args = list(client_args or [])
        self.server = None
        self.server_generation = 0
        self.clients = []
        self.mounts = []
        self.case_processes = []
        self.restart_marker = os.path.join(self.root, "server-restarted")
        self.closed = False
        self.cleanup_errors = []

    @property
    def server_pid(self):
        require(self.server is not None, "fixture server is not running")
        return self.server.pid

    def start_server(self):
        generation = self.server_generation
        self.server_generation += 1
        log_path = os.path.join(self.log_root, "server-%d.log" % generation)
        argv = [self.server_bin, "--listen", "127.0.0.1:%d" % self.port,
                "--export", self.export, "--auth-token-file", self.token]
        kwargs = {"env": clean_child_env(), "start_new_session": True}
        # The log is inherited by the child; the parent does not retain an
        # NFS fd on it.
        log = open(log_path, "w")
        kwargs["stdout"] = log
        kwargs["stderr"] = subprocess.STDOUT
        try:
            if self.file_limit is None:
                self.server = subprocess.Popen(argv, **kwargs)
            else:
                old_limit = resource.getrlimit(resource.RLIMIT_FSIZE)

                def set_soft_limit():
                    resource.setrlimit(resource.RLIMIT_FSIZE,
                                       (self.file_limit, old_limit[1]))

                old_handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                try:
                    self.server = subprocess.Popen(
                        argv, restore_signals=False,
                        preexec_fn=set_soft_limit, **kwargs)
                finally:
                    signal.signal(signal.SIGXFSZ, old_handler)
                require(resource.getrlimit(resource.RLIMIT_FSIZE)
                        == old_limit,
                        "parent RLIMIT_FSIZE changed during server spawn")
        finally:
            log.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                raise RuntimeError("server exited during startup: %s"
                                   % read_exact(log_path).decode(
                                       errors="replace"))
            if "exporting" in read_exact(log_path).decode(errors="replace"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("server readiness timed out: %s"
                               % read_exact(log_path).decode(
                                   errors="replace"))
        if self.file_limit is not None:
            self.verify_file_limit()

    def verify_file_limit(self):
        with open("/proc/%d/limits" % self.server.pid, "r") as stream:
            rows = stream.read().splitlines()
        row = next((line for line in rows
                    if line.startswith("Max file size")), None)
        require(row is not None, "server Max file size row missing")
        fields = row.split()
        require(fields[3] == str(self.file_limit)
                and fields[5] == "bytes",
                "server soft RLIMIT_FSIZE was not installed: %s" % row)
        with open("/proc/%d/status" % self.server.pid, "r") as stream:
            status = stream.read().splitlines()
        ignored = next((line for line in status
                        if line.startswith("SigIgn:")), None)
        require(ignored is not None and
                (int(ignored.split()[1], 16)
                 & (1 << (signal.SIGXFSZ - 1))) != 0,
                "server does not ignore SIGXFSZ")

    def start_clients(self):
        for mount in ([self.mnt, self.mnt2] if self.mnt2 else [self.mnt]):
            index = len(self.clients)
            log_path = os.path.join(self.log_root,
                                    "client-%d.log" % index)
            argv = [self.client_bin,
                    "--server", "127.0.0.1:%d" % self.port,
                    "--mount", mount, "--auth-token-file", self.token,
                    "--foreground"] + self.client_args
            with open(log_path, "w") as log:
                client = subprocess.Popen(
                    argv, stdout=log, stderr=subprocess.STDOUT,
                    env=clean_child_env(), start_new_session=True)
            self.clients.append(client)
            self.mounts.append(mount)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not os.path.ismount(mount):
                require(client.poll() is None,
                        "client exited before mount: %s"
                        % read_exact(log_path).decode(errors="replace"))
                time.sleep(0.05)
            require(os.path.ismount(mount),
                    "client did not mount: %s"
                    % read_exact(log_path).decode(errors="replace"))

    def backend_path(self, mount_path):
        rel = os.path.relpath(mount_path, self.mnt)
        require(not rel.startswith(".." + os.sep) and rel != "..",
                "path %s is outside the mount" % mount_path)
        return os.path.join(self.export, rel)

    def unmount_one(self, mount):
        deadline = time.monotonic() + 8
        lazy = False
        last_error = b""
        while time.monotonic() < deadline:
            if not os.path.ismount(mount):
                return
            try:
                command = [self.fusermount,
                           "-uz" if lazy else "-u", mount]
                result = subprocess.run(command, capture_output=True,
                                        timeout=3)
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
        self.cleanup_errors.append("unmount %s failed: %s"
                                   % (mount,
                                      last_error.decode(errors="replace")))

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
                    errors.append("%s pid %d did not reap"
                                  % (label, process.pid))
            except ProcessLookupError:
                pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        # Unmount before signaling any endpoint so flush/release completes.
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
            raise RuntimeError("fixture cleanup failed: %s"
                               % self.cleanup_errors)

    def remove_root(self):
        require(self.closed, "cannot remove live fixture roots")
        if os.path.ismount(self.root) or any(os.path.ismount(mount)
                                             for mount in self.mounts):
            raise RuntimeError("refusing to delete a mounted fixture root: "
                               "%s" % self.root)
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.log_root, ignore_errors=True)

    def run_case_argv(self, argv, name, timeout, restart_server=False):
        """Run one case in a bounded subprocess, supervising server restarts.

        A case subprocess isolates wedged FUSE requests from this
        supervisor; the same fixture PID is retried after a lazy unmount
        releases any fatal FUSE request, so the parent never waits forever
        on a wedged case.
        """
        child = subprocess.Popen(argv, env=clean_child_env())
        self.case_processes.append(child)
        deadline = time.monotonic() + timeout
        restarted = False
        try:
            while True:
                result = child.poll()
                if result is not None:
                    require(result == 0, "case %s exited %d; logs: %s"
                            % (name, result, self.log_root))
                    require(not restart_server or restarted,
                            "case %s completed without a server restart"
                            % name)
                    return
                server_result = self.server.poll()
                if server_result is not None:
                    self.server.wait()
                    require(restart_server and not restarted,
                            "server exited %s during case %s"
                            % (server_result, name))
                    self.start_server()
                    with open(self.restart_marker, "x") as marker:
                        marker.write("ready\n")
                    restarted = True
                require(time.monotonic() < deadline,
                        "case %s exceeded %ds" % (name, timeout))
                time.sleep(0.02)
        except BaseException:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # close() retries the same exact PID after the lazy unmount
                # releases any fatal FUSE request; never wait forever.
                pass
            raise
