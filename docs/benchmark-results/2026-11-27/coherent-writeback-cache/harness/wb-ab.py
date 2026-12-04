#!/usr/bin/env python3
"""Plan item 2.2 step 0: kernel writeback cache in coherent mode, cross-host.

Run on the client host (iml310). Starts one vbaurfs-server on SERVER_HOST
under ssh-bound with a private /dev/shm export, then for each round mounts
each arm fresh (same client binary) and times write workloads from first open
to last close, including fsync. Arm order rotates every round.

Arms:
  coherent     default flags (pre-6.6: write-only handles via page cache,
               write-through, no kernel writeback cache)
  coherent-wb  default + --kernel-writeback-cache (explicit, so the P-13
               auto-disable does not apply)
  direct       --fast-write-only (direct write-only handles; ceiling)

usage: wb-ab.py WORKDIR SERVER_HOST SERVER_IP ROUNDS
"""
import json
import os
import random
import shlex
import subprocess
import sys
import threading
import time

work, server_host, server_ip, rounds = sys.argv[1:5]
rounds = int(rounds)
binr = os.path.join(work, "bin")
client_bin = os.path.join(binr, "vbaurfs-client")
server_bin = os.path.join(binr, "vbaurfs-server")
token = os.path.join(work, "token")
MIB = 1 << 20
BLOCK = bytes(((i * 7) % 253) + 1 for i in range(MIB))
ARMS = [("coherent", []),
        ("coherent-wb", ["--kernel-writeback-cache"]),
        ("direct", ["--fast-write-only"])]
# name, threads, file MiB, write size
WORKLOADS = [("seq1x4g", 1, 4096, MIB),
             ("par8x256m", 8, 256, MIB),
             ("small4k-64m", 1, 64, 4096)]
COUNTERS = ("client.fuse.direct_write_handles",
            "client.fuse.direct_write_disabled_for_coherence",
            "client.fuse.direct_write_mixed_by_request",
            "client.fuse.writeback_cache_requested",
            "client.fuse.writeback_cache_disabled_by_direct_write",
            "client.fuse.direct_append_writeback_handles",
            "client.rpc.WriteFH.requests",
            "client.rpc.FSync.requests",
            "process.cpu.user_us", "process.cpu.system_us")


def ssh(argv, **kw):
    return subprocess.run(["ssh", "-n", "-T", "-o", "BatchMode=yes", server_host]
                          + argv, **kw)


def write_file(path, mib, wsize, errors):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            block = memoryview(BLOCK)
            for _ in range(mib):
                for start in range(0, MIB, wsize):
                    view = block[start:start + wsize]
                    while view:
                        view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException as error:
        errors.append(repr(error))


def run(mnt, name, threads, mib, wsize):
    paths = [os.path.join(mnt, "%s-%d" % (name, i)) for i in range(threads)]
    errors = []
    workers = [threading.Thread(target=write_file, args=(p, mib, wsize, errors))
               for p in paths]
    start = time.monotonic()
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    elapsed = time.monotonic() - start
    if errors:
        raise SystemExit("write errors: %r" % errors)
    for p in paths:
        size = os.stat(p).st_size
        if size != mib * MIB:
            raise SystemExit("short file %s: %d" % (p, size))
    return elapsed, paths


def backend_check(rel_paths, mib):
    """Server-side size + sampled content check of the written files."""
    script = ("import os,sys\n"
              "MIB=1<<20\n"
              "blk=bytes(((i*7)%253)+1 for i in range(MIB))\n"
              "want=int(sys.argv[2])*MIB\n"
              "for p in sys.argv[3:]:\n"
              "  f=os.path.join(sys.argv[1],p); st=os.stat(f)\n"
              "  assert st.st_size==want,(p,st.st_size)\n"
              "  with open(f,'rb') as s:\n"
              "    for off in (0,(st.st_size//2)//MIB*MIB,st.st_size-MIB):\n"
              "      s.seek(off); assert s.read(MIB)==blk,(p,off)\n"
              "  os.unlink(f)\n"
              "print('ok')\n")
    r = ssh(["python3", "-c", shlex.quote(script), shlex.quote(export), str(mib)]
            + [shlex.quote(p) for p in rel_paths],
            capture_output=True, timeout=300)
    if r.returncode != 0 or r.stdout.strip() != b"ok":
        raise SystemExit("backend check failed: %r %r" % (r.stdout, r.stderr))


