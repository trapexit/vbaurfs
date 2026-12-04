#!/usr/bin/env python3
"""Per-step client RPC-count regression check on a loopback mount.

One private server; each step gets its own fresh client mount (cold dentry
and attribute caches) whose setup is done directly in the backend export
before mounting, so every step's client.rpc.<Op>.requests counters are
attributable to that step alone. Kernel caching is pinned with
--attr-timeout/--entry-timeout 30 so counts do not depend on wall time.

Each step's counters are read from the client's VBAURFS_METRICS dump at
unmount and compared with tools/rpc-counts.golden, one line per bound:
`<step> <counter> <max> [<floor>]`.
- a listed counter above <max> fails;
- a listed counter missing from the dump fails (metrics must engage);
- an unlisted client.rpc.*.requests counter with a nonzero count fails
  (a new RPC appeared), except the readahead-dependent opcodes below;
- a listed counter below <floor> (default <max>) prints a NOTE so the bound
  can be tightened after an improvement. <floor> < <max> marks a counter
  with observed host noise (e.g. an on-access scanner's stat calls).

Usage: test-rpc-counts.py [SERVER CLIENT] [--golden PATH] [--observe]
  --observe prints the observed counts in golden format and skips checking.
Exit 77 when FUSE is unavailable.
"""

import argparse
import os
import shutil
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import append_fixture as af  # noqa: E402

CLIENT_ARGS = ["--attr-timeout", "30", "--entry-timeout", "30"]
STEP_TIMEOUT = 20.0
LIST_FILES = 200
# Data-path reads depend on kernel readahead and page-cache state.
EXCLUDED = {"client.rpc.ReadFH.requests", "client.rpc.Read.requests"}
RPC_PREFIX = "client.rpc."
RPC_SUFFIX = ".requests"


def _backend_file(path, size):
    with open(path, "wb") as stream:
        stream.write(af.nonzero_pattern(size, len(path)))


# Each step: (name, backend setup(export), mounted action(mnt)).

def _noop(_root):
    pass


def setup_list(export):
    os.mkdir(os.path.join(export, "d"))
    for index in range(LIST_FILES):
        _backend_file(os.path.join(export, "d", "f%04d" % index), 16)


def run_write64k(mnt):
    af.create_file(os.path.join(mnt, "w.bin"), af.nonzero_pattern(65536, 1))


def run_stat(mnt):
    size = os.stat(os.path.join(mnt, "s.bin")).st_size
    af.require(size == 65536, "stat size %d" % size)


