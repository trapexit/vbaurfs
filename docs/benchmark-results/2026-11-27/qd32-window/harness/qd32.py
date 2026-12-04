#!/usr/bin/env python3
"""Plan item 2.1: QD32 4 KiB random-write attribution, cross-host.

Run on the client host. One vbaurfs-server on SERVER_HOST (/dev/shm export).
Per round, each arm gets a fresh mount and a fresh pre-sized file created on
the backend, then one fio libaio job writes every 4 KiB block once in random
order at the given iodepth (direct=1, fallocate=none), followed by a CRC32C
read-back verify. vb arms run with client metrics so the window-wait and
in-flight depth counters attribute the waits; SSHFS arms are the peer.

usage: qd32.py WORKDIR SERVER_HOST SERVER_IP ROUNDS FILE_MIB IODEPTH
"""
import json
import os
import random
import shlex
import subprocess
import sys
import tempfile
import time

work, server_host, server_ip, rounds, file_mib, iodepth, ios = sys.argv[1:8]
rounds, file_mib, iodepth, IOS = int(rounds), int(file_mib), int(iodepth), int(ios)
LOAD_GATE = 40.0
binr = os.path.join(work, "bin")
client_bin = os.path.join(binr, "vbaurfs-client")
server_bin = os.path.join(binr, "vbaurfs-server")
token = os.path.join(work, "token")
TR = os.path.expanduser("~/.cache/vbaurfs-toolroot/root")
FIO = os.path.join(TR, "usr/bin/fio")
PLUGIN = os.path.join(TR, "usr/lib64/fio/fio-libaio.so")
SSHFS = {"ssh373": os.path.join(TR, "usr/bin/sshfs"),
         "ssh377x4": os.path.join(TR, "ssh377/usr/bin/sshfs")}
ARMS = [("vb-default", "vb", []),
        ("vb-w32", "vb", ["--write-max-in-flight", "32"]),
        ("vb-w64", "vb", ["--write-max-in-flight", "64"]),
        ("ssh373", "ssh373", []),
        ("ssh377x4", "ssh377x4", ["max_conns=4"])]
PREFIXES = ("client.write.window_wait.", "client.write.inflight_depth",
            "client.rpc.WriteFH.requests", "client.write.async_flushes",
            "client.write.sync_flushes", "client.write.coalesced_chunks",
            "client.write.buffered_chunks", "client.fuse.write.latency_ns",
            "client.rpc.WriteFH.latency_ns", "process.cpu.")


def ssh(argv, **kw):
    return subprocess.run(["ssh", "-n", "-T", "-o", "BatchMode=yes", server_host]
                          + argv, **kw)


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


root = ssh(["mktemp", "-d", "/dev/shm/vbaurfs-qd32.XXXXXX"],
           capture_output=True, timeout=60).stdout.decode().strip()
