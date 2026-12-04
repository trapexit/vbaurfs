#!/usr/bin/env python3
"""A max-only client preset must be reloadable, not just valid in memory."""
import os
import pathlib
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time

BUILD_DIR = os.environ.get("VBAURFS_BUILD_DIR", "build")
SERVER_BIN = os.path.realpath(os.environ.get("VBAURFS_SERVER", os.path.join(BUILD_DIR, "vbaurfs-server")))
CLIENT_BIN = os.path.realpath(os.environ.get("VBAURFS_CLIENT", os.path.join(BUILD_DIR, "vbaurfs-client")))
CHILD_ENV = {key: value for key, value in os.environ.items() if not key.startswith("VBAURFS_")}
ERROR_MIN_EXCEEDS_MAX = "min_connections cannot exceed max_connections"


def fail_timeout(_signum, _frame):
    raise TimeoutError("client preset round-trip test exceeded its time budget")


def start(command, log_path):
    with log_path.open("ab") as log:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, env=CHILD_ENV)


def stop(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def wait_for_server(server, port):
    deadline = time.monotonic() + 10
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            if server.poll() is not None:
                raise RuntimeError("server exited before accepting connections")
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def live_connection_count(pid, port):
    inodes = set()
    for descriptor in pathlib.Path("/proc/%d/fd" % pid).iterdir():
        try:
            target = os.readlink(descriptor)
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    established = set()
    with pathlib.Path("/proc/%d/net/tcp" % pid).open() as stream:
        next(stream)
        for line in stream:
            fields = line.split()
            if fields[2].endswith(":%04X" % port) and fields[3] == "01":
                established.add(fields[9])
    return len(inodes & established)


def remove_reaped_fixture(root):
    """Tolerate brief NFS silly-renames after all child processes are reaped.

    Retrying is allowed only for the fixture's known directories/files and
    regular .nfs<hex> placeholders. Any other residue remains a hard failure.
    """
    allowed_dirs = {str(root / name) for name in ("export", "mnt", "invalid-mnt")}
    allowed_files = {str(root / name) for name in
                     ("auth.token", "server.log", "client.log", "max-only.ini",
                      "invalid-pair.log")}
    allowed_files.add(str(root / "export" / "roundtrip.dat"))
    deadline = time.monotonic() + 2
    while True:
        try:
            shutil.rmtree(root)
            return
        except FileNotFoundError:
            return
        except OSError:
            if not root.exists():
                return
            residual = []
            unexpected = []

            def raise_walk_error(error):
                raise error

            for current, dirs, files in os.walk(root, onerror=raise_walk_error):
                for name in dirs:
                    path = os.path.join(current, name)
                    relative = os.path.relpath(path, root)
                    residual.append(relative + "/")
                    if (path not in allowed_dirs or os.path.islink(path) or
                        not os.path.isdir(path) or os.path.ismount(path)):
                        unexpected.append(relative + "/")
                for name in files:
                    path = os.path.join(current, name)
                    relative = os.path.relpath(path, root)
                    residual.append(relative)
                    nfs_name = (name.startswith(".nfs") and len(name) > 4 and
                                all(char in "0123456789abcdefABCDEF"
                                    for char in name[4:]))
                    if (not stat.S_ISREG(os.lstat(path).st_mode) or
                        (path not in allowed_files and not nfs_name)):
                        unexpected.append(relative)
            if root.is_mount():
                unexpected.append(".")
            if unexpected:
                raise RuntimeError("unexpected fixture residue: %r; all residue: %r" %
                                   (unexpected, residual))
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def main():
    for binary in (SERVER_BIN, CLIENT_BIN):
        if not os.access(binary, os.X_OK):
            raise RuntimeError("binary not found or not executable: " + binary)
    if not os.path.exists("/dev/fuse"):
        print("SKIP: /dev/fuse is unavailable")
        return 77
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
    if fusermount is None:
        print("SKIP: fusermount is unavailable")
        return 77

    signal.signal(signal.SIGALRM, fail_timeout)
    signal.alarm(60)
    test_root = os.environ.get("VBAURFS_TEST_ROOT")
    if test_root:
        os.makedirs(test_root, mode=0o711, exist_ok=True)
    root = pathlib.Path(tempfile.mkdtemp(prefix="vbaurfs-client-preset.", dir=test_root))
    root.chmod(0o711)
    export = root / "export"
    mount = root / "mnt"
    export.mkdir()
    mount.mkdir()
    token = root / "auth.token"
    token.write_text(secrets.token_hex(32) + "\n")
    token.chmod(0o600)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    endpoint = "127.0.0.1:%d" % port
    server = start([SERVER_BIN, "--listen", endpoint, "--export", str(export),
                    "--auth-token-file", str(token)], root / "server.log")
    client = None
    invalid = None
    bad_mount = root / "invalid-mnt"
    mounted = False
    succeeded = False
    try:
        wait_for_server(server, port)
        raw_preset = subprocess.check_output(
            [CLIENT_BIN, "--server", endpoint, "--mount", str(mount),
             "--auth-token-file", str(token), "--max-connections=4",
             "--dump-config"],
            stderr=subprocess.STDOUT, env=CHILD_ENV, timeout=10)
        assert token.read_text().strip().encode() not in raw_preset
        preset_text = raw_preset.decode("ascii")
        values = dict(line.split("=", 1) for line in preset_text.splitlines()
                      if "=" in line)
        minimum = int(values["min-connections"])
        maximum = int(values["max-connections"])
        # Max-only is not a request to make every connection warm. Accept
        # either a retained smaller minimum or a downward-clamped one.
        assert maximum == 4 and 0 <= minimum <= maximum, values
        preset = root / "max-only.ini"
        # Preserve the exact dump. Reloading must not require a min override.
        preset.write_bytes(raw_preset)
        client = start([CLIENT_BIN, "--config", str(preset), "--foreground"],
                       root / "client.log")
        deadline = time.monotonic() + 15
        mounted = os.path.ismount(mount)
        while not mounted:
            if client.poll() is not None:
                error_text = (root / "client.log").read_text()
                raise RuntimeError(
                    "client exited while loading the dumped preset; "
                    "min=%s max=%s\n%s" %
                    ("'" + values.get("min-connections", "<missing>") + "'",
                     "'" + values["max-connections"] + "'", error_text))
            if time.monotonic() >= deadline:
                raise RuntimeError("dumped preset did not mount within 15 seconds")
            time.sleep(0.02)
            mounted = os.path.ismount(mount)
        # Check the serialized contract as well as actual reload behavior.
        connections = live_connection_count(client.pid, port)
        assert minimum <= connections <= maximum, (values, connections)

        payload = bytes([0x5A]) * 4096
        fd = os.open(mount / "roundtrip.dat",
                     os.O_RDWR | os.O_CREAT | os.O_DIRECT, 0o600)
        try:
            assert os.pwrite(fd, payload, 0) == len(payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        assert (export / "roundtrip.dat").read_bytes() == payload

        subprocess.run([fusermount, "-u", str(mount)], check=True,
                       capture_output=True, timeout=15)
        mounted = False
        client.wait(timeout=15)
        assert client.returncode == 0, client.returncode

        # The server remains live, so this rejection must come from argument
        # validation rather than an unavailable endpoint.
        assert server.poll() is None
        bad_mount.mkdir()
        invalid = start([CLIENT_BIN, "--server", endpoint, "--mount", str(bad_mount),
                         "--auth-token-file", str(token), "--foreground",
                         "--min-connections=16", "--max-connections=4"],
                        root / "invalid-pair.log")
        invalid.wait(timeout=5)
        assert invalid.returncode != 0, "explicit min=16/max=4 was accepted"
        error_text = (root / "invalid-pair.log").read_text()
        assert ERROR_MIN_EXCEEDS_MAX in error_text, error_text
        succeeded = True
    except BaseException:
        print("FAIL: fixture retained at %s" % root)
        raise
    finally:
        if client is not None and mounted:
            subprocess.run([fusermount, "-uz", str(mount)],
                           capture_output=True, timeout=10)
        if invalid is not None:
            stop(invalid)
        if client is not None:
            stop(client)
        stop(server)
        # A mutant that accepts the invalid pair must not leave its mount behind.
        if bad_mount.is_mount():
            subprocess.run([fusermount, "-uz", str(bad_mount)],
                           capture_output=True, timeout=10)
        signal.alarm(0)

    if succeeded:
        remove_reaped_fixture(root)
        print("PASS: max-only preset dump/reload mounted; connections=%d "
              "(min=%d max=%d); fsync/readback exact; "
              "explicit invalid pair rejected" %
              (connections, minimum, maximum))
    else:
        print("FAIL: fixture retained at %s" % root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
