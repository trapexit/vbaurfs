#!/usr/bin/env python3
"""nlookup balance for READDIRPLUS linking, on an instrumented scratch
client (nlookup-instrument.py).

Workload on one mount (attr/entry timeout 1 s):
  - list a 300-file dir with an lstat per entry (records linked);
  - re-list after a change through the mount (stale buffer path);
  - list a dir with hardlinks;
  - list again after the entries expire (kernel re-looks them up);
  - with VBAURFS_FAIL_RDP_REPLY=N, the Nth linked READDIRPLUS reply is
    dropped and EIO returned; the listing is retried;
  - unlink every file and rmdir every directory through the mount, so the
    kernel evicts the inodes and sends FORGET while the connection lives.
A plain FUSE mount gets no DESTROY and its inodes are evicted only after
the connection is aborted, so references of names still cached at
unmount are never returned; removing every name first makes the kernel
return them all. Then, for every nodeid that ever got kernel references:
given == forgotten + undone, and no node keeps an nlookup.
argv: tools_dir server client [fail_n]"""
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin = sys.argv[2], sys.argv[3]
fail_n = sys.argv[4] if len(sys.argv) > 4 else "0"
ledger = os.path.join(os.environ["TMPDIR"], "nlookup-ledger-%d.txt" % os.getpid())
fx = af.Fixture("nlbal", server_bin, client_bin,
                client_args=["--attr-timeout", "1", "--entry-timeout", "1"])
eio = 0
try:
    fx.start_server()
    exp = fx.export
    os.mkdir(os.path.join(exp, "a"))
    for i in range(300):
        with open(os.path.join(exp, "a", "f%03d" % i), "wb") as f:
            f.write(b"x" * 8)
    os.mkdir(os.path.join(exp, "h"))
    with open(os.path.join(exp, "h", "one"), "wb") as f:
        f.write(b"1")
    for k in range(5):
        os.link(os.path.join(exp, "h", "one"), os.path.join(exp, "h", "l%d" % k))
    base = af.clean_child_env

    def env():
        child = base()
        child["VBAURFS_NLOOKUP_LEDGER"] = ledger
        child["VBAURFS_FAIL_RDP_REPLY"] = fail_n
        return child
    af.clean_child_env = env
    fx.start_clients()
    af.clean_child_env = base
    mnt = fx.mnt

    def ls_l(d):
        global eio
        for attempt in range(5):
            try:
                n = 0
                with os.scandir(d) as it:
                    for e in it:
                        os.lstat(e.path)
                        n += 1
                return n
            except OSError as error:
                if error.errno != 5:
                    raise
                eio += 1
        raise RuntimeError("listing kept failing")

    assert ls_l(os.path.join(mnt, "a")) == 300
    with open(os.path.join(mnt, "a", "f150"), "ab") as f:
        f.write(b"y")
    assert ls_l(os.path.join(mnt, "a")) == 300
    time.sleep(1.2)
    assert ls_l(os.path.join(mnt, "a")) == 300
    for i in range(300):
        os.unlink(os.path.join(mnt, "a", "f%03d" % i))
    for name in ["one"] + ["l%d" % k for k in range(5)]:
        os.unlink(os.path.join(mnt, "h", name))
    os.rmdir(os.path.join(mnt, "a"))
    os.rmdir(os.path.join(mnt, "h"))
    time.sleep(1.0)  # let the evictions' FORGETs reach the daemon
    os.statvfs(mnt)  # instrumented lib writes the ledger on STATFS
finally:
    fx.close()
    fx.remove_root()

client_log = None
rows = []
for line in open(ledger):
    nodeid, given, forgotten, undone, now, remembered = line.split()
    rows.append((int(nodeid), int(given), int(forgotten), int(undone), int(now), int(remembered)))
os.unlink(ledger)
bad = [r for r in rows if r[1] != r[2] + r[3]]
live = [r for r in rows if r[4] - (1 if r[5] == 1 else 0) > 0]
given = sum(r[1] for r in rows)
undone = sum(r[3] for r in rows)
print("nodes=%d given=%d forgotten=%d undone=%d eio_retries=%d" %
      (len(rows), given, sum(r[2] for r in rows), undone, eio))
print("unbalanced=%d live_nlookup=%d" % (len(bad), len(live)))
for r in (bad + live)[:10]:
    print("  nodeid=%d given=%d forgotten=%d undone=%d nlookup=%d remembered=%d" % r)
ok = not bad and not live and given > 600 and (fail_n == "0" or (undone > 0 and eio > 0))
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