assert root.startswith("/dev/shm/vbaurfs-qd32."), root
export = root + "/export"
ssh(["mkdir", export], check=True, timeout=60)
mnt_root = tempfile.mkdtemp(prefix="vbaurfs-qd32-mnt.", dir="/dev/shm")
os.chmod(mnt_root, 0o711)
port = random.randint(30000, 39999)
endpoint = "%s:%d" % (server_ip, port)
server_log = open(os.path.join(work, "qd32-server.log"), "wb")
server = subprocess.Popen(
    ["ssh", "-T", "-o", "BatchMode=yes", server_host, "env", "-u", "VBAURFS_METRICS",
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
        "server_host": server_host, "endpoint": endpoint, "rounds": rounds,
        "file_mib": file_mib, "iodepth": iodepth,
        "client_loadavg_start": open("/proc/loadavg").read().strip(),
        "server_loadavg_start": ssh(["cat", "/proc/loadavg"], capture_output=True,
                                    timeout=30).stdout.decode().strip()}}), flush=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VBAURFS_")}
    for rnd in range(rounds):
        order = ARMS[rnd % len(ARMS):] + ARMS[:rnd % len(ARMS)]
        if rnd % 2:
            order = list(reversed(order))
        for arm, family, extra in order:
            tag = "r%d-%s" % (rnd, arm)
            name = "qd32-%s.dat" % tag
            # Quiet-window gate: the server host is shared (vLLM, fuse-overlayfs
            # on NFS). Start a trial only when its 1-minute load is below the
            # gate; record the load seen at start and at end of each trial.
            gate_deadline = time.monotonic() + 1800
            while True:
                load_start = float(ssh(["cat", "/proc/loadavg"], capture_output=True,
                                       timeout=30).stdout.decode().split()[0])
                if load_start <= LOAD_GATE:
                    break
                if time.monotonic() > gate_deadline:
                    raise SystemExit("server load stayed above %.0f for 30 min" % LOAD_GATE)
                time.sleep(15)
            ssh(["truncate", "-s", "%dM" % file_mib, os.path.join(export, name)],
                check=True, timeout=60)
            mnt = os.path.join(mnt_root, "mnt-" + tag)
            os.mkdir(mnt)
            metrics = os.path.join(work, "qd32-metrics-%s.csv" % tag)
            if family == "vb":
                argv = [client_bin, "--server", endpoint, "--mount", mnt,
                        "--auth-token-file", token, "--foreground"] + extra
                e = dict(env, VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=metrics)
            else:
                options = ["BatchMode=yes", "default_permissions", "idmap=user"] + extra
                argv = [SSHFS[family], "%s:%s" % (server_host, export), mnt, "-f",
                        "-o", ",".join(options)]
                e = dict(env, LD_LIBRARY_PATH=os.path.join(TR, "usr/lib64"))
            log = open(os.path.join(work, "qd32-client-%s.log" % tag), "w")
            proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                    env=e, start_new_session=True)
            mounts.append((mnt, proc))
            fio_out = None
            try:
                deadline = time.monotonic() + 30
                while not os.path.ismount(mnt):
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise SystemExit("mount failed for %s" % tag)
                    time.sleep(0.05)
                fio_argv = [FIO, "--name=qd32", "--filename=" + os.path.join(mnt, name),
                            "--rw=randwrite", "--bs=4k", "--size=%dM" % file_mib,
                            "--number_ios=%d" % IOS,
                            "--iodepth=%d" % iodepth, "--ioengine=external:" + PLUGIN,
                            "--direct=1", "--fallocate=none", "--randrepeat=1",
                            "--randseed=%d" % (731 + rnd), "--verify=crc32c",
                            "--do_verify=1", "--verify_fatal=1", "--end_fsync=0",
                            "--fsync_on_close=0", "--output-format=json"]
                fe = dict(env, LD_LIBRARY_PATH=os.path.join(TR, "usr/lib64"))
                start = time.monotonic()
                r = subprocess.run(fio_argv, capture_output=True, env=fe, timeout=900)
                wall = time.monotonic() - start
                if r.returncode != 0:
                    raise SystemExit("fio failed %s: %s" % (tag, r.stderr.decode()[-2000:]))
                fio_out = json.loads(r.stdout.decode()[r.stdout.decode().index("{"):])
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
            st = ssh(["stat", "-c", "%s", os.path.join(export, name)], capture_output=True,
                     timeout=60).stdout.decode().strip()
            ssh(["rm", "-f", os.path.join(export, name)], timeout=60)
            job = fio_out["jobs"][0]
            w = job["write"]
            pct = w["clat_ns"].get("percentile", {})
            load_end = float(ssh(["cat", "/proc/loadavg"], capture_output=True,
                                 timeout=30).stdout.decode().split()[0])
            row = {"round": rnd, "arm": arm, "wall_s": wall,
                   "server_load_start": load_start, "server_load_end": load_end,
                   "write_iops": w["iops"], "write_bw_kib": w["bw"],
                   "write_runtime_ms": w["runtime"], "write_ios": w["total_ios"],
                   "clat_p50_us": pct.get("50.000000", 0) / 1000.0,
                   "clat_p95_us": pct.get("95.000000", 0) / 1000.0,
                   "clat_p99_us": pct.get("99.000000", 0) / 1000.0,
                   "verify_read_ios": job["read"]["total_ios"],
                   "error": job["error"], "backend_size": int(st),
                   "metrics": metrics_rows(metrics) if family == "vb" else {}}
            if row["error"] != 0 or row["backend_size"] != file_mib << 20 or \
                    row["write_ios"] != IOS or row["verify_read_ios"] != IOS:
                raise SystemExit("integrity failure: %r" % row)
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
