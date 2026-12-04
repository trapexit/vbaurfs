#!/usr/bin/env python3
"""vbaurfs scorecard battery: vbaurfs vs SSHFS vs client-local tmpfs.

Loopback quick pre-check (server and client on this host, export on /dev/shm):
  python3 -B tools/scorecard.py --loopback --profile quick --rounds 2 --arms vb,local

Lab battery (run on the client host; the server runs on --server-host over ssh):
  python3 -B tools/scorecard.py --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \\
      --profile full --rounds 5 --arms vb,ssh373,ssh377x4,local

Every trial uses a fresh mount and fresh files. Timing rounds run with
VBAURFS_METRICS unset; --diagnostic adds one instrumented round that yields
RPCs per op. See tools/scorecard.md for columns, arms and cells.

The same file is the server-host agent: the driver streams this source over
ssh (or a local pipe in loopback mode) and talks JSON lines to it. The agent
owns the vbaurfs server, the export tree and SSHFS sftp-server markers, and
tears all of them down when its stdin closes, its sshd session disappears or
it receives SIGTERM/SIGHUP.
"""
import argparse
import ctypes
import datetime
import hashlib
import json
import os
import platform
import queue
import random
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

MIB = 1 << 20
GIB = 1 << 30
SELF = os.path.abspath(globals().get("__file__") or "scorecard.py")
TOOLS = os.path.dirname(SELF)
REPO = os.path.dirname(TOOLS)
SFTP_CANDIDATES = ("/usr/libexec/openssh/sftp-server", "/usr/lib/openssh/sftp-server",
                   "/usr/libexec/sftp-server", "/usr/lib/ssh/sftp-server")
AGENT_BOOTSTRAP = ("import sys;n=int(sys.stdin.buffer.readline());s=sys.stdin.buffer.read(n);"
                   "g={'__name__':'scorecard_agent'};exec(compile(s,'scorecard.py','exec'),g);"
                   "g['agent_main']()")
PATTERN_SEED = 0x5C0EC0DE
APPEND_RECORD = 16 * 1024

# --------------------------------------------------------------------------
# Shared helpers (driver, agent and workload subprocesses)
# --------------------------------------------------------------------------


def ns():
    return time.perf_counter_ns()


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as stream:
        for block in iter(lambda: stream.read(8 * MIB), b""):
            digest.update(block)
    return digest.hexdigest()


def scrubbed_env():
    return {key: value for key, value in os.environ.items() if not key.startswith("VBAURFS_")}


def tail_text(path, limit=4000):
    try:
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - limit))
            return stream.read().decode("ascii", "replace")
    except OSError as error:
        return "<unreadable: %s>" % error


_PATTERN = None


def pattern_block():
    """1 MiB of deterministic pseudo-random bytes used for every pre-created file."""
    global _PATTERN
    if _PATTERN is None:
        _PATTERN = random.Random(PATTERN_SEED).getrandbits(8 * MIB).to_bytes(MIB, "little")
    return _PATTERN


def append_record(index):
    block = pattern_block()
    return index.to_bytes(8, "little") + b"VBSCAPND" + block[16:APPEND_RECORD]


def append_digest(total):
    digest = hashlib.sha256()
    for index in range(total // APPEND_RECORD):
        digest.update(append_record(index))
    return digest.hexdigest()


def digest_entries(entries):
    """sha256 over sorted (relpath, size, sha256(content)) for a {relpath: bytes} tree."""
    digest = hashlib.sha256()
    for rel in sorted(entries):
        content = entries[rel]
        digest.update(rel.encode() + b"\0" + str(len(content)).encode() + b"\0" +
                      hashlib.sha256(content).digest())
    return digest.hexdigest()


def tree_digest(root):
    entries = {}
    for directory, unused, files in os.walk(root):
        for name in files:
            path = os.path.join(directory, name)
            with open(path, "rb") as stream:
                entries[os.path.relpath(path, root)] = stream.read()
    return digest_entries(entries), len(entries), sum(len(value) for value in entries.values())


def proc_sample(pid):
    """utime+stime ticks, start time and VmHWM of one process, or None if gone."""
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="ascii", errors="replace") as stream:
            data = stream.read()
        close = data.rindex(")")
        rest = data[close + 2:].split()
        sample = {"pid": pid, "comm": data[data.index("(") + 1:close],
                  "ppid": int(rest[1]), "ticks": int(rest[11]) + int(rest[12]),
                  "start": int(rest[19]), "hwm": None}
        with open("/proc/%d/status" % pid, "r", encoding="ascii", errors="replace") as stream:
            for line in stream:
                if line.startswith("VmHWM:"):
                    sample["hwm"] = int(line.split()[1]) * 1024
                    break
        return sample
    except (OSError, ValueError, IndexError):
        return None


def own_processes():
    """(pid, argv) for every process of this uid."""
    uid = os.getuid()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            if os.stat("/proc/%d" % pid).st_uid != uid:
                continue
            with open("/proc/%d/cmdline" % pid, "rb") as stream:
                argv = stream.read().split(b"\0")
        except OSError:
            continue
        yield pid, [part.decode("ascii", "replace") for part in argv if part]


def exe_of(pid):
    try:
        return os.path.realpath("/proc/%d/exe" % pid)
    except OSError:
        return None


def fs_type(path):
    path = os.path.realpath(path)
    best = ("", None)
    with open("/proc/self/mounts", "r", encoding="ascii", errors="replace") as stream:
        for line in stream:
            fields = line.split()
            point = fields[1].replace("\\040", " ")
            if (path == point or path.startswith(point.rstrip("/") + "/")) and len(point) > len(best[0]):
                best = (point, fields[2])
    return best[1]


def mounts_under(prefix):
    prefix = prefix.rstrip("/") + "/"
    with open("/proc/self/mounts", "r", encoding="ascii", errors="replace") as stream:
        return [line.strip() for line in stream if line.split()[1].startswith(prefix)]


def fusermount():
    return shutil.which("fusermount3") or shutil.which("fusermount")


def host_facts():
    facts = {"hostname": socket.gethostname(), "fqdn": socket.getfqdn(), "kernel": platform.release(),
             "loadavg": open("/proc/loadavg").read().strip(), "nproc": os.cpu_count(),
             "python": sys.version.split()[0], "clk_tck": os.sysconf("SC_CLK_TCK")}
    try:
        with open("/proc/cpuinfo", "r", encoding="ascii", errors="replace") as stream:
            facts["cpu"] = next((line.split(":", 1)[1].strip() for line in stream
                                 if line.startswith("model name")), None)
    except OSError:
        facts["cpu"] = None
    facts["inherited_vbaurfs_env"] = sorted(key for key in os.environ if key.startswith("VBAURFS_"))
    return facts


_LIBC = None


def libc():
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
        _LIBC.mmap.restype = ctypes.c_void_p
        _LIBC.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_long]
        _LIBC.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        _LIBC.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        _LIBC.syncfs.argtypes = [ctypes.c_int]
    return _LIBC


def resident_pages(fd, size):
    """(pages, resident pages) of an open file via mmap+mincore."""
    if size == 0:
        return 0, 0
    lib = libc()
    pages = (size + 4095) // 4096
    address = lib.mmap(None, size, 1, 1, fd, 0)  # PROT_READ, MAP_SHARED
    if address in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_errno(), "mmap failed")
    try:
        vector = (ctypes.c_ubyte * pages)()
        if lib.mincore(address, size, vector) != 0:
            raise OSError(ctypes.get_errno(), "mincore failed")
        return pages, sum(byte & 1 for byte in vector)
    finally:
        lib.munmap(address, size)


# --------------------------------------------------------------------------
# Backend agent: runs on the server host (remote or loopback) and, in-process,
# for the client-local arm.
# --------------------------------------------------------------------------