def run_create200(mnt):
    # Empty create+close: on hosts with an on-access scanner (Falcon here),
    # newly written files attract foreign opens (OpenReadFH/Release/GetAttr
    # varied 112-196 per 200 files), so content writes stay in write64k.
    sub = os.path.join(mnt, "c")
    os.mkdir(sub)
    for index in range(LIST_FILES):
        os.close(os.open(os.path.join(sub, "f%04d" % index),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def run_list(mnt):
    # Every name first, then every lstat (sorted output, fts, du): the
    # stats come after the listing buffer was delivered, and each one whose
    # kernel dentry was not linked by READDIRPLUS needs a LOOKUP.
    sub = os.path.join(mnt, "d")
    names = sorted(entry.name for entry in os.scandir(sub))
    af.require(len(names) == LIST_FILES, "listed %d entries" % len(names))
    for name in names:
        af.require(os.lstat(os.path.join(sub, name)).st_size == 16,
                   "lstat size of %s" % name)


def run_ls_l(mnt):
    # lstat each entry as the listing returns it (GNU ls -l, rsync): the
    # READDIRPLUS records link the dentries, so no per-entry LOOKUP.
    count = 0
    with os.scandir(os.path.join(mnt, "d")) as entries:
        for entry in entries:
            af.require(os.lstat(entry.path).st_size == 16,
                       "lstat size of %s" % entry.name)
            count += 1
    af.require(count == LIST_FILES, "listed %d entries" % count)


def run_rename(mnt):
    os.rename(os.path.join(mnt, "r.bin"), os.path.join(mnt, "r2.bin"))


def run_unlink(mnt):
    os.unlink(os.path.join(mnt, "u.bin"))


def run_fsync(mnt):
    fd = os.open(os.path.join(mnt, "f.bin"), os.O_WRONLY)
    try:
        af.write_full(fd, af.nonzero_pattern(4096, 2))
        os.fsync(fd)
    finally:
        os.close(fd)


def run_append(mnt):
    fd = os.open(os.path.join(mnt, "a.bin"), os.O_WRONLY | os.O_APPEND)
    try:
        for index in range(8):
            af.write_full(fd, af.append_record(index, 16384))
    finally:
        os.close(fd)


STEPS = [
    ("mount", _noop, lambda _mnt: None),
    ("write64k", _noop, run_write64k),
    ("stat", lambda e: _backend_file(os.path.join(e, "s.bin"), 65536),
     run_stat),
    ("create200", _noop, run_create200),
    ("list", setup_list, run_list),
    ("ls-l", setup_list, run_ls_l),
    ("rename", lambda e: _backend_file(os.path.join(e, "r.bin"), 4096),
     run_rename),
    ("unlink", lambda e: _backend_file(os.path.join(e, "u.bin"), 4096),
     run_unlink),
    ("fsync", lambda e: _backend_file(os.path.join(e, "f.bin"), 4096),
     run_fsync),
    ("append", lambda e: _backend_file(os.path.join(e, "a.bin"), 0),
     run_append),
]


def run_missing(mnt):
    path = os.path.join(mnt, "was-missing")
    for _ in range(4):
        try:
            os.stat(path)
        except FileNotFoundError:
            pass
        else:
            af.fail("a path known not to exist unexpectedly exists")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    af.require(os.stat(path).st_size == 0,
               "creating a previously missing path must invalidate its "
               "negative entry")


STEPS.append(("missing", _noop, run_missing))


def read_requests(path):
    """Return {counter: value} for client.rpc.*.requests rows."""
    counts = {}
    with open(path) as stream:
        for line in stream:
            fields = line.rstrip("\n").split(",")
            if len(fields) == 6 and fields[0] == "counter" \
                    and fields[1].startswith(RPC_PREFIX) \
                    and fields[1].endswith(RPC_SUFFIX):
                counts[fields[1]] = int(fields[3])
    return counts


def run_step(fixture, step, metrics_path):
    name, setup, action = step
    fixture.export_reset()
    setup(fixture.export)

    def env():
        child = fixture.base_env()
        child["VBAURFS_METRICS"] = "1"
        child["VBAURFS_METRICS_FILE"] = metrics_path
        return child

    af.clean_child_env = env
    try:
        fixture.start_clients()
    finally:
        af.clean_child_env = fixture.base_env
    client = fixture.clients[-1]
    try:
        af.Call(action, fixture.mnt).start().finish(STEP_TIMEOUT, name)
    finally:
        fixture.unmount_one(fixture.mnt)
        af.require(not fixture.cleanup_errors,
                   "step %s unmount: %s" % (name, fixture.cleanup_errors))
        try:
            client.wait(timeout=10)
        except Exception:
            af.fail("step %s: client did not exit after unmount" % name)
        fixture.mounts.pop()
        fixture.clients.pop()
    af.require(os.path.exists(metrics_path),
               "step %s: client wrote no metrics dump" % name)
    return read_requests(metrics_path)


class StepFixture(af.Fixture):
    base_env = staticmethod(af.clean_child_env)

    def export_reset(self):
        for entry in os.listdir(self.export):
            path = os.path.join(self.export, entry)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)


def load_golden(path):
    golden = {}
    with open(path) as stream:
        for number, line in enumerate(stream, 1):
            text = line.split("#", 1)[0].strip()
            if not text:
                continue
            fields = text.split()
            af.require(len(fields) in (3, 4)
                       and all(f.isdigit() for f in fields[2:]),
                       "%s:%d: expected '<step> <counter> <max> [<floor>]'"
                       % (path, number))
            bound = int(fields[2])
            floor = int(fields[3]) if len(fields) == 4 else bound
            af.require(floor <= bound, "%s:%d: floor above max"
                       % (path, number))
            golden[(fields[0], fields[1])] = (bound, floor)
    af.require(golden, "%s lists no bounds" % path)
    known = {step[0] for step in STEPS}
    for step, _counter in golden:
        af.require(step in known, "%s: unknown step %s" % (path, step))
    return golden


def check(observed, golden):
    failures = []
    for step, _setup, _action in STEPS:
        counts = observed[step]
        listed = {c for (s, c) in golden if s == step}
        for counter in sorted(listed):
            bound, floor = golden[(step, counter)]
            value = counts.get(counter)
            if value is None:
                print("FAIL %-10s %-36s observed=missing bound=%d"
                      % (step, counter, bound))
                failures.append((step, counter))
            elif value > bound:
                print("FAIL %-10s %-36s observed=%d bound=%d"
                      % (step, counter, value, bound))
                failures.append((step, counter))
            else:
                print("ok   %-10s %-36s observed=%d bound=%d"
                      % (step, counter, value, bound))
                if value < floor:
                    af.note("%s %s observed %d below floor %d; tighten "
                            "tools/rpc-counts.golden" % (step, counter,
                                                         value, floor))
        for counter in sorted(set(counts) - listed - EXCLUDED):
            if counts[counter]:
                print("FAIL %-10s %-36s observed=%d bound=unlisted(0)"
                      % (step, counter, counts[counter]))
                failures.append((step, counter))
    return failures


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("server", nargs="?", default=os.environ.get(
        "VBAURFS_SERVER", os.path.join(root, "build", "vbaurfs-server")))
    parser.add_argument("client", nargs="?", default=os.environ.get(
        "VBAURFS_CLIENT", os.path.join(root, "build", "vbaurfs-client")))
    parser.add_argument("--golden", default=os.path.join(
        root, "tools", "rpc-counts.golden"))
    parser.add_argument("--observe", action="store_true")
    args = parser.parse_args()
    server = os.path.realpath(args.server)
    client = os.path.realpath(args.client)
    for label, path in (("server", server), ("client", client)):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            print("error: %s binary not executable: %s" % (label, path),
                  file=sys.stderr)
            return 2
    if not (shutil.which("fusermount3") or shutil.which("fusermount")) \
            or not os.path.exists("/dev/fuse"):
        print("SKIP: FUSE device or fusermount unavailable", file=sys.stderr)
        return 77
    golden = None if args.observe else load_golden(args.golden)

    fixture = StepFixture("rpc-counts", server, client,
                          client_args=CLIENT_ARGS)
    result = 0
    observed = {}
    try:
        fixture.start_server()
        for step in STEPS:
            observed[step[0]] = run_step(
                fixture, step,
                os.path.join(fixture.log_root, "metrics-%s.csv" % step[0]))
        if args.observe:
            for step, _setup, _action in STEPS:
                for counter, value in sorted(observed[step].items()):
                    if value and counter not in EXCLUDED:
                        print("%s %s %d" % (step, counter, value))
        else:
            failures = check(observed, golden)
            if failures:
                print("FAIL: %d RPC-count bound(s) violated" % len(failures))
                result = 1
            else:
                print("PASS: RPC counts within tools/rpc-counts.golden")
    except BaseException:
        traceback.print_exc()
        result = 2
    finally:
        if not fixture.mounts and fixture.server is not None \
                and fixture.server.poll() is None:
            fixture.server.terminate()
        try:
            fixture.close()
        except BaseException as error:
            print("FAIL: %s" % error, file=sys.stderr)
            result = 2
        if result == 2:
            print("LOGS: %s" % fixture.log_root, file=sys.stderr)
            print("DATA: %s" % fixture.root, file=sys.stderr)
        else:
            fixture.remove_root()
            # remove_root ignores rmtree errors, and an NFS log root can
            # briefly hold .nfs placeholders for the just-exited daemons'
            # log fds; retry, then fail on any residue.
            deadline = time.monotonic() + 5
            leftover = [path for path in (fixture.root, fixture.log_root)
                        if os.path.exists(path)]
            while leftover and time.monotonic() < deadline:
                time.sleep(0.1)
                for path in leftover:
                    shutil.rmtree(path, ignore_errors=True)
                leftover = [path for path in leftover
                            if os.path.exists(path)]
            for path in leftover:
                print("FAIL: fixture residue %s" % path, file=sys.stderr)
                result = 2
    return result


if __name__ == "__main__":
    sys.exit(main())