def counters(path):
    out = {}
    if not os.path.exists(path):
        return out
    for line in open(path):
        parts = line.strip().split(",")
        if len(parts) > 3 and parts[1] in COUNTERS:
            out[parts[1]] = int(parts[3])
    return out


root = ssh(["mktemp", "-d", "/dev/shm/vbaurfs-wbab.XXXXXX"],
           capture_output=True, timeout=60).stdout.decode().strip()
assert root.startswith("/dev/shm/vbaurfs-wbab."), root
# FUSE mountpoints live on client-local tmpfs: fusermount3 cannot unmount
# under a 0700 NFS home directory.
import tempfile
mnt_root = tempfile.mkdtemp(prefix="vbaurfs-wbab-mnt.", dir="/dev/shm")
os.chmod(mnt_root, 0o711)
export = root + "/export"
ssh(["mkdir", export], check=True, timeout=60)
port = random.randint(30000, 39999)
endpoint = "%s:%d" % (server_ip, port)
server_log = open(os.path.join(work, "server.log"), "wb")
server = subprocess.Popen(
    ["ssh", "-T", "-o", "BatchMode=yes", server_host, "env", "-u", "VBAURFS_METRICS",
     "bash", os.path.join(binr, "ssh-bound"), server_bin, "--export", export,
     "--listen", endpoint, "--workers", "16", "--auth-token-file", token],
    stdout=server_log, stderr=subprocess.STDOUT)
results = []
mounts = []
try:
    for _ in range(200):
        out = ssh(["ss", "-ltn", "sport = :%d" % port], capture_output=True,
                  timeout=30).stdout.decode()
        if "LISTEN" in out:
            break
        if server.poll() is not None:
            raise SystemExit("server exited before listening")
        time.sleep(0.1)
    else:
        raise SystemExit("server did not listen")
    info = {"client_host": os.uname().nodename, "client_kernel": os.uname().release,
            "server_host": server_host,
            "server_kernel": ssh(["uname", "-r"], capture_output=True,
                                 timeout=30).stdout.decode().strip(),
            "client_loadavg_start": open("/proc/loadavg").read().strip(),
            "server_loadavg_start": ssh(["cat", "/proc/loadavg"], capture_output=True,
                                        timeout=30).stdout.decode().strip(),
            "endpoint": endpoint, "rounds": rounds}
    print(json.dumps({"info": info}), flush=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
    for rnd in range(rounds):
        order = ARMS[rnd % len(ARMS):] + ARMS[:rnd % len(ARMS)]
        if rnd % 2:
            order = list(reversed(order))
        for arm, extra in order:
            for name, threads, mib, wsize in WORKLOADS:
                tag = "r%d-%s-%s" % (rnd, arm, name)
                mnt = os.path.join(mnt_root, "mnt-" + tag)
                metrics = os.path.join(work, "metrics-%s.csv" % tag)
                os.mkdir(mnt)
                e = dict(env, VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=metrics)
                argv = [client_bin, "--server", endpoint, "--mount", mnt,
                        "--auth-token-file", token, "--foreground"] + extra
                if rnd == 0 and name == WORKLOADS[0][0]:
                    dump = subprocess.run(argv + ["--dump-config"], env=env,
                                          capture_output=True).stdout.decode()
                    with open(os.path.join(work, "config-%s.ini" % arm), "w") as s:
                        s.write(dump)
                log = open(os.path.join(work, "client-%s.log" % tag), "w")
                proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                        env=e, start_new_session=True)
                mounts.append((mnt, proc))
                try:
                    deadline = time.monotonic() + 20
                    while not os.path.ismount(mnt):
                        if proc.poll() is not None or time.monotonic() > deadline:
                            raise SystemExit("mount failed for %s" % tag)
                        time.sleep(0.05)
                    elapsed, paths = run(mnt, name, threads, mib, wsize)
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
                backend_check([os.path.basename(p) for p in paths], mib)
                row = {"round": rnd, "arm": arm, "workload": name,
                       "threads": threads, "mib_per_file": mib, "write_size": wsize,
                       "elapsed_s": elapsed,
                       "mib_per_s": threads * mib / elapsed,
                       "counters": counters(metrics)}
                results.append(row)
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
    with open(os.path.join(work, "results.json"), "w") as s:
        json.dump(results, s, indent=1)