class Backend:
    def __init__(self):
        self.root = None
        self.export = None
        self.token = None
        self.toolroot = None
        self.server = None
        self.server_bin = None
        self.server_log = None
        self.echo_socket = None
        self.closed = False

    def dispatch(self, op, args):
        return getattr(self, "op_" + op)(**args)

    def inside(self, rel):
        path = os.path.realpath(os.path.join(self.export, rel))
        if not path.startswith(os.path.realpath(self.export) + os.sep):
            raise ValueError("path escapes export: %r" % rel)
        return path

    def op_hello(self):
        return host_facts()

    def op_setup(self, parent, prefix, token=None, server_src=None, toolroot=None):
        if not os.path.isabs(parent) or not os.path.isdir(parent):
            raise ValueError("export parent must be an existing absolute directory: %r" % parent)
        self.root = tempfile.mkdtemp(prefix=prefix, dir=parent)
        os.chmod(self.root, 0o711)
        self.export = os.path.join(self.root, "export")
        os.mkdir(self.export, 0o755)
        self.toolroot = toolroot
        result = {"root": self.root, "export": self.export, "export_fs": fs_type(self.export)}
        if token is not None:
            self.token = os.path.join(self.root, "auth.token")
            descriptor = os.open(self.token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(token)
        if server_src is not None:
            self.server_bin = os.path.join(self.root, "vbaurfs-server")
            shutil.copyfile(server_src, self.server_bin)
            os.chmod(self.server_bin, 0o755)
            result["server_sha256"] = sha256_file(self.server_bin)
            result["server_src_sha256"] = sha256_file(server_src)
            result["server_version"] = subprocess.run(
                [self.server_bin, "--version"], capture_output=True, env=scrubbed_env(),
                timeout=30).stdout.decode("ascii", "replace").strip()
        if toolroot:
            fio = os.path.join(toolroot, "usr/bin/fio")
            result["fio_sha256"] = sha256_file(fio) if os.path.exists(fio) else None
        return result

    def op_start_server(self, listen_ip, workers, extra):
        last = None
        for unused in range(3):
            probe = socket.socket()
            probe.bind((listen_ip, 0))
            port = probe.getsockname()[1]
            probe.close()
            endpoint = "%s:%d" % (listen_ip, port)
            argv = [self.server_bin, "--export", self.export, "--listen", endpoint,
                    "--workers", str(workers), "--auth-token-file", self.token] + list(extra)
            dump = subprocess.run(argv + ["--dump-config"], capture_output=True, env=scrubbed_env(),
                                  timeout=30).stdout.decode("ascii", "replace")
            with open(self.token) as stream:
                if stream.read().strip() in dump:
                    raise RuntimeError("server --dump-config exposed the token")
            self.server_log = os.path.join(self.root, "server.log")
            # setpriv execs the server in place (same PID) with PDEATHSIG so it
            # dies with this agent even if the agent is SIGKILLed.
            setpriv = shutil.which("setpriv")
            launch = ([setpriv, "--pdeathsig", "TERM", "--"] if setpriv else []) + argv
            with open(self.server_log, "ab") as log:
                self.server = subprocess.Popen(launch, stdin=subprocess.DEVNULL, stdout=log,
                                               stderr=subprocess.STDOUT, env=scrubbed_env(),
                                               start_new_session=True)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if self.server.poll() is not None:
                    break
                if "vbaurfs-server exporting" in tail_text(self.server_log):
                    exe = exe_of(self.server.pid)
                    if exe != os.path.realpath(self.server_bin):
                        raise RuntimeError("server exe mismatch: %r" % exe)
                    return {"endpoint": endpoint, "pid": self.server.pid, "exe": exe,
                            "argv": argv, "dump_config": dump}
                time.sleep(0.05)
            last = tail_text(self.server_log)
            self.stop_server()
        raise RuntimeError("server did not start: %s" % last)

    def op_prep(self, dir, files=(), empty=0):
        path = self.inside(dir)
        os.makedirs(path, exist_ok=False)
        block = pattern_block()
        for name, size in files:
            with open(os.path.join(path, name), "wb") as stream:
                left = size
                while left:
                    piece = min(left, len(block))
                    stream.write(block[:piece])
                    left -= piece
        for index in range(empty):
            os.close(os.open(os.path.join(path, "e%06d" % index), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        return {"dir": path, "files": len(files), "empty": empty}

    def op_evict(self, dir):
        """fdatasync + POSIX_FADV_DONTNEED every file; mincore residency before and after."""
        path = self.inside(dir)
        totals = {"files": 0, "pages": 0, "resident_before": 0, "resident_after": 0,
                  "method": "fdatasync+posix_fadvise(POSIX_FADV_DONTNEED); residency via mmap+mincore",
                  "fs": fs_type(path), "errors": []}
        for directory, unused, names in os.walk(path):
            for name in names:
                fd = os.open(os.path.join(directory, name), os.O_RDONLY)
                try:
                    size = os.fstat(fd).st_size
                    pages, before = resident_pages(fd, size)
                    os.fdatasync(fd)
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                    unused_pages, after = resident_pages(fd, size)
                    totals["files"] += 1
                    totals["pages"] += pages
                    totals["resident_before"] += before
                    totals["resident_after"] += after
                except OSError as error:
                    totals["errors"].append("%s: %s" % (name, error))
                finally:
                    os.close(fd)
        return totals

    def op_files(self, dir, names, sha=False):
        path = self.inside(dir)
        out = {}
        for name in names:
            full = os.path.join(path, name)
            row = {"size": os.stat(full).st_size}
            if sha:
                row["sha256"] = sha256_file(full)
            out[name] = row
        return out

    def op_tree(self, dir):
        path = self.inside(dir)
        digest, files, size = tree_digest(path)
        return {"digest": digest, "files": files, "bytes": size}

    def op_listdir(self, dir):
        return sorted(os.listdir(self.inside(dir)))

    def op_fio(self, dir, args, limit_s):
        """Run the pinned fio against files under the export (used for verify_only replays)."""
        fio = os.path.join(self.toolroot, "usr/bin/fio")
        env = scrubbed_env()
        env["LD_LIBRARY_PATH"] = os.path.join(self.toolroot, "usr/lib64")
        argv = [fio, "--output-format=json", "--directory=" + self.inside(dir)] + list(args)
        result = subprocess.run(argv, capture_output=True, env=env, timeout=limit_s, cwd=self.root)
        text = result.stdout.decode("ascii", "replace")
        row = {"returncode": result.returncode, "stderr": result.stderr.decode("ascii", "replace")[-2000:]}
        try:
            data = json.loads(text[text.index("{"):])
            job = data["jobs"][0]
            row.update({"error": job["error"], "read_ios": job["read"]["total_ios"],
                        "read_bytes": job["read"]["io_bytes"]})
        except (ValueError, KeyError, IndexError) as error:
            row["parse_error"] = str(error)
        return row

    def op_rmtree(self, dir):
        path = self.inside(dir)
        if mounts_under(path):
            raise RuntimeError("refusing to remove a tree with mounts: %s" % path)
        shutil.rmtree(path, ignore_errors=False)
        return {"removed": path}

    def op_sftp_marker(self, name):
        target = next((path for path in SFTP_CANDIDATES if os.access(path, os.X_OK)), None)
        if target is None:
            raise RuntimeError("no sftp-server binary found in %r" % (SFTP_CANDIDATES,))
        link = os.path.join(self.root, name)
        os.symlink(target, link)
        return {"marker": link, "target": target}

    def op_proc(self, pids=(), marker=None):
        """Samples for explicit pids, plus every process whose argv[0] is `marker`
        (an sftp-server started through a per-mount symlink) and its sshd parent."""
        samples = []
        seen = set()
        for pid in pids:
            sample = proc_sample(pid)
            if sample:
                samples.append(sample)
                seen.add(pid)
        if marker:
            for pid, argv in own_processes():
                if argv and argv[0] == marker and pid not in seen:
                    sample = proc_sample(pid)
                    if not sample:
                        continue
                    samples.append(sample)
                    seen.add(pid)
                    parent = proc_sample(sample["ppid"])
                    if parent and parent["comm"].startswith("sshd") and parent["pid"] not in seen:
                        samples.append(parent)
                        seen.add(parent["pid"])
        return samples

    def op_reset_hwm(self, pid):
        try:
            with open("/proc/%d/clear_refs" % pid, "w") as stream:
                stream.write("5")
            return {"reset": True}
        except OSError as error:
            return {"reset": False, "error": str(error)}

    def op_echo_start(self, ip):
        """TCP calibration peer: b'E' then echo; b'D'+u64 then send that many bytes."""
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((ip, 0))
        listener.listen(64)
        self.echo_socket = listener

        def serve_one(conn):
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                mode = conn.recv(1)
                if mode == b"E":
                    while True:
                        data = conn.recv(65536)
                        if not data:
                            break
                        conn.sendall(data)
                elif mode == b"D":
                    header = b""
                    while len(header) < 8:
                        more = conn.recv(8 - len(header))
                        if not more:
                            return
                        header += more
                    left = struct.unpack("<Q", header)[0]
                    view = memoryview(pattern_block())
                    while left:
                        piece = min(left, len(view))
                        conn.sendall(view[:piece])
                        left -= piece
            except OSError:
                pass
            finally:
                conn.close()

        def accept_loop():
            while True:
                try:
                    conn, unused = listener.accept()
                except OSError:
                    return
                threading.Thread(target=serve_one, args=(conn,), daemon=True).start()

        threading.Thread(target=accept_loop, daemon=True).start()
        return {"port": listener.getsockname()[1]}

    def stop_server(self):
        report = {}
        process = self.server
        self.server = None
        if process is None:
            return report
        if process.poll() is None:
            exe = exe_of(process.pid)
            if exe == os.path.realpath(self.server_bin):
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)
                    report["killed"] = True
            else:
                report["exe_mismatch"] = exe
        report["returncode"] = process.returncode
        report["pid_alive_after"] = proc_sample(process.pid) is not None
        return report

    def op_shutdown(self):
        if self.closed:
            return {"already_closed": True}
        self.closed = True
        report = {"server": self.stop_server()}
        if self.echo_socket is not None:
            self.echo_socket.close()
        if self.server_log:
            report["server_log_tail"] = tail_text(self.server_log, 3000)
        if self.root:
            leftover = mounts_under(self.root)
            report["mounts_under_root"] = leftover
            if not leftover:
                shutil.rmtree(self.root, ignore_errors=True)
            report["root"] = self.root
            report["root_removed"] = not os.path.exists(self.root)
        return report


def agent_main():
    """JSON-lines command loop on stdin/stdout. Tears everything down on stdin
    EOF, on SIGTERM/SIGHUP/SIGINT, or when the agent is reparented (its sshd
    session or local driver died) - the contract of the earlier bench/ssh-bound
    helper. The vbaurfs server also gets PR_SET_PDEATHSIG=SIGTERM."""
    backend = Backend()
    out = sys.stdout.buffer
    sys.stdout = sys.stderr

    def stop(signum, unused):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, stop)
    original_parent = os.getppid()

    def watch():
        while os.getppid() == original_parent:
            time.sleep(1)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, daemon=True).start()
    try:
        for line in sys.stdin.buffer:
            request = json.loads(line)
            try:
                response = {"ok": True, "result": backend.dispatch(request["op"], request.get("args", {}))}
            except Exception as error:  # reported to the driver verbatim
                response = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
            out.write((json.dumps(response, ensure_ascii=True) + "\n").encode("ascii"))
            out.flush()
            if request["op"] == "shutdown":
                return
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        backend.op_shutdown()


