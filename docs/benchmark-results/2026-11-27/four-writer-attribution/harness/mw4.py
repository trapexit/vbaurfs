#!/usr/bin/env python3
"""Plan item 2.4 + 2.1: four-writer attribution, cross-host.

Run on the client host. One vbaurfs-server (metrics on, graceful TERM so its
dump lands) on SERVER_HOST with a /dev/shm export. Per round and policy, each
arm gets a fresh mount; fio writes 4 files x MIB with 1 MiB sync writes, no
fsync (the pinned multi-write-1m-x4 shape). Policies: default (fio's posix
fallocate, serialized create), default-parallel (create_serialize=0), none.

Per-job timestamps come from a wrapper that records each job's file open and
close via fio's write_lat_log is not needed: fio JSON gives per-job runtime,
and the client metrics give per-phase totals (fallocate latency, settle,
exclusive-scope waits, window waits). The server dump gives
server.syscall.fallocate_ns and lease_acquire_ns. Server metrics are
cumulative over the whole run; the per-trial attribution comes from the client.

usage: mw4.py WORKDIR SERVER_HOST SERVER_IP ROUNDS MIB
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import time

work, server_host, server_ip, rounds, mib = sys.argv[1:6]
rounds, mib = int(rounds), int(mib)
LOAD_GATE = 40.0
binr = os.path.join(work, "bin")
client_bin = os.path.join(binr, "vbaurfs-client")
server_bin = os.path.join(binr, "vbaurfs-server")
token = os.path.join(work, "token")
TR = os.path.expanduser("~/.cache/vbaurfs-toolroot/root")
FIO = os.path.join(TR, "usr/bin/fio")
SSH377 = os.path.join(TR, "ssh377/usr/bin/sshfs")
ARMS = [("vb-default", "vb", []),
        ("vb-bytes2m", "vb", ["--write-max-in-flight-bytes", "2097152"]),
        ("vb-bytes4m", "vb", ["--write-max-in-flight-bytes", "4194304"]),
        ("ssh377x4", "ssh", ["max_conns=4"])]
POLICIES = ["default", "default-parallel", "none"]
PREFIXES = ("client.fuse.fallocate.", "client.fuse.create.", "client.fuse.write.latency_ns",
            "client.fuse.flush.", "client.fuse.release.", "client.write.window_wait.",
            "client.write.inflight_depth", "client.rpc.FAllocate.", "client.rpc.WriteFH.",
            "client.write.deferred_settles", "process.cpu.")


def ssh(argv, **kw):
    return subprocess.run(["ssh", "-n", "-T", "-o", "BatchMode=yes", server_host]
                          + argv, **kw)


def load():
    return float(ssh(["cat", "/proc/loadavg"], capture_output=True,
                     timeout=30).stdout.decode().split()[0])


def metrics_rows(path):
    out = {}
    if not os.path.exists(path):
        return out
    for line in open(path):
        parts = line.strip().split(",")
        if len(parts) == 6 and parts[1].startswith(PREFIXES):
            if parts[0] == "summary":
                out[parts[1]] = {"count": int(parts[2]), "total": int(parts[3]),
                                 "min": int(parts[4]), "max": int(parts[5])}
            else:
                out[parts[1]] = int(parts[3])
    return out


root = ssh(["mktemp", "-d", "/dev/shm/vbaurfs-mw4.XXXXXX"],
           capture_output=True, timeout=60).stdout.decode().strip()
assert root.startswith("/dev/shm/vbaurfs-mw4."), root
export = root + "/export"
server_metrics = root + "/server-metrics.csv"
ssh(["mkdir", export], check=True, timeout=60)
mnt_root = tempfile.mkdtemp(prefix="vbaurfs-mw4-mnt.", dir="/dev/shm")
os.chmod(mnt_root, 0o711)
port = random.randint(30000, 39999)
endpoint = "%s:%d" % (server_ip, port)
server_log = open(os.path.join(work, "mw4-server.log"), "wb")
server = subprocess.Popen(
    ["ssh", "-T", "-o", "BatchMode=yes", server_host, "env", "VBAURFS_METRICS=1",
     "VBAURFS_METRICS_FILE=" + server_metrics,
     "bash", os.path.join(binr, "ssh-bound"), server_bin, "--export", export,
     "--listen", endpoint, "--workers", "16", "--auth-token-file", token],
    stdout=server_log, stderr=subprocess.STDOUT)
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
    print(json.dumps({"info": {
        "client_host": os.uname().nodename, "client_kernel": os.uname().release,
        "server_host": server_host, "endpoint": endpoint, "rounds": rounds, "mib": mib,
        "client_loadavg_start": open("/proc/loadavg").read().strip()}}), flush=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
    for rnd in range(rounds):
        policies = POLICIES if rnd % 2 == 0 else list(reversed(POLICIES))
        for policy in policies:
            order = ARMS[rnd % len(ARMS):] + ARMS[:rnd % len(ARMS)]
            if rnd % 2:
                order = list(reversed(order))
            for arm, family, extra in order:
                gate_deadline = time.monotonic() + 1800
                while True:
                    load_start = load()
                    if load_start <= LOAD_GATE:
                        break
                    if time.monotonic() > gate_deadline:
                        raise SystemExit("server load above gate for 30 min")
                    time.sleep(15)
                tag = "r%d-%s-%s" % (rnd, policy, arm)
                mnt = os.path.join(mnt_root, "mnt-" + tag)
                os.mkdir(mnt)
                metrics = os.path.join(work, "mw4-metrics-%s.csv" % tag)
                if family == "vb":
                    argv = [client_bin, "--server", endpoint, "--mount", mnt,
                            "--auth-token-file", token, "--foreground"] + extra
                    e = dict(env, VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=metrics)
                else:
                    options = ["BatchMode=yes", "default_permissions", "idmap=user"] + extra
                    argv = [SSH377, "%s:%s" % (server_host, export), mnt, "-f",
                            "-o", ",".join(options)]
                    e = dict(env, LD_LIBRARY_PATH=os.path.join(TR, "usr/lib64"))
                log = open(os.path.join(work, "mw4-client-%s.log" % tag), "w")
                proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                        env=e, start_new_session=True)
                mounts.append((mnt, proc))
                try:
                    deadline = time.monotonic() + 30
                    while not os.path.ismount(mnt):
                        if proc.poll() is not None or time.monotonic() > deadline:
                            raise SystemExit("mount failed for %s" % tag)
                        time.sleep(0.05)
                    fio_argv = [FIO, "--output-format=json", "--group_reporting=0",
                                "--rw=write", "--bs=1m", "--size=%dm" % mib,
                                "--ioengine=sync", "--direct=0", "--end_fsync=0",
                                "--fsync_on_close=0", "--buffer_pattern=0xac"]
                    if policy == "none":
                        fio_argv.append("--fallocate=none")
                    elif policy == "default-parallel":
                        fio_argv.append("--create_serialize=0")
                    for index in range(4):
                        fio_argv += ["--name=mw%d" % index,
                                     "--filename=" + os.path.join(mnt, "mw-%s.%d" % (tag, index))]
                    start = time.monotonic()
                    r = subprocess.run(fio_argv, capture_output=True, env=env, timeout=900)
                    wall = time.monotonic() - start
                    if r.returncode != 0:
                        raise SystemExit("fio failed %s: %s" % (tag, r.stderr.decode()[-2000:]))
                    text = r.stdout.decode()
                    fio_out = json.loads(text[text.index("{"):])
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
                check = ("import os,sys\n"
                         "want=bytes([0xac])*(1<<20)\n"
                         "n=int(sys.argv[2])\n"
                         "for i in range(4):\n"
                         "  f=os.path.join(sys.argv[1],'mw-%s.%d'%(sys.argv[3],i))\n"
                         "  assert os.stat(f).st_size==n<<20,(f,os.stat(f).st_size)\n"
                         "  with open(f,'rb') as s:\n"
                         "    for k in range(n):\n"
                         "      assert s.read(1<<20)==want,(f,k)\n"
                         "  os.unlink(f)\n"
                         "print('ok')\n")
                cr = ssh(["python3", "-c", "'%s'" % check.replace("'", "'\\''"), export,
                          str(mib), tag], capture_output=True, timeout=600)
                if cr.stdout.strip() != b"ok":
                    raise SystemExit("backend verify failed %s: %r" % (tag, cr.stderr[-800:]))
                jobs = fio_out["jobs"]
                p = lambda j, q: j["write"]["clat_ns"].get("percentile", {}).get(q, 0) / 1e6
                row = {"round": rnd, "policy": policy, "arm": arm, "wall_s": wall,
                       "complete_mib_s": 4 * mib / wall,
                       "server_load_start": load_start,
                       "jobs": [{"name": j["jobname"], "bw_kib": j["write"]["bw"],
                                 "runtime_ms": j["write"]["runtime"],
                                 "job_runtime_ms": j["job_runtime"],
                                 "clat_p50_ms": p(j, "50.000000"),
                                 "clat_p95_ms": p(j, "95.000000"),
                                 "clat_p99_ms": p(j, "99.000000")} for j in jobs],
                       "metrics": metrics_rows(metrics) if family == "vb" else {}}
                print(json.dumps(row), flush=True)
finally:
    for mnt, proc in mounts:
        subprocess.run(["fusermount3", "-uz", mnt], check=False)
        proc.kill()
    # Stop the remote server gracefully (SIGTERM to the exact PID whose exe is
    # our staged binary and whose argv holds our endpoint) so its atexit
    # metrics dump is written; ssh-bound then exits with its child.
    stop = ("for p in $(pgrep -u $(id -u) -f -- '--listen %s'); do "
            "[ \"$(readlink /proc/$p/exe)\" = %s ] && kill -TERM $p; done; "
            "for i in $(seq 100); do pgrep -u $(id -u) -f -- '--listen %s' >/dev/null || exit 0; "
            "sleep 0.1; done; exit 1") % (endpoint, server_bin, endpoint)
    ssh(["bash", "-c", "'%s'" % stop.replace("'", "'\\''")], timeout=60)
    try:
        server.wait(timeout=60)
    except subprocess.TimeoutExpired:
        server.terminate()
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()
    server_log.close()
    dump = ssh(["cat", server_metrics], capture_output=True, timeout=60).stdout
    with open(os.path.join(work, "mw4-server-metrics.csv"), "wb") as s:
        s.write(dump)
    ssh(["rm", "-rf", root], timeout=60)
    for leftover in os.listdir(mnt_root):
        os.rmdir(os.path.join(mnt_root, leftover))
    os.rmdir(mnt_root)
