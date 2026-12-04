#!/usr/bin/env python3
"""Plan item 2.3 step 1: does a streaming writer slow unrelated readers/stats?

Run on the client host. One vbaurfs-server on SERVER_HOST (/dev/shm export)
holding a pre-created 1 GiB read file and a small stat target. Per round,
three scenarios each on a fresh mount (default client flags, metrics on):
  reader   sequential 1 MiB reads of the 1 GiB file, timed per read, while a
           stat loop on an unrelated file runs; no writer
  writer   one 1 MiB writer to a separate new file, WRITER_MIB long, fsync+close
  mixed    both at once
Records per-read and per-stat latency percentiles, writer rate and the
client's deferred-settle / window-wait counters.

usage: mixed.py WORKDIR SERVER_HOST SERVER_IP ROUNDS WRITER_MIB
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time

work, server_host, server_ip, rounds, writer_mib = sys.argv[1:6]
rounds, writer_mib = int(rounds), int(writer_mib)
LOAD_GATE = 40.0
READ_MIB = 1024
MIB = 1 << 20
binr = os.path.join(work, "bin")
client_bin = os.path.join(binr, "vbaurfs-client")
server_bin = os.path.join(binr, "vbaurfs-server")
token = os.path.join(work, "token")
BLOCK = bytes(((i * 7) % 253) + 1 for i in range(MIB))
PREFIXES = ("client.write.deferred_settles", "client.write.window_wait.",
            "client.read.fh.latency_ns", "client.fuse.getattr.latency_ns",
            "client.fuse.read.latency_ns", "client.fuse.write.latency_ns",
            "client.write.sync_flushes", "client.write.async_flushes")


def ssh(argv, **kw):
    return subprocess.run(["ssh", "-n", "-T", "-o", "BatchMode=yes", server_host]
                          + argv, **kw)


def load():
    return float(ssh(["cat", "/proc/loadavg"], capture_output=True,
                     timeout=30).stdout.decode().split()[0])


def pct(values, q):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))]


def metrics_rows(path):
    out = {}
    if not os.path.exists(path):
        return out
    for line in open(path):
        parts = line.strip().split(",")
        if len(parts) == 6 and parts[1].startswith(PREFIXES):
            if parts[0] == "summary":
                out[parts[1]] = {"count": int(parts[2]), "total": int(parts[3]),
                                 "max": int(parts[5])}
            else:
                out[parts[1]] = int(parts[3])
    return out


def reader(mnt, stop, read_lat, stat_lat, errors):
    try:
        path = os.path.join(mnt, "read.dat")
        target = os.path.join(mnt, "stat-target")
        fd = os.open(path, os.O_RDONLY)
        try:
            offset = 0
            while not stop.is_set():
                start = time.monotonic_ns()
                data = os.pread(fd, MIB, offset)
                read_lat.append(time.monotonic_ns() - start)
                if len(data) != MIB or data[:64] != BLOCK[:64]:
                    errors.append("read content at %d" % offset)
                    return
                offset = (offset + MIB) % (READ_MIB * MIB)
                start = time.monotonic_ns()
                os.stat(target)
                stat_lat.append(time.monotonic_ns() - start)
        finally:
            os.close(fd)
    except BaseException as error:
        errors.append(repr(error))


def writer(mnt, name, done, errors, result):
    try:
        fd = os.open(os.path.join(mnt, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        start = time.monotonic()
        try:
            for _ in range(writer_mib):
                view = memoryview(BLOCK)
                while view:
                    view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        result["elapsed_s"] = time.monotonic() - start
    except BaseException as error:
        errors.append(repr(error))
    finally:
        done.set()


root = ssh(["mktemp", "-d", "/dev/shm/vbaurfs-mixed.XXXXXX"],
           capture_output=True, timeout=60).stdout.decode().strip()
assert root.startswith("/dev/shm/vbaurfs-mixed."), root
export = root + "/export"
ssh(["mkdir", export], check=True, timeout=60)
make = ("import os\nMIB=1<<20\nb=bytes(((i*7)%%253)+1 for i in range(MIB))\n"
        "with open('%s/read.dat','wb') as s:\n  [s.write(b) for _ in range(%d)]\n"
        "open('%s/stat-target','w').write('x')\n") % (export, READ_MIB, export)
ssh(["python3", "-c", "'%s'" % make.replace("'", "'\\''")], check=True, timeout=300)
mnt_root = tempfile.mkdtemp(prefix="vbaurfs-mixed-mnt.", dir="/dev/shm")
os.chmod(mnt_root, 0o711)
port = random.randint(30000, 39999)
endpoint = "%s:%d" % (server_ip, port)
server_log = open(os.path.join(work, "mixed-server.log"), "wb")
server = subprocess.Popen(
    ["ssh", "-T", "-o", "BatchMode=yes", server_host, "env", "-u", "VBAURFS_METRICS",
     "bash", os.path.join(binr, "ssh-bound"), server_bin, "--export", export,
     "--listen", endpoint, "--workers", "16", "--auth-token-file", token],
    stdout=server_log, stderr=subprocess.STDOUT)
mounts = []
SCENARIOS = ["reader", "writer", "mixed"]
try:
    for _ in range(200):
        if "LISTEN" in ssh(["ss", "-ltn", "sport = :%d" % port], capture_output=True,
                           timeout=30).stdout.decode():
            break
        if server.poll() is not None:
            raise SystemExit("server exited before listening")
        time.sleep(0.1)
    else:
        raise SystemExit("server did not listen")
    print(json.dumps({"info": {"client_host": os.uname().nodename,
                               "client_kernel": os.uname().release,
                               "server_host": server_host, "endpoint": endpoint,
                               "rounds": rounds, "writer_mib": writer_mib}}), flush=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
    for rnd in range(rounds):
        order = SCENARIOS[rnd % 3:] + SCENARIOS[:rnd % 3]
        for scenario in order:
            while load() > LOAD_GATE:
                time.sleep(15)
            load_start = load()
            tag = "r%d-%s" % (rnd, scenario)
            mnt = os.path.join(mnt_root, "mnt-" + tag)
            os.mkdir(mnt)
            metrics = os.path.join(work, "mixed-metrics-%s.csv" % tag)
            argv = [client_bin, "--server", endpoint, "--mount", mnt,
                    "--auth-token-file", token, "--foreground"]
            log = open(os.path.join(work, "mixed-client-%s.log" % tag), "w")
            proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                    env=dict(env, VBAURFS_METRICS="1",
                                             VBAURFS_METRICS_FILE=metrics),
                                    start_new_session=True)
            mounts.append((mnt, proc))
            read_lat, stat_lat, errors, wres = [], [], [], {}
            try:
                deadline = time.monotonic() + 30
                while not os.path.ismount(mnt):
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise SystemExit("mount failed for %s" % tag)
                    time.sleep(0.05)
                stop, done = threading.Event(), threading.Event()
                threads = []
                if scenario in ("reader", "mixed"):
                    threads.append(threading.Thread(target=reader, args=(
                        mnt, stop, read_lat, stat_lat, errors)))
                if scenario in ("writer", "mixed"):
                    threads.append(threading.Thread(target=writer, args=(
                        mnt, "w-%s.dat" % tag, done, errors, wres)))
                for t in threads:
                    t.start()
                if scenario == "reader":
                    time.sleep(6.0)
                else:
                    done.wait(timeout=600)
                stop.set()
                for t in threads:
                    t.join(timeout=120)
                if errors:
                    raise SystemExit("errors in %s: %r" % (tag, errors))
                if scenario != "reader":
                    size = os.stat(os.path.join(mnt, "w-%s.dat" % tag)).st_size
                    if size != writer_mib * MIB:
                        raise SystemExit("short write %s: %d" % (tag, size))
                    os.unlink(os.path.join(mnt, "w-%s.dat" % tag))
            finally:
                subprocess.run(["fusermount3", "-u", mnt], check=False)
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                log.close()
                os.rmdir(mnt)
                mounts.remove((mnt, proc))
            row = {"round": rnd, "scenario": scenario, "server_load_start": load_start,
                   "reads": len(read_lat), "stats": len(stat_lat),
                   "read_p50_ms": pct(read_lat, 0.50) / 1e6,
                   "read_p99_ms": pct(read_lat, 0.99) / 1e6,
                   "read_max_ms": (max(read_lat) / 1e6) if read_lat else 0.0,
                   "stat_p50_ms": pct(stat_lat, 0.50) / 1e6,
                   "stat_p99_ms": pct(stat_lat, 0.99) / 1e6,
                   "stat_max_ms": (max(stat_lat) / 1e6) if stat_lat else 0.0,
                   "writer_mib_s": (writer_mib / wres["elapsed_s"]) if "elapsed_s" in wres else 0.0,
                   "metrics": metrics_rows(metrics)}
            print(json.dumps(row), flush=True)
finally:
    for mnt, proc in mounts:
        subprocess.run(["fusermount3", "-uz", mnt], check=False)
        proc.kill()
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()
    server_log.close()
    ssh(["rm", "-rf", root], timeout=60)
    for leftover in os.listdir(mnt_root):
        os.rmdir(os.path.join(mnt_root, leftover))
    os.rmdir(mnt_root)