# --------------------------------------------------------------------------
# Python workloads (run in a subprocess so a hung mount can be killed)
# --------------------------------------------------------------------------


def workload_append(spec):
    path = os.path.join(spec["dir"], "append.bin")
    count = spec["bytes"] // APPEND_RECORD
    records = [append_record(index) for index in range(count)]
    latencies = []
    start = ns()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o644)
    opened = ns()
    for record in records:
        before = ns()
        wrote = os.write(fd, record)
        latencies.append(ns() - before)
        if wrote != APPEND_RECORD:
            raise RuntimeError("short append %d" % wrote)
    written = ns()
    os.fsync(fd)
    synced = ns()
    os.close(fd)
    closed = ns()
    return {"start_ns": start, "end_ns": closed, "ops": count, "units": count * APPEND_RECORD,
            "latencies_ns": latencies, "latency_scope": "os.write of one 16 KiB O_APPEND record",
            "phases": [{"name": "open", "start_ns": start, "end_ns": opened, "latencies_ns": [opened - start]},
                       {"name": "write", "start_ns": opened, "end_ns": written, "latencies_ns": latencies},
                       {"name": "fsync", "start_ns": written, "end_ns": synced, "latencies_ns": [synced - written]},
                       {"name": "close", "start_ns": synced, "end_ns": closed, "latencies_ns": [closed - synced]}]}


def workload_meta(spec):
    directory = spec["dir"]
    count = spec["files"]
    names = [os.path.join(directory, "f%06d" % index) for index in range(count)]
    moved = [os.path.join(directory, "g%06d" % index) for index in range(count)]
    phases = []

    def phase(name, action, paths):
        latencies = []
        begin = ns()
        for path in paths:
            before = ns()
            action(path)
            latencies.append(ns() - before)
        phases.append({"name": name, "start_ns": begin, "end_ns": ns(), "latencies_ns": latencies})

    def create(path):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))

    start = ns()
    phase("create", create, names)
    phase("stat", os.stat, names)
    phase("rename", lambda path: os.rename(path, os.path.join(directory, "g" + os.path.basename(path)[1:])),
          names)
    phase("unlink", os.unlink, moved)
    end = ns()
    return {"start_ns": start, "end_ns": end, "ops": 4 * count, "units": 4 * count,
            "latency_scope": "one create(open O_CREAT|O_EXCL+close)/stat/rename/unlink",
            "phases": phases}


def workload_ls(spec):
    directory = spec["dir"]
    latencies = []
    start = ns()
    with os.scandir(directory) as entries:
        for entry in entries:
            before = ns()
            os.lstat(entry.path)
            latencies.append(ns() - before)
    end = ns()
    if len(latencies) != spec["files"]:
        raise RuntimeError("listed %d entries, expected %d" % (len(latencies), spec["files"]))
    return {"start_ns": start, "end_ns": end, "ops": len(latencies), "units": len(latencies),
            "latencies_ns": latencies, "latency_scope": "lstat per entry (readdir time is in the wall only)"}


def workload_untar(spec):
    directory = spec["dir"]
    start = ns()
    result = subprocess.run(["tar", "-x", "-f", spec["tarball"], "-C", directory],
                            capture_output=True, timeout=spec["timeout"])
    extracted = ns()
    if result.returncode != 0:
        raise RuntimeError("tar failed: %s" % result.stderr.decode("ascii", "replace")[-1000:])
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if libc().syncfs(fd) != 0:
            raise OSError(ctypes.get_errno(), "syncfs failed")
    finally:
        os.close(fd)
    end = ns()
    return {"start_ns": start, "end_ns": end, "ops": spec["files"], "units": spec["files"],
            "latencies_ns": [], "latency_scope": "none (whole extraction timed)",
            "phases": [{"name": "extract", "start_ns": start, "end_ns": extracted,
                        "latencies_ns": [extracted - start]},
                       {"name": "syncfs", "start_ns": extracted, "end_ns": end,
                        "latencies_ns": [end - extracted]}]}


WORKLOADS = {"append-16k": workload_append, "meta": workload_meta, "ls-l": workload_ls,
             "untar": workload_untar}


def run_workload(spec_path):
    with open(spec_path, "r", encoding="ascii") as stream:
        spec = json.load(stream)
    result = WORKLOADS[spec["cell"]](spec)
    temporary = spec["out"] + ".tmp"
    with open(temporary, "w", encoding="ascii") as stream:
        json.dump(result, stream, ensure_ascii=True)
    os.replace(temporary, spec["out"])


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

PROFILES = {
    "quick": {"seq_bytes": 512 * MIB, "seq4_bytes": 128 * MIB, "rand_file": 64 * MIB,
              "rand_qd1_ios": 4000, "rand_qd32_ios": 16000, "append_bytes": 64 * MIB,
              "meta_files": 1000, "ls_files": 2000, "untar_files": 2000, "untar_max_bytes": 16384},
    "full": {"seq_bytes": 4 * GIB, "seq4_bytes": 1 * GIB, "rand_file": 1 * GIB,
             "rand_qd1_ios": 20000, "rand_qd32_ios": 200000, "append_bytes": 256 * MIB,
             "meta_files": 5000, "ls_files": 10000, "untar_files": 10000, "untar_max_bytes": 16384},
}
CELL_ORDER = ["seq-write-1", "seq-write-4", "seq-read-1", "seq-read-4", "rand-read-4k-qd1",
              "rand-read-4k-qd32", "rand-write-4k-qd1", "rand-write-4k-qd32", "append-16k", "meta",
              "ls-l", "untar"]
READ_CELLS = {"seq-read-1", "seq-read-4", "rand-read-4k-qd1", "rand-read-4k-qd32"}
RAND_SEED = 4242


