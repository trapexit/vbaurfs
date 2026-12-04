#!/usr/bin/env python3
"""Plan item 2.1 adoption gate: write-window settings across three workloads.

Run on the client host. One vbaurfs-server (no metrics) on SERVER_HOST with a
/dev/shm export. For each round, each arm runs three workloads, each on its
own fresh mount:
  qd32  fio libaio randwrite 4 KiB, iodepth 32, 10000 unique I/Os in 64 MiB,
        fallocate=none, crc32c verify (write phase timed by fio)
  mw4   fio 4 jobs x 512 MiB, 1 MiB sync writes, default allocation, no fsync
        (pinned multi-write-1m-x4 shape); complete wall rate + per-job clat
  seq1  one 4 GiB writer, 1 MiB writes, timed open..fsync+close
Every byte is checked on the server (sizes; mw4/seq1 full or sampled pattern).
Timing runs are uninstrumented. Arm order rotates every round and reverses on
odd rounds; round 0 is warmup.

usage: gate21.py WORKDIR SERVER_HOST SERVER_IP ROUNDS
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import time

work, server_host, server_ip, rounds = sys.argv[1:5]
rounds = int(rounds)
LOAD_GATE = 40.0
MIB = 1 << 20
binr = os.path.join(work, "bin")
client_bin = os.path.join(binr, "vbaurfs-client")
server_bin = os.path.join(binr, "vbaurfs-server")
token = os.path.join(work, "token")
TR = os.path.expanduser("~/.cache/vbaurfs-toolroot/root")
FIO = os.path.join(TR, "usr/bin/fio")
PLUGIN = os.path.join(TR, "usr/lib64/fio/fio-libaio.so")
ARMS = [("w16", []),
        ("w32", ["--write-max-in-flight", "32"]),
        ("w64-b4m", ["--write-max-in-flight", "64", "--write-max-in-flight-bytes", "4194304"]),
        ("w64-b8m", ["--write-max-in-flight", "64", "--write-max-in-flight-bytes", "8388608"])]
WORKLOADS = ["qd32", "mw4", "seq1"]
BLOCK = bytes(((i * 7) % 253) + 1 for i in range(MIB))


def ssh(argv, **kw):
    return subprocess.run(["ssh", "-n", "-T", "-o", "BatchMode=yes", server_host]
                          + argv, **kw)


def rssh(script, *args, timeout=600):
    r = ssh(["python3", "-c", "'%s'" % script.replace("'", "'\\''")] + list(args),
            capture_output=True, timeout=timeout)
    if r.stdout.strip() != b"ok":
        raise SystemExit("remote check failed: %r %r" % (r.stdout[-300:], r.stderr[-800:]))


def load():
    return float(ssh(["cat", "/proc/loadavg"], capture_output=True,
                     timeout=30).stdout.decode().split()[0])


def fio_json(argv):
    env = dict(ENV, LD_LIBRARY_PATH=os.path.join(TR, "usr/lib64"))
    start = time.monotonic()
    r = subprocess.run(argv, capture_output=True, env=env, timeout=900)
    wall = time.monotonic() - start
    if r.returncode != 0:
        raise SystemExit("fio failed: %s" % r.stderr.decode()[-2000:])
    text = r.stdout.decode()
    return json.loads(text[text.index("{"):]), wall


def pctl(job, q):
    return job["write"]["clat_ns"].get("percentile", {}).get(q, 0) / 1000.0


def run_qd32(mnt, tag, rnd):
    name = "qd32-%s.dat" % tag
    ssh(["truncate", "-s", "64M", os.path.join(export, name)], check=True, timeout=60)
    out, wall = fio_json([FIO, "--name=qd32", "--filename=" + os.path.join(mnt, name),
                          "--rw=randwrite", "--bs=4k", "--size=64M", "--number_ios=10000",
                          "--iodepth=32", "--ioengine=external:" + PLUGIN, "--direct=1",
                          "--fallocate=none", "--randrepeat=1", "--randseed=%d" % (731 + rnd),
                          "--verify=crc32c", "--do_verify=1", "--verify_fatal=1",
                          "--end_fsync=0", "--fsync_on_close=0", "--output-format=json"])
    job = out["jobs"][0]
    if job["error"] or job["write"]["total_ios"] != 10000 or job["read"]["total_ios"] != 10000:
        raise SystemExit("qd32 integrity: %r" % job["error"])
    return {"iops": job["write"]["iops"], "p50_us": pctl(job, "50.000000"),
            "p95_us": pctl(job, "95.000000"), "p99_us": pctl(job, "99.000000"),
            "wall_s": wall}, ([name], None)


def run_mw4(mnt, tag, rnd):
    argv = [FIO, "--output-format=json", "--rw=write", "--bs=1m", "--size=512m",
            "--ioengine=sync", "--direct=0", "--end_fsync=0", "--fsync_on_close=0",
            "--buffer_pattern=0xac"]
    names = ["mw-%s.%d" % (tag, i) for i in range(4)]
    for i, name in enumerate(names):
        argv += ["--name=mw%d" % i, "--filename=" + os.path.join(mnt, name)]
    out, wall = fio_json(argv)
    jobs = out["jobs"]
    if any(j["error"] for j in jobs):
        raise SystemExit("mw4 job error")
    med = lambda xs: sorted(xs)[len(xs) // 2]
    return {"complete_mib_s": 2048.0 / wall, "wall_s": wall,
            "p50_us": med([pctl(j, "50.000000") for j in jobs]),
            "p95_us": med([pctl(j, "95.000000") for j in jobs]),
            "p99_us": med([pctl(j, "99.000000") for j in jobs])}, (names, "mw")


def run_seq1(mnt, tag, rnd):
    name = "seq-%s.dat" % tag
    path = os.path.join(mnt, name)
    start = time.monotonic()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view_all = memoryview(BLOCK)
        for _ in range(4096):
            view = view_all
            while view:
                view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    wall = time.monotonic() - start
    return {"mib_s": 4096.0 / wall, "wall_s": wall}, ([name], "seq")


CHECK_MW = ("import os,sys\nwant=bytes([0xac])*(1<<20)\n"
            "for p in sys.argv[2:]:\n"
            "  f=os.path.join(sys.argv[1],p)\n"
            "  assert os.stat(f).st_size==512<<20,(f,os.stat(f).st_size)\n"
            "  with open(f,'rb') as s:\n"
            "    for k in range(512):\n"
            "      assert s.read(1<<20)==want,(f,k)\n"
            "  os.unlink(f)\nprint('ok')\n")
CHECK_SEQ = ("import os,sys\nMIB=1<<20\nb=bytes(((i*7)%253)+1 for i in range(MIB))\n"
             "f=os.path.join(sys.argv[1],sys.argv[2])\n"
             "assert os.stat(f).st_size==4096*MIB,os.stat(f).st_size\n"
             "with open(f,'rb') as s:\n"
             "  for k in range(4096):\n"
             "    assert s.read(MIB)==b,k\n"
             "os.unlink(f)\nprint('ok')\n")
CHECK_QD = ("import os,sys\nf=os.path.join(sys.argv[1],sys.argv[2])\n"
            "assert os.stat(f).st_size==64<<20,os.stat(f).st_size\n"
            "os.unlink(f)\nprint('ok')\n")
RUN = {"qd32": run_qd32, "mw4": run_mw4, "seq1": run_seq1}

root = ssh(["mktemp", "-d", "/dev/shm/vbaurfs-gate21.XXXXXX"],
           capture_output=True, timeout=60).stdout.decode().strip()
assert root.startswith("/dev/shm/vbaurfs-gate21."), root
export = root + "/export"
ssh(["mkdir", export], check=True, timeout=60)
mnt_root = tempfile.mkdtemp(prefix="vbaurfs-gate21-mnt.", dir="/dev/shm")
os.chmod(mnt_root, 0o711)
port = random.randint(30000, 39999)
endpoint = "%s:%d" % (server_ip, port)
server_log = open(os.path.join(work, "gate21-server.log"), "wb")
server = subprocess.Popen(
    ["ssh", "-T", "-o", "BatchMode=yes", server_host, "env", "-u", "VBAURFS_METRICS",
     "bash", os.path.join(binr, "ssh-bound"), server_bin, "--export", export,
     "--listen", endpoint, "--workers", "16", "--auth-token-file", token],
    stdout=server_log, stderr=subprocess.STDOUT)
ENV = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
mounts = []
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
                               "rounds": rounds,
                               "arms": {a: e for a, e in ARMS}}}), flush=True)
    for arm, extra in ARMS:
        dump = subprocess.run([client_bin, "--server", endpoint, "--mount", "/nonexistent",
                               "--auth-token-file", token] + extra + ["--dump-config"],
                              env=ENV, capture_output=True).stdout.decode()
        with open(os.path.join(work, "gate21-config-%s.ini" % arm), "w") as s:
            s.write(dump)
    for rnd in range(rounds):
        order = ARMS[rnd % len(ARMS):] + ARMS[:rnd % len(ARMS)]
        if rnd % 2:
            order = list(reversed(order))
        for arm, extra in order:
            for workload in WORKLOADS:
                while load() > LOAD_GATE:
                    time.sleep(15)
                load_start = load()
                tag = "r%d-%s-%s" % (rnd, arm, workload)
                mnt = os.path.join(mnt_root, "mnt-" + tag)
                os.mkdir(mnt)
                log = open(os.path.join(work, "gate21-client-%s.log" % tag), "w")
                proc = subprocess.Popen([client_bin, "--server", endpoint, "--mount", mnt,
                                         "--auth-token-file", token, "--foreground"] + extra,
                                        stdout=log, stderr=subprocess.STDOUT, env=ENV,
                                        start_new_session=True)
                mounts.append((mnt, proc))
                try:
                    deadline = time.monotonic() + 30
                    while not os.path.ismount(mnt):
                        if proc.poll() is not None or time.monotonic() > deadline:
                            raise SystemExit("mount failed for %s" % tag)
                        time.sleep(0.05)
                    result, (names, kind) = RUN[workload](mnt, tag, rnd)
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
                if kind == "mw":
                    rssh(CHECK_MW, export, *names)
                elif kind == "seq":
                    rssh(CHECK_SEQ, export, names[0])
                else:
                    rssh(CHECK_QD, export, names[0])
                row = {"round": rnd, "arm": arm, "workload": workload,
                       "server_load_start": load_start}
                row.update(result)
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
