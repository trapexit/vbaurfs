#!/usr/bin/env python3
"""Cleanup and audit only the private benchmark runtime named on the CLI."""
import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

SAFE_PREFIX = "/dev/shm/vbaurfs-parity-impl."


def run(argv, timeout=30):
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False)


def exe(pid):
    try:
        return os.path.realpath("/proc/%d/exe" % pid)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def argv(pid):
    try:
        return pathlib.Path("/proc/%d/cmdline" % pid).read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return []


def alive_expected(pid, expected_exe):
    return pid is not None and exe(pid) == os.path.realpath(expected_exe)


def stop_pid(pid, expected_exe, actions, errors):
    if not alive_expected(pid, expected_exe):
        return
    try:
        os.kill(pid, signal.SIGTERM)
        actions.append({"signal": "TERM", "pid": pid})
        for unused in range(100):
            if not alive_expected(pid, expected_exe):
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        actions.append({"signal": "KILL", "pid": pid})
        for unused in range(40):
            if not alive_expected(pid, expected_exe):
                return
            time.sleep(0.05)
        if alive_expected(pid, expected_exe):
            errors.append("pid %d survived owned cleanup" % pid)
    except ProcessLookupError:
        pass
    except BaseException as error:
        errors.append("pid %d: %r" % (pid, error))


def pids_for(expected_exe):
    result = []
    expected = os.path.realpath(expected_exe)
    for item in pathlib.Path("/proc").iterdir():
        if item.name.isdigit() and exe(int(item.name)) == expected:
            result.append(int(item.name))
    return sorted(result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    parser.add_argument("role", choices=("client", "server"))
    args = parser.parse_args()
    root = pathlib.Path(args.root)
    if not args.root.startswith(SAFE_PREFIX) or ".." in root.parts:
        raise SystemExit("unsafe rescue root")
    state_path = root / "runtime/state.json"
    state = {}
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="ascii"))
        if state.get("root") != str(root):
            raise SystemExit("state root mismatch")
    result = {"root": str(root), "role": args.role, "state_present": bool(state),
              "actions": [], "errors": []}
    actions = result["actions"]
    errors = result["errors"]
    if args.role == "client":
        driver_pid = state.get("driver_pid")
        if driver_pid:
            expected_driver = str(root / "bin/driver.py").encode()
            cmdline = argv(driver_pid)
            if any(expected_driver == value for value in cmdline):
                try:
                    os.kill(driver_pid, signal.SIGTERM)
                    actions.append({"signal": "TERM driver", "pid": driver_pid})
                    for unused in range(100):
                        if not pathlib.Path("/proc/%d" % driver_pid).exists():
                            break
                        time.sleep(0.05)
                    if pathlib.Path("/proc/%d" % driver_pid).exists() and any(
                            expected_driver == value for value in argv(driver_pid)):
                        os.kill(driver_pid, signal.SIGKILL)
                        actions.append({"signal": "KILL driver", "pid": driver_pid})
                except ProcessLookupError:
                    pass
        for mount in state.get("mounts", []):
            path = mount["mount"]
            if not path.startswith(str(root / "mnt") + "/"):
                errors.append("unsafe mount path skipped: " + path)
                continue
            if os.path.ismount(path):
                answer = run(["fusermount3", "-u", path], timeout=30)
                actions.append({"unmount": path, "returncode": answer.returncode})
                if answer.returncode and os.path.ismount(path):
                    answer = run(["fusermount3", "-uz", path], timeout=20)
                    actions.append({"lazy_unmount": path, "returncode": answer.returncode})
            stop_pid(mount.get("pid"), mount.get("executable", str(root / "bin/no-such")),
                     actions, errors)
            if os.path.ismount(path):
                errors.append("owned mount remains: " + path)
    server = state.get("server", {})
    if args.role == "server":
        expected_server = str(root / "bin/vbaurfs-server")
        stop_pid(server.get("pid"), expected_server, actions, errors)
        # State can be absent if setup failed before the server PID receipt was
        # copied. The private executable path is still an unambiguous owner.
        for pid in pids_for(expected_server):
            stop_pid(pid, expected_server, actions, errors)
        remaining = pids_for(expected_server)
        result["owned_server_pids_after"] = remaining
        if remaining:
            errors.append("owned server executable still running: %r" % remaining)
    result["ok"] = not errors
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