def cell_plan(name, profile, libaio):
    """Static description of one cell: how to prepare, run and verify it."""
    if name.startswith("seq-write") or name.startswith("seq-read"):
        jobs = 1 if name.endswith("-1") else 4
        size = profile["seq_bytes"] if jobs == 1 else profile["seq4_bytes"]
        write = name.startswith("seq-write")
        prefix = "sw" if write else "sr"
        args = ["--rw=" + ("write" if write else "read"), "--bs=1M", "--size=%d" % size,
                "--ioengine=psync", "--direct=0"]
        args += ["--end_fsync=1"] if write else ["--allow_file_create=0"]
        return {"kind": "fio", "measure": "bytes", "rate_unit": "MiB/s",
                "direction": "write" if write else "read", "jobs": jobs, "prefix": prefix, "args": args,
                "prep_files": [] if write else [["%s.%d" % (prefix, j), size] for j in range(jobs)],
                "expect_bytes": size * jobs, "expect_ios": size * jobs // MIB,
                "check_sizes": {("%s.%d" % (prefix, j)): size for j in range(jobs)} if write else None}
    if name.startswith("rand-"):
        write = name.startswith("rand-write")
        depth = 1 if name.endswith("qd1") else 32
        count = profile["rand_qd1_ios"] if depth == 1 else profile["rand_qd32_ios"]
        size = profile["rand_file"]
        prefix = "rw" if write else "rr"
        common = ["--bs=4k", "--size=%d" % size, "--number_ios=%d" % count,
                  "--randseed=%d" % RAND_SEED, "--allow_file_create=0"]
        args = ["--rw=" + ("randwrite" if write else "randread"), "--ioengine=external:" + libaio,
                "--iodepth=%d" % depth, "--direct=1"] + common
        plan = {"kind": "fio", "measure": "ops", "rate_unit": "IOPS",
                "direction": "write" if write else "read", "jobs": 1, "prefix": prefix,
                "args": args, "prep_files": [["%s.0" % prefix, size]], "expect_ios": count,
                "expect_bytes": count * 4096, "depth": depth,
                "check_sizes": {"%s.0" % prefix: size}}
        if write:
            plan["args"] = args + ["--verify=crc32c", "--do_verify=0"]
            plan["verify_args"] = ["--name=" + name, "--filename_format=rw.$jobnum", "--rw=randwrite",
                                   "--ioengine=psync", "--verify=crc32c", "--verify_only=1"] + common
        return plan
    if name == "append-16k":
        return {"kind": "python", "measure": "bytes", "rate_unit": "MiB/s",
                "params": {"bytes": profile["append_bytes"]}}
    if name == "meta":
        return {"kind": "python", "measure": "ops", "rate_unit": "ops/s",
                "params": {"files": profile["meta_files"]}}
    if name == "ls-l":
        return {"kind": "python", "measure": "ops", "rate_unit": "entries/s",
                "params": {"files": profile["ls_files"]}, "prep_empty": profile["ls_files"]}
    if name == "untar":
        return {"kind": "python", "measure": "ops", "rate_unit": "files/s",
                "params": {"files": profile["untar_files"]}}
    raise ValueError(name)


def build_tarball(path, count, max_bytes):
    """Deterministic tarball of `count` small files in 32 directories; returns expected tree digest."""
    rng = random.Random(PATTERN_SEED ^ count)
    block = pattern_block()
    entries = {}
    with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as archive:
        for directory in range(32):
            info = tarfile.TarInfo("d%02d" % directory)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 1700000000
            archive.addfile(info)
        for index in range(count):
            size = rng.randrange(0, max_bytes + 1)
            offset = rng.randrange(0, MIB - max_bytes)
            content = block[offset:offset + size]
            rel = "d%02d/f%06d.dat" % (index % 32, index)
            info = tarfile.TarInfo(rel)
            info.size = size
            info.mode = 0o644
            info.mtime = 1700000000
            archive.addfile(info, _BytesReader(content))
            entries[rel] = content
    return digest_entries(entries), sum(len(value) for value in entries.values())


class _BytesReader:
    def __init__(self, data):
        self.data = data
        self.offset = 0

    def read(self, size=-1):
        if size < 0:
            size = len(self.data) - self.offset
        piece = self.data[self.offset:self.offset + size]
        self.offset += len(piece)
        return piece


class Interrupted(BaseException):
    pass


class AgentProxy:
    """JSON-lines client for an agent subprocess (local pipe or ssh)."""

    def __init__(self, argv, log_path, label):
        self.label = label
        self.log = open(log_path, "ab")
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.log, env=scrubbed_env(), start_new_session=True)
        with open(SELF, "rb") as stream:
            source = stream.read()
        self.process.stdin.write(b"%d\n" % len(source) + source)
        self.process.stdin.flush()
        self.lines = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()
        self.argv = argv

    def _reader(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def call(self, op, timeout=600, **args):
        self.process.stdin.write((json.dumps({"op": op, "args": args}, ensure_ascii=True) + "\n").encode())
        self.process.stdin.flush()
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError("%s agent timed out on %s" % (self.label, op))
        if line is None:
            raise RuntimeError("%s agent exited (rc=%r) during %s" % (self.label, self.process.poll(), op))
        response = json.loads(line)
        if not response["ok"]:
            raise RuntimeError("%s agent %s failed: %s" % (self.label, op, response["error"]))
        return response["result"]

    def close(self):
        report = None
        if self.process.poll() is None:
            try:
                report = self.call("shutdown", timeout=90)
            except Exception as error:  # agent is gone or wedged: closing stdin triggers its own teardown
                report = {"shutdown_error": str(error)}
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=10)
        self.log.close()
        return report


class InProcessBackend:
    """Same interface as AgentProxy for the client-local arm."""

    def __init__(self):
        self.backend = Backend()

    def call(self, op, timeout=None, **args):
        return json.loads(json.dumps(self.backend.dispatch(op, args), ensure_ascii=True))

    def close(self):
        return self.backend.op_shutdown()


class Relay:
    def __init__(self, binary, target, delay_us, log_path):
        self.target = target
        self.delay_us = delay_us
        self.log = open(log_path, "ab")
        self.process = subprocess.Popen([binary, "--listen", "127.0.0.1:0", "--target", target,
                                         "--delay-us", str(delay_us)], stdout=subprocess.PIPE,
                                        stderr=self.log, stdin=subprocess.DEVNULL)
        line = self.process.stdout.readline().decode("ascii", "replace").split()
        if len(line) != 2 or line[0] != "RELAY_LISTENING":
            raise RuntimeError("relay failed to start for %s" % target)
        self.port = int(line[1])
        self.binary = os.path.realpath(binary)

    def stop(self):
        if self.process.poll() is None and exe_of(self.process.pid) == self.binary:
            self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.log.close()
        return self.process.returncode


class Arm:
    def __init__(self, name, family, extra=None, rtt_ms=None, sshfs=None, ssh_options=None):
        self.name = name
        self.family = family
        self.extra = list(extra or [])
        self.rtt_ms = rtt_ms
        self.sshfs = sshfs
        self.ssh_options = list(ssh_options or [])
        self.relay = None
        self.endpoint = None
        self.slug = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)

    def describe(self):
        return {"name": self.name, "family": self.family, "extra": self.extra, "rtt_ms": self.rtt_ms,
                "sshfs": self.sshfs, "ssh_options": self.ssh_options,
                "relay_port": self.relay.port if self.relay else None}


class Mount:
    def __init__(self, arm, path, process, exe, marker, log):
        self.arm = arm
        self.path = path
        self.process = process
        self.exe = exe
        self.marker = marker
        self.log = log


class Scorecard:
    def __init__(self, args):
        self.args = args
        sys.path.insert(0, TOOLS)
        import scorecard_analyze
        self.sa = scorecard_analyze
        self.profile = dict(PROFILES[args.profile])
        for item in args.set:
            key, value = item.split("=", 1)
            if key not in self.profile:
                raise SystemExit("unknown profile key %s" % key)
            self.profile[key] = int(value)
        blocks = self.profile["rand_file"] // 4096
        for key in ("rand_qd1_ios", "rand_qd32_ios"):
            # fio's random map visits each 4 KiB block at most once per pass.
            if self.profile[key] > blocks:
                raise SystemExit("%s=%d exceeds the %d blocks of rand_file" % (key, self.profile[key], blocks))
        self.cells = [cell for cell in (args.cells.split(",") if args.cells else CELL_ORDER)]
        for cell in self.cells:
            if cell not in CELL_ORDER:
                raise SystemExit("unknown cell %s" % cell)
        self.toolroot = os.path.abspath(os.path.expanduser(args.toolroot))
        self.fio = os.path.join(self.toolroot, "usr/bin/fio")
        self.libaio = os.path.join(self.toolroot, "usr/lib64/fio/fio-libaio.so")
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = args.out or os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(), "vbaurfs-scorecard",
                                        "%s-%s-%s" % (stamp, "loopback" if args.loopback else "remote",
                                                      args.profile))
        self.run_dir = os.path.abspath(base)
        os.makedirs(os.path.join(self.run_dir, "raw"), exist_ok=False)
        os.makedirs(os.path.join(self.run_dir, "logs"))
        os.makedirs(os.path.join(self.run_dir, "metrics"))
        self.scratch = None
        self.agent = None
        self.local = None
        self.relays = []
        self.mounts = []
        self.arms = []
        self.server = None
        self.trial_counter = 0
        self.results = {"schema": self.sa.SCHEMA, "started_utc": utc(), "finished_utc": None,
                        "status": "running", "argv": sys.argv, "config": {}, "environment": {},
                        "binaries": {}, "arms": [], "skipped_arms": [], "cells": [], "cell_order": [],
                        "trials": [], "relay_calibration": [], "teardown": {}, "events": []}

    # -- bookkeeping ------------------------------------------------------

    def save(self):
        path = os.path.join(self.run_dir, "results.json")
        with open(path + ".tmp", "w", encoding="ascii") as stream:
            json.dump(self.results, stream, indent=1, sort_keys=True, ensure_ascii=True)
            stream.write("\n")
        os.replace(path + ".tmp", path)

    def event(self, text, **values):
        row = {"utc": utc(), "event": text}
        row.update(values)
        self.results["events"].append(row)
        print("[scorecard] %s %s" % (text, " ".join("%s=%s" % item for item in sorted(values.items()))),
              flush=True)

    # -- setup -------------------------------------------------------------

    def parse_arms(self):
        args = self.args
        vb_extra = shlex.split(args.vb_extra) if args.vb_extra else []
        base = []
        names = set()
        for token in [item for item in args.arms.split(",") if item]:
            parts = token.split(":")
            kind = parts[0]
            if kind == "vb":
                name = "vb"
                flags = []
                for part in parts[1:]:
                    if part.startswith("name="):
                        name = "vb-" + part[5:]
                    else:
                        flags.append(part)
                arm = Arm(name, "vb", extra=vb_extra + flags)
            elif kind == "ssh373":
                arm = Arm("ssh373", "ssh", sshfs=os.path.join(self.toolroot, "usr/bin/sshfs"))
            elif kind == "ssh377x4":
                arm = Arm("ssh377x4", "ssh", sshfs=os.path.join(self.toolroot, "ssh377/usr/bin/sshfs"),
                          ssh_options=["max_conns=4"])
            elif kind == "local":
                arm = Arm("local", "local")
            else:
                raise SystemExit("unknown arm %r" % token)
            if arm.name in names:
                raise SystemExit("duplicate arm name %s" % arm.name)
            names.add(arm.name)
            base.append(arm)
        arms = list(base)
        for rtt in self.rtts:
            for arm in base:
                if arm.family == "local":
                    continue
                arms.append(Arm("%s@rtt%gms" % (arm.name, rtt), arm.family, extra=arm.extra, rtt_ms=rtt,
                                sshfs=arm.sshfs, ssh_options=arm.ssh_options))
        return arms

    def setup(self):
        args = self.args
        self.rtts = [float(value) for value in args.added_rtt_ms.split(",")] if args.added_rtt_ms else []
        self.arms = self.parse_arms()
        families = {arm.family for arm in self.arms}
        self.scratch = tempfile.mkdtemp(prefix="vbaurfs-scorecard-client.", dir=args.local_root)
        os.chmod(self.scratch, 0o711)
        os.mkdir(os.path.join(self.scratch, "mnt"))
        self.event("scratch", path=self.scratch, run_dir=self.run_dir)
        token = secrets.token_hex(32) + "\n"
        self.token_path = os.path.join(self.scratch, "auth.token")
        descriptor = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(token)
        self.token = token.strip()
        binaries = self.results["binaries"]
        for label, path in (("fio", self.fio), ("fio_libaio", self.libaio),
                            ("sshfs373", os.path.join(self.toolroot, "usr/bin/sshfs")),
                            ("sshfs377", os.path.join(self.toolroot, "ssh377/usr/bin/sshfs")),
                            ("scorecard_py", SELF),
                            ("scorecard_analyze_py", os.path.join(TOOLS, "scorecard_analyze.py")),
                            ("scorecard_relay_cpp", os.path.join(TOOLS, "scorecard-relay.cpp"))):
            binaries[label] = sha256_file(path) if os.path.exists(path) else None
        if "vb" in families:
            self.client_bin = os.path.join(self.scratch, "vbaurfs-client")
            shutil.copyfile(args.client_bin, self.client_bin)
            os.chmod(self.client_bin, 0o755)
            binaries["client"] = sha256_file(self.client_bin)
            binaries["client_src"] = os.path.abspath(args.client_bin)
            binaries["client_version"] = subprocess.run(
                [self.client_bin, "--version"], capture_output=True, env=scrubbed_env(),
                timeout=30).stdout.decode("ascii", "replace").strip()
            binaries["server_local_sha256"] = sha256_file(args.server_bin)
        binaries["git_head"] = self.git_head()
        # Server-host agent: owns the export, the vbaurfs server and sftp markers.
        if args.loopback:
            argv = [sys.executable, "-B", "-c", AGENT_BOOTSTRAP]
            self.server_ip = "127.0.0.1"
        else:
            argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
                    "-o", "ServerAliveCountMax=4", args.server_host,
                    "python3 -B -c " + shlex.quote(AGENT_BOOTSTRAP)]
            self.server_ip = args.server_ip
        self.agent = AgentProxy(argv, os.path.join(self.run_dir, "logs", "agent.stderr"), "server")
        self.agent_argv = argv
        server_facts = self.agent.call("hello")
        setup = self.agent.call("setup", parent=args.export_root, prefix="vbaurfs-scorecard.",
                                token=token if "vb" in families else None,
                                server_src=os.path.abspath(args.server_bin) if "vb" in families else None,
                                toolroot=self.toolroot, timeout=300)
        self.export = setup["export"]
        server_facts.update({"root": setup["root"], "export": setup["export"], "export_fs": setup["export_fs"]})
        if "vb" in families:
            binaries["server"] = setup["server_sha256"]
            binaries["server_version"] = setup["server_version"]
            if setup["server_src_sha256"] != binaries["server_local_sha256"]:
                raise RuntimeError("server binary differs between client and server host views")
            self.server = self.agent.call("start_server", listen_ip=self.server_ip,
                                          workers=args.server_workers, extra=shlex.split(args.server_extra))
            server_facts["server"] = self.server
            self.event("server_ready", endpoint=self.server["endpoint"], pid=self.server["pid"])
        if setup.get("fio_sha256") and setup["fio_sha256"] != binaries["fio"]:
            raise RuntimeError("server-host fio hash differs from client-host fio")
        self.local = InProcessBackend()
        local_setup = self.local.call("setup", parent=args.local_root, prefix="vbaurfs-scorecard-local.",
                                      toolroot=self.toolroot)
        self.local_export = local_setup["export"]
        client_facts = host_facts()
        client_facts.update({"local_fs": local_setup["export_fs"], "scratch": self.scratch,
                             "fusermount": fusermount(),
                             "tar": subprocess.run(["tar", "--version"], capture_output=True)
                             .stdout.decode("ascii", "replace").splitlines()[0],
                             "ssh": subprocess.run(["ssh", "-V"], capture_output=True)
                             .stderr.decode("ascii", "replace").strip()})
        self.results["environment"] = {"client": client_facts, "server": server_facts}
        if client_facts["inherited_vbaurfs_env"] or server_facts["inherited_vbaurfs_env"]:
            self.event("scrubbed_inherited_vbaurfs_env", client=client_facts["inherited_vbaurfs_env"],
                       server=server_facts["inherited_vbaurfs_env"])
        self.setpriv = shutil.which("setpriv")
        self.prepare_ssh_arms()
        self.prepare_relays()
        for arm in self.arms:
            if arm.family == "vb":
                arm.endpoint = ("127.0.0.1:%d" % arm.relay.port) if arm.relay else self.server["endpoint"]
        self.tarball = None
        if "untar" in self.cells:
            self.tarball = os.path.join(self.scratch, "untar.tar")
            digest, size = build_tarball(self.tarball, self.profile["untar_files"],
                                         self.profile["untar_max_bytes"])
            self.tar_expect = {"digest": digest, "files": self.profile["untar_files"], "bytes": size}
            binaries["untar_tarball"] = sha256_file(self.tarball)
        for arm in self.arms:
            row = arm.describe()
            if arm.family == "vb":
                row["endpoint"] = arm.endpoint
                mount = os.path.join(self.scratch, "mnt", arm.slug)
                os.makedirs(mount, exist_ok=True)
                argv = [self.client_bin, "--server", arm.endpoint, "--mount", mount,
                        "--auth-token-file", self.token_path, "--foreground"] + arm.extra
                dump = subprocess.run(argv + ["--dump-config"], capture_output=True, env=scrubbed_env(),
                                      timeout=30)
                if dump.returncode != 0:
                    raise RuntimeError("client --dump-config failed for %s: %s" %
                                       (arm.name, dump.stderr.decode("ascii", "replace")))
                text = dump.stdout.decode("ascii", "replace")
                if self.token in text:
                    raise RuntimeError("client --dump-config exposed the token")
                row["dump_config"] = text
            self.results["arms"].append(row)
        cell_rows = []
        for cell in self.cells:
            plan = cell_plan(cell, self.profile, self.libaio)
            cell_rows.append({"name": cell, "measure": plan["measure"], "rate_unit": plan["rate_unit"],
                              "kind": plan["kind"], "plan": {key: value for key, value in plan.items()
                                                             if key not in ("check_sizes",)}})
        self.results["cells"] = cell_rows
        self.results["cell_order"] = list(self.cells)
        self.results["config"] = {
            "mode": "loopback" if args.loopback else "remote", "profile": args.profile,
            "profile_sizes": self.profile, "rounds": args.rounds, "warmup": args.warmup,
            "diagnostic": args.diagnostic, "export_root": args.export_root, "local_root": args.local_root,
            "server_host": args.server_host if not args.loopback else None, "server_ip": self.server_ip,
            "cold_server_cache": args.cold_server_cache, "added_rtt_ms": self.rtts,
            "server_workers": args.server_workers, "server_extra": args.server_extra,
            "vb_extra": args.vb_extra, "toolroot": self.toolroot, "ssh_target": self.ssh_target,
            "agent_argv": self.agent_argv, "pdeathsig": bool(self.setpriv),
            "rate_definition": "fio: io_bytes or total_ios / fio group runtime; python: units / open-to-close",
        }
        self.save()

    def git_head(self):
        try:
            with open(os.path.join(REPO, ".git", "HEAD"), "r", encoding="ascii") as stream:
                head = stream.read().strip()
            if head.startswith("ref: "):
                ref = head[5:]
                path = os.path.join(REPO, ".git", ref)
                if os.path.exists(path):
                    with open(path, "r", encoding="ascii") as stream:
                        return {"ref": ref, "commit": stream.read().strip(),
                                "note": "working tree may differ; binary sha256 is authoritative"}
                return {"ref": ref}
            return {"commit": head}
        except OSError:
            return None

    def prepare_ssh_arms(self):
        self.ssh_target = None
        ssh_arms = [arm for arm in self.arms if arm.family == "ssh"]
        if not ssh_arms:
            return
        if self.args.loopback:
            candidates = ["localhost", socket.getfqdn()]
        else:
            candidates = [self.args.ssh_target or self.args.server_host]
        probes = []
        for candidate in candidates:
            result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                     candidate, "true"], capture_output=True, timeout=60)
            probes.append({"target": candidate, "returncode": result.returncode,
                           "stderr": result.stderr.decode("ascii", "replace")[-300:]})
            if result.returncode == 0:
                self.ssh_target = candidate
                break
        self.results["ssh_probe"] = probes
        if self.ssh_target is None:
            reason = "ssh -o BatchMode=yes %s true failed: %s" % (
                "/".join(candidates), "; ".join(probe["stderr"].strip().splitlines()[-1] if probe["stderr"].strip()
                                                else "rc=%d" % probe["returncode"] for probe in probes))
            for arm in ssh_arms:
                self.results["skipped_arms"].append({"arm": arm.name, "reason": reason})
                self.arms.remove(arm)
            self.event("ssh_arms_skipped", reason=reason)

    def compile_relay(self):
        binary = os.path.join(self.scratch, "scorecard-relay")
        result = subprocess.run(["g++", "-O2", "-pthread", "-o", binary,
                                 os.path.join(TOOLS, "scorecard-relay.cpp")], capture_output=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError("relay compile failed: %s" % result.stderr.decode("ascii", "replace")[-2000:])
        self.results["binaries"]["relay"] = sha256_file(binary)
        self.results["binaries"]["relay_compiler"] = subprocess.run(
            ["g++", "--version"], capture_output=True).stdout.decode("ascii", "replace").splitlines()[0]
        return binary

    def start_relay(self, target, rtt_ms, label):
        relay = Relay(self.relay_bin, target, int(round(rtt_ms * 1000 / 2)),
                      os.path.join(self.run_dir, "logs", "relay-%s.log" % label))
        self.relays.append(relay)
        return relay

    def prepare_relays(self):
        if not self.rtts:
            return
        self.relay_bin = self.compile_relay()
        if self.args.loopback:
            ssh_host = "127.0.0.1"
        else:
            ssh_host = socket.gethostbyname(self.args.server_host)
        for arm in self.arms:
            if arm.rtt_ms is None:
                continue
            if arm.family == "vb":
                target = self.server["endpoint"]
            else:
                target = "%s:22" % ssh_host
            arm.relay = self.start_relay(target, arm.rtt_ms, arm.slug)
        self.calibrate_relays()

    def calibrate_relays(self):
        port = self.agent.call("echo_start", ip=self.server_ip)["port"]
        direct = (self.server_ip, port)
        size = self.args.calibration_mib * MIB
        for rtt in sorted(set([0.0] + self.rtts)):
            relay = self.start_relay("%s:%d" % direct, rtt, "calib-%g" % rtt)
            via = ("127.0.0.1", relay.port)
            row = {"configured_rtt_ms": rtt, "delay_us_each_way": relay.delay_us,
                   "pings": self.args.calibration_pings}
            direct_rtts = ping_series(direct, self.args.calibration_pings)
            relay_rtts = ping_series(via, self.args.calibration_pings)
            row["direct_rtt_us_median"] = median(direct_rtts) / 1000.0
            row["relay_rtt_us_median"] = median(relay_rtts) / 1000.0
            row["relay_rtt_us_p05_p95"] = [pct(relay_rtts, 0.05) / 1000.0, pct(relay_rtts, 0.95) / 1000.0]
            row["added_rtt_us_median"] = row["relay_rtt_us_median"] - row["direct_rtt_us_median"]
            row["direct_mib_per_s"] = download(direct, size)
            row["relay_mib_per_s"] = download(via, size)
            row["download_bytes"] = size
            row["method"] = ("python TCP_NODELAY 8-byte ping-pong medians (first 10 discarded); "
                             "download = single-stream python recv of a server-sent stream")
            relay.stop()
            self.relays.remove(relay)
            self.results["relay_calibration"].append(row)
            self.event("relay_calibration", rtt_ms=rtt, added_us=round(row["added_rtt_us_median"], 1),
                       relay_mib_s=round(row["relay_mib_per_s"]), direct_mib_s=round(row["direct_mib_per_s"]))
        self.save()

    # -- mounts ------------------------------------------------------------

    def mount(self, arm, label, metrics_file=None):
        path = os.path.join(self.scratch, "mnt", arm.slug)
        os.makedirs(path, exist_ok=True)
        env = scrubbed_env()
        marker = None
        if arm.family == "vb":
            argv = [self.client_bin, "--server", arm.endpoint, "--mount", path,
                    "--auth-token-file", self.token_path, "--foreground"] + arm.extra
            exe = os.path.realpath(self.client_bin)
            if metrics_file:
                env["VBAURFS_METRICS"] = "1"
                env["VBAURFS_METRICS_FILE"] = metrics_file
        else:
            marker = self.agent.call("sftp_marker", name="sftp-%s" % label)["marker"]
            options = ["BatchMode=yes", "default_permissions", "idmap=user", "sftp_server=" + marker]
            options += arm.ssh_options
            argv = [arm.sshfs, "%s:%s" % (self.ssh_target, self.export), path, "-f", "-o", ",".join(options)]
            if arm.relay:
                argv += ["-p", str(arm.relay.port), "-o", "HostName=127.0.0.1",
                         "-o", "HostKeyAlias=" + self.ssh_target,
                         "-o", "ssh_command=ssh -oGSSAPIServerIdentity=" + self.ssh_target]
            exe = os.path.realpath(arm.sshfs)
        if self.setpriv:
            argv = [self.setpriv, "--pdeathsig", "TERM", "--"] + argv
        log = open(os.path.join(self.run_dir, "logs", "client-%s.log" % arm.slug), "ab")
        log.write(("\n# %s %s\n" % (utc(), label)).encode())
        log.flush()
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=True)
        mount = Mount(arm, path, process, exe, marker, log)
        self.mounts.append(mount)
        deadline = time.monotonic() + 30
        while not os.path.ismount(path):
            if process.poll() is not None:
                raise RuntimeError("%s mount exited rc=%r" % (arm.name, process.returncode))
            if time.monotonic() > deadline:
                raise RuntimeError("%s mount timeout" % arm.name)
            time.sleep(0.02)
        actual = exe_of(process.pid)
        if actual != exe:
            raise RuntimeError("%s mount exe mismatch: %r" % (arm.name, actual))
        with open("/proc/self/mounts", "r", encoding="ascii", errors="replace") as stream:
            mount.table = [line.strip() for line in stream if line.split()[1] == path]
        return mount

    def unmount(self, mount):
        """fusermount -u with EBUSY retries (the kernel can hold the mount for a
        moment after the workload exits), lazy -uz only after 15 s."""
        errors = []
        busy_retries = 0
        tool = fusermount()
        deadline = time.monotonic() + 15
        lazy = False
        while os.path.ismount(mount.path):
            result = subprocess.run([tool, "-uz" if lazy else "-u", mount.path], capture_output=True, timeout=30)
            if result.returncode == 0:
                break
            text = result.stderr.decode("ascii", "replace").strip()
            if "busy" in text and not lazy:
                busy_retries += 1
            else:
                errors.append(text)
            if time.monotonic() > deadline:
                if lazy:
                    break
                lazy = True
                errors.append("lazy unmount after %d busy retries" % busy_retries)
            time.sleep(0.1)
        try:
            mount.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            if exe_of(mount.process.pid) == mount.exe:
                mount.process.terminate()
            try:
                mount.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                if exe_of(mount.process.pid) == mount.exe:
                    mount.process.kill()
                mount.process.wait(timeout=10)
            errors.append("daemon needed a signal after unmount")
        mount.log.close()
        if mount in self.mounts:
            self.mounts.remove(mount)
        if os.path.ismount(mount.path):
            errors.append("still mounted")
        return {"returncode": mount.process.returncode, "errors": errors, "lazy": lazy,
                "busy_retries": busy_retries}

    # -- sampling ----------------------------------------------------------

    def client_pids(self, mount):
        if mount is None:
            return None
        pids = [mount.process.pid]
        if mount.marker:
            for pid, argv in own_processes():
                if argv and os.path.basename(argv[0]) == "ssh" and mount.marker in argv:
                    pids.append(pid)
        return [sample for sample in (proc_sample(pid) for pid in pids) if sample]

    def sample(self, arm, mount):
        row = {"client": None, "server": None, "relay": None}
        if arm.family == "local":
            return row
        row["client"] = self.client_pids(mount)
        if arm.family == "vb":
            row["server"] = self.agent.call("proc", pids=[self.server["pid"]])
        else:
            row["server"] = self.agent.call("proc", marker=mount.marker)
        if arm.relay:
            row["relay"] = [sample for sample in [proc_sample(arm.relay.process.pid)] if sample]
        return row

    # -- trials ------------------------------------------------------------

    def run_fio(self, plan, cell, work, raw_path):
        env = scrubbed_env()
        env["LD_LIBRARY_PATH"] = os.path.join(self.toolroot, "usr/lib64")
        argv = [self.fio, "--output-format=json", "--output=" + raw_path, "--eta=never",
                "--name=" + cell, "--directory=" + work, "--filename_format=%s.$jobnum" % plan["prefix"],
                "--numjobs=%d" % plan["jobs"], "--group_reporting", "--percentile_list=50:95:99"] + plan["args"]
        start = ns()
        # cwd: fio's --verify writes <name>-<job>-verify.state into its
        # working directory; keep it in the private scratch dir, not the
        # caller's (often the repository).
        result = subprocess.run(argv, capture_output=True, env=env, timeout=self.args.trial_timeout,
                                cwd=self.scratch)
        wall = ns() - start
        if result.returncode != 0 or not os.path.exists(raw_path):
            raise RuntimeError("fio rc=%d: %s" % (result.returncode,
                                                  result.stderr.decode("ascii", "replace")[-1500:]))
        with open(raw_path, "r", encoding="ascii") as stream:
            text = stream.read()
        data = json.loads(text[text.index("{"):])
        job = data["jobs"][0]
        if job["error"]:
            raise RuntimeError("fio job error %r" % job["error"])
        operation = job[plan["direction"]]
        if operation["io_bytes"] != plan["expect_bytes"] or operation["total_ios"] != plan["expect_ios"]:
            raise RuntimeError("fio did %d bytes/%d ios, expected %d/%d" % (
                operation["io_bytes"], operation["total_ios"], plan["expect_bytes"], plan["expect_ios"]))
        if operation.get("short_ios") or operation.get("drop_ios"):
            raise RuntimeError("fio short or dropped I/O")
        checks = {"fio_ios": operation["total_ios"], "fio_bytes": operation["io_bytes"]}
        if plan.get("depth"):
            levels = job.get("iodepth_level", {})
            checks["iodepth_level"] = levels
            checks["requested_depth_reached"] = float(levels.get(str(plan["depth"]), 0.0)) > 0.0
        return {"kind": "fio", "file": os.path.relpath(raw_path, self.run_dir), "direction": plan["direction"],
                "process_wall_ns": wall, "argv": argv}, checks

    def run_python(self, plan, cell, work, raw_path):
        spec = dict(plan["params"])
        spec.update({"cell": cell, "dir": work, "out": raw_path, "timeout": self.args.trial_timeout})
        if cell == "untar":
            spec["tarball"] = self.tarball
        spec_path = raw_path[:-5] + ".spec.json"
        with open(spec_path, "w", encoding="ascii") as stream:
            json.dump(spec, stream, ensure_ascii=True)
        result = subprocess.run([sys.executable, "-B", SELF, "--run-workload", spec_path],
                                capture_output=True, env=scrubbed_env(), timeout=self.args.trial_timeout)
        if result.returncode != 0:
            raise RuntimeError("workload failed: %s" % result.stderr.decode("ascii", "replace")[-1500:])
        return {"kind": "python", "file": os.path.relpath(raw_path, self.run_dir)}, {}

    def verify_trial(self, backend, plan, cell, tdir):
        """Integrity checks against the backend after unmount; raises on failure."""
        checks = {}
        if plan.get("check_sizes"):
            got = backend.call("files", dir=tdir, names=sorted(plan["check_sizes"]))
            for name, size in plan["check_sizes"].items():
                if got[name]["size"] != size:
                    raise RuntimeError("backend %s size %d != %d" % (name, got[name]["size"], size))
            checks["sizes_ok"] = True
        if plan.get("verify_args"):
            row = backend.call("fio", dir=tdir, args=plan["verify_args"], limit_s=self.args.trial_timeout,
                               timeout=self.args.trial_timeout + 60)
            if row["returncode"] != 0 or row.get("error") or row.get("read_ios") != plan["expect_ios"]:
                raise RuntimeError("fio verify_only replay failed: %r" % row)
            checks["crc32c_verify_only_ios"] = row["read_ios"]
        if cell == "append-16k":
            size = plan["params"]["bytes"]
            got = backend.call("files", dir=tdir, names=["append.bin"], sha=True)["append.bin"]
            expected = self.append_sha.setdefault(size, append_digest(size))
            if got["size"] != size or got["sha256"] != expected:
                raise RuntimeError("append backend bytes wrong: %r" % got)
            checks["append_sha256_ok"] = True
        if cell == "meta":
            left = backend.call("listdir", dir=tdir)
            if left:
                raise RuntimeError("meta left %d entries" % len(left))
            checks["meta_dir_empty"] = True
        if cell == "untar":
            got = backend.call("tree", dir=tdir)
            if got != self.tar_expect:
                raise RuntimeError("untar tree mismatch: %r != %r" % (got, self.tar_expect))
            checks["untar_tree_ok"] = True
        return checks

    def run_trial(self, arm, cell, round_index, measured, instrumented, baseline=None):
        self.trial_counter += 1
        tid = "%04d-r%s-%s-%s%s" % (self.trial_counter, round_index, arm.slug, cell,
                                    "-diag" if instrumented else "")
        plan = cell_plan(cell, self.profile, self.libaio)
        backend = self.local if arm.family == "local" else self.agent
        tdir = "t%05d" % self.trial_counter
        raw_path = os.path.join(self.run_dir, "raw", tid + ".json")
        trial = {"id": tid, "round": round_index, "measured": measured, "instrumented": instrumented,
                 "arm": arm.name, "cell": cell, "measure": plan["measure"], "status": "error",
                 "clk_tck": os.sysconf("SC_CLK_TCK"),
                 "server_clk_tck": self.results["environment"]["server"]["clk_tck"],
                 "started_utc": utc(), "loadavg_client": open("/proc/loadavg").read().strip()}
        mount = None
        prepared = False
        try:
            backend.call("prep", dir=tdir, files=plan.get("prep_files", []), empty=plan.get("prep_empty", 0),
                         timeout=self.args.trial_timeout)
            prepared = True
            if self.args.cold_server_cache and cell in READ_CELLS:
                trial["eviction"] = backend.call("evict", dir=tdir, timeout=self.args.trial_timeout)
            if arm.family == "local":
                work = os.path.join(self.local_export, tdir)
            else:
                metrics = None
                if instrumented:
                    metrics = os.path.join(self.run_dir, "metrics", tid + ".csv")
                    trial["metrics_file"] = os.path.relpath(metrics, self.run_dir)
                    trial["metrics_baseline_file"] = baseline
                mount = self.mount(arm, tid, metrics)
                trial["mount"] = {"pid": mount.process.pid, "table": mount.table, "marker": mount.marker}
                work = os.path.join(mount.path, tdir)
            if arm.family == "vb":
                trial["server_hwm_reset"] = self.agent.call("reset_hwm", pid=self.server["pid"])
            before = self.sample(arm, mount)
            if plan["kind"] == "fio":
                trial["raw"], checks = self.run_fio(plan, cell, work, raw_path)
            else:
                trial["raw"], checks = self.run_python(plan, cell, work, raw_path)
            after = self.sample(arm, mount)
            trial["cpu_samples"] = {"before": before, "after": after}
            if mount is not None:
                trial["unmount"] = self.unmount(mount)
                mount = None
            checks.update(self.verify_trial(backend, plan, cell, tdir))
            trial["checks"] = checks
            trial["derived"] = self.sa.derive_trial(trial, self.run_dir)
            trial["status"] = "ok"
        except Interrupted:
            trial["error"] = "interrupted"
            raise
        except Exception as error:
            trial["error"] = "%s: %s" % (type(error).__name__, error)
        finally:
            if mount is not None:
                trial["unmount"] = self.unmount(mount)
            if prepared:
                try:
                    backend.call("rmtree", dir=tdir, timeout=self.args.trial_timeout)
                except Exception as error:
                    trial.setdefault("cleanup_error", str(error))
            trial["finished_utc"] = utc()
            self.results["trials"].append(trial)
            self.save()
        derived = trial.get("derived") or {}
        print("[trial] %-44s %-10s %s %s" % (
            tid, trial["status"], "%.6g %s" % (derived["rate"], plan["rate_unit"]) if derived else "",
            trial.get("error", "")[:300]), flush=True)
        return trial

    def diagnostic_baseline(self, arm):
        """Mount and unmount with metrics on: the mount-lifecycle RPCs subtracted from each cell."""
        name = "baseline-%s" % arm.slug
        path = os.path.join(self.run_dir, "metrics", name + ".csv")
        mount = self.mount(arm, name, path)
        self.unmount(mount)
        return os.path.relpath(path, self.run_dir)

    def run(self):
        self.append_sha = {}
        self.setup()
        if not self.arms:
            raise RuntimeError("no runnable arms")
        arms = list(self.arms)
        for round_index in range(-self.args.warmup, self.args.rounds):
            measured = round_index >= 0
            shift = (round_index // 2) % len(arms)
            order = arms[shift:] + arms[:shift]
            if round_index % 2:
                order.reverse()
            self.event("round", index=round_index, measured=measured, order=",".join(arm.name for arm in order))
            self.results.setdefault("round_orders", []).append(
                {"round": round_index, "order": [arm.name for arm in order],
                 "loadavg_client": open("/proc/loadavg").read().strip()})
            for cell in self.cells:
                for arm in order:
                    self.run_trial(arm, cell, round_index, measured, False)
        if self.args.diagnostic:
            for arm in arms:
                if arm.family != "vb":
                    continue
                baseline = self.diagnostic_baseline(arm)
                for cell in self.cells:
                    self.run_trial(arm, cell, "diag", False, True, baseline)

    # -- teardown ----------------------------------------------------------

    def teardown(self):
        report = {}
        errors = []
        for mount in list(self.mounts):
            try:
                report.setdefault("unmounts", []).append(self.unmount(mount))
            except Exception as error:
                errors.append("unmount %s: %s" % (mount.path, error))
        for relay in list(self.relays):
            try:
                relay.stop()
            except Exception as error:
                errors.append("relay: %s" % error)
        self.relays = []
        if self.agent is not None:
            report["server_agent"] = self.agent.close()
            report["server_agent_returncode"] = self.agent.process.returncode
        if self.local is not None:
            report["local_backend"] = self.local.close()
        if self.scratch:
            leftover = mounts_under(self.scratch)
            report["client_mounts_under_scratch"] = leftover
            if not leftover:
                shutil.rmtree(self.scratch, ignore_errors=True)
            report["scratch_removed"] = not os.path.exists(self.scratch)
        report["errors"] = errors
        self.results["teardown"] = report
        self.results["finished_utc"] = utc()
        self.results.setdefault("environment", {}).setdefault("client", {})["loadavg_end"] = \
            open("/proc/loadavg").read().strip()

    def finish(self):
        csv_text, md_text = self.sa.render(self.results)
        with open(os.path.join(self.run_dir, "cells.csv"), "w", encoding="ascii") as stream:
            stream.write(csv_text)
        with open(os.path.join(self.run_dir, "scorecard.md"), "w", encoding="ascii") as stream:
            stream.write(md_text)


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def pct(values, probability):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(probability * len(ordered)))]


def ping_series(address, count):
    conn = socket.create_connection(address, timeout=30)
    try:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.sendall(b"E")
        out = []
        for index in range(count + 10):
            start = ns()
            conn.sendall(b"pingpong")
            got = b""
            while len(got) < 8:
                piece = conn.recv(8 - len(got))
                if not piece:
                    raise RuntimeError("echo peer closed")
                got += piece
            if index >= 10:
                out.append(ns() - start)
        return out
    finally:
        conn.close()


def download(address, size):
    conn = socket.create_connection(address, timeout=60)
    try:
        conn.sendall(b"D" + struct.pack("<Q", size))
        buffer = bytearray(MIB)
        view = memoryview(buffer)
        left = size
        start = ns()
        while left:
            got = conn.recv_into(view, min(left, MIB))
            if not got:
                raise RuntimeError("download peer closed early")
            left -= got
        return size / MIB / ((ns() - start) / 1e9)
    finally:
        conn.close()


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--loopback", action="store_true", help="server and client on this host over 127.0.0.1")
    mode.add_argument("--server-host", help="remote mode: host that runs vbaurfs-server (via ssh)")
    parser.add_argument("--server-ip", help="remote mode: IP the server listens on and clients use")
    parser.add_argument("--ssh-target", help="remote mode: SSHFS host name (default --server-host)")
    parser.add_argument("--export-root", default="/dev/shm",
                        help="server-host parent for the private export root (e.g. /var/tmp for disk)")
    parser.add_argument("--local-root", default="/dev/shm",
                        help="client-host parent for mountpoints, token and the local arm")
    parser.add_argument("--arms", default="vb,ssh373,ssh377x4,local",
                        help="comma list: vb[:name=X][:--flag[=v]...], ssh373, ssh377x4, local")
    parser.add_argument("--vb-extra", default="", help="flags added to every vb arm (shell-quoted string)")
    parser.add_argument("--cells", default="", help="comma list of cells (default all)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="full")
    parser.add_argument("--quick", dest="profile", action="store_const", const="quick")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=INT",
                        help="override a profile size, e.g. --set ls_files=20000")
    parser.add_argument("--rounds", type=int, default=3, help="measured rounds")
    parser.add_argument("--warmup", type=int, default=1, help="unmeasured warmup rounds")
    parser.add_argument("--diagnostic", action="store_true",
                        help="add one instrumented (VBAURFS_METRICS=1) round for RPCs per op")
    parser.add_argument("--cold-server-cache", action="store_true",
                        help="POSIX_FADV_DONTNEED the read cells' backend files before mounting")
    parser.add_argument("--added-rtt-ms", default="",
                        help="comma list of RTTs; adds <arm>@rttNms arms through the delay relay")
    parser.add_argument("--calibration-pings", type=int, default=200)
    parser.add_argument("--calibration-mib", type=int, default=1024)
    parser.add_argument("--client-bin", default=os.path.join(REPO, "build", "vbaurfs-client"))
    parser.add_argument("--server-bin", default=os.path.join(REPO, "build", "vbaurfs-server"))
    parser.add_argument("--server-workers", type=int, default=16)
    parser.add_argument("--server-extra", default="")
    parser.add_argument("--toolroot", default="~/.cache/vbaurfs-toolroot/root")
    parser.add_argument("--trial-timeout", type=int, default=900)
    parser.add_argument("--out", help="run directory (default $TMPDIR/vbaurfs-scorecard/<utc>-<mode>-<profile>)")
    args = parser.parse_args(argv)
    if not args.loopback and not args.server_host:
        parser.error("choose --loopback or --server-host")
    if args.server_host and not args.server_ip:
        parser.error("--server-host needs --server-ip")
    if args.rounds < 0 or args.warmup < 0:
        parser.error("--rounds and --warmup must be >= 0")
    return args


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--run-workload"]:
        run_workload(argv[1])
        return 0
    args = parse_args(argv)
    card = Scorecard(args)
    interrupted = []

    def on_signal(signum, unused):
        if not interrupted:
            interrupted.append(signum)
            raise Interrupted("signal %d" % signum)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, on_signal)
    status = "complete"
    try:
        card.run()
    except Interrupted as error:
        status = "interrupted (%s)" % error
    except Exception as error:
        status = "failed: %s: %s" % (type(error).__name__, error)
        card.event("failure", error=status)
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)
        try:
            card.teardown()
        finally:
            failed = [t["id"] for t in card.results["trials"] if t["status"] != "ok"]
            card.results["failed_trials"] = failed
            card.results["status"] = status
            card.save()
            if card.results["cells"]:
                card.finish()
    teardown = card.results["teardown"]
    print("[scorecard] status=%s run_dir=%s failed_trials=%d scratch_removed=%s server_root_removed=%s" % (
        status, card.run_dir, len(card.results["failed_trials"]), teardown.get("scratch_removed"),
        (teardown.get("server_agent") or {}).get("root_removed")), flush=True)
    if card.results["cells"]:
        print(open(os.path.join(card.run_dir, "scorecard.md"), encoding="ascii").read())
    return 0 if status == "complete" and not card.results["failed_trials"] else 1


if __name__ == "__main__":
    sys.exit(main())
