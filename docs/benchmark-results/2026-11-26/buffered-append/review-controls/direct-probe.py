#!/usr/bin/env python3
"""Diagnose O_DIRECT append on native tmpfs and three local vbaurfs arms."""
import argparse
import csv
import errno
import fcntl
import hashlib
import importlib.util
import json
import mmap
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CASES = (("plain-create", False, True, 11), ("plain-existing", False, False, 12),
         ("direct-create", True, True, 21), ("direct-existing", True, False, 22))
NAMES = tuple(case[0] for case in CASES)
PREFIX = b"P" * 4096
APPEND = os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC
G = None
RETAINED_BUFFERS = []


def payload(tag):
    return tag.to_bytes(8, "little") + bytes([tag]) * (4096 - 8)


def error_record(exc):
    result = {"type": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, OSError):
        result.update(errno=exc.errno, strerror=os.strerror(exc.errno or 0))
    return result


def file_state(path):
    try:
        data = Path(path).read_bytes()
        return {"exists": True, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    except FileNotFoundError:
        return {"exists": False}


def mount_entry(path):
    target = os.path.realpath(path)
    best = None
    with open("/proc/self/mountinfo") as stream:
        for line in stream:
            left, right = line.rstrip("\n").split(" - ", 1)
            fields = left.split()
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
            if (target == point or target.startswith(point.rstrip("/") + "/")) and (
                    best is None or len(point) > len(best[0])):
                best = (point, right.split()[0])
    return best


def mounted(path):
    entry = mount_entry(path)
    return entry is not None and os.path.realpath(path) == entry[0]


def digest(path):
    value = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def identity(process, server, fixture):
    pid = process.pid
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    argv = [part.decode(errors="replace") for part in argv if part]
    status = Path(f"/proc/{pid}/status").read_text()
    uid = int(next(line for line in status.splitlines() if line.startswith("Uid:")).split()[1])
    executable = Path(f"/proc/{pid}/exe")
    mapped, binary = os.stat(executable), os.stat(server)
    same_binary = (mapped.st_dev, mapped.st_ino) == (binary.st_dev, binary.st_ino)
    stat = Path(f"/proc/{pid}/stat").read_text()
    start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
    expected = [str(server), "--listen", f"127.0.0.1:{fixture.port}",
                "--export", fixture.export, "--auth-token-file", fixture.token]
    ok = (uid == os.getuid() and same_binary and argv == expected)
    return {"pid": pid, "uid": uid, "argv": argv, "exe_identity_matches": same_binary,
            "start_ticks": start_ticks, "identity_verified": ok}


def same_process(server):
    stat = Path(f"/proc/{server['pid']}/stat").read_text()
    return int(stat[stat.rfind(")") + 2:].split()[19]) == server["start_ticks"]


def start_tracer(server_pid, root):
    executable = shutil.which("strace")
    result = {"available": bool(executable), "server_pid": server_pid}
    if not executable:
        return None, result
    trace = Path(root) / "server.trace"
    errors = Path(root) / "strace.stderr"
    argv = [executable, "-f", "-e", "trace=openat2,pwrite64,write", "-s", "0",
            "-y", "-o", str(trace), "-p", str(server_pid)]
    with errors.open("w") as stream:
        process = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=stream,
                                   start_new_session=True)
    result.update(pid=process.pid, argv=argv, path=str(trace), attached=False)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and process.poll() is None:
        status = Path(f'/proc/{server_pid}/status').read_text()
        if re.search(rf'^TracerPid:\s+{process.pid}$', status, re.M):
            result["attached"] = True
            break
        time.sleep(0.025)
    if not result["attached"]:
        stop_tracer(process)
        result["error"] = errors.read_text(errors="replace") or "attachment readiness timed out"
    return (process if result["attached"] else None), result


def stop_tracer(process):
    if process is None or process.poll() is not None:
        return None if process is None else process.returncode
    process.send_signal(signal.SIGINT)
    try:
        return process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.terminate()
    try:
        return process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait(timeout=2)


def call_result(call):
    if call.error is not None:
        return {"error": error_record(call.error)}
    return {"return_value": call.value}


def precreate(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        if os.write(fd, PREFIX) != len(PREFIX):
            raise OSError(errno.EIO, "short native prefix write")
    finally:
        os.close(fd)


def one_case(root, backing, spec, server=None):
    name, direct, create, tag = spec
    path = Path(root) / name
    target = Path(backing) / name
    result = {"case": name, "direct_requested": direct, "create": create}
    if direct and not hasattr(os, "O_DIRECT"):
        result.update(status="unsupported", reason="Python lacks O_DIRECT")
        return result
    expected_prefix = b"" if create else PREFIX
    if not create:
        precreate(target)
    result["backing_before"] = file_state(target)
    flags = APPEND | (os.O_DIRECT if direct else 0) | ((os.O_CREAT | os.O_EXCL) if create else 0)
    fd = None
    call = None
    stop_attempted = False
    try:
        try:
            fd = os.open(path, flags, 0o600)
        except OSError as exc:
            result.update(open={"ok": False, **error_record(exc)},
                          status="unsupported" if server is None and direct and exc.errno in (
                              errno.EINVAL, errno.EOPNOTSUPP) else "open_error",
                          backing_after=file_state(target))
            return result
        actual = fcntl.fcntl(fd, fcntl.F_GETFL)
        result["open"] = {"ok": True, "flags_hex": hex(actual),
                          "direct_flag_retained": bool(actual & os.O_DIRECT)}
        aligned = mmap.mmap(-1, 4096)
        aligned[:] = payload(tag)
        try:
            if server is not None and direct:
                # Prime attributes before the pause; do not time the initial fstat.
                os.fstat(fd)
                result["stopped_write"] = {"server_pid": server["pid"]}
                if not server["identity_verified"] or not same_process(server):
                    raise RuntimeError("refusing SIGSTOP: server identity was not revalidated")
                stop_attempted = True
                G.stop_server(server["pid"])
                result["stopped_write"]["stop_state"] = G.process_state(server["pid"])
                call = G.Call(os.write, fd, aligned).start()
                early = call.done.wait(0.35)
                result["stopped_write"]["returned_while_stopped"] = early
                if early:
                    result["stopped_write"].update(call_result(call))
            else:
                try:
                    result["write"] = {"return_value": os.write(fd, aligned)}
                except OSError as exc:
                    result["write"] = {"error": error_record(exc)}
        except BaseException as exc:
            result["operation_error"] = error_record(exc)
        finally:
            if stop_attempted:
                try:
                    G.resume_server(server["pid"])
                    result["stopped_write"]["resume_signal_sent"] = True
                except BaseException as exc:
                    result["stopped_write"]["resume_error"] = error_record(exc)
        if call is not None and not call.done.is_set():
            if call.done.wait(8):
                result["write"] = call_result(call)
            else:
                result["write"] = {"error": {"type": "Timeout", "message": "still blocked 8s after SIGCONT"}}
        elif call is not None:
            result["write"] = call_result(call)
        if call is not None and not call.done.is_set():
            RETAINED_BUFFERS.append(aligned)
            result["aligned_buffer_retained"] = True
        else:
            aligned.close()
    except BaseException as exc:
        result["probe_error"] = error_record(exc)
    finally:
        if fd is not None:
            try:
                os.close(fd)
                result["close"] = {"ok": True}
            except OSError as exc:
                result["close"] = {"ok": False, **error_record(exc)}
    result["backing_after"] = file_state(target)
    try:
        actual = target.read_bytes()
        result["bytes_exact"] = actual == expected_prefix + payload(tag)
    except OSError as exc:
        result["bytes_exact"] = False
        result["backing_read_error"] = error_record(exc)
    good_write = result.get("write", {}).get("return_value") == 4096
    good_stop = server is None or not direct or (
        result.get("stopped_write", {}).get("returned_while_stopped") is False and
        result.get("stopped_write", {}).get("resume_signal_sent") is True)
    good_mode = not direct or result["open"]["direct_flag_retained"]
    passed = (good_write and good_stop and good_mode and result["bytes_exact"] and
              result.get("close", {}).get("ok") is True and "operation_error" not in result and
              "probe_error" not in result)
    if passed:
        result["status"] = "pass"
    elif "error" in result.get("write", {}):
        result["status"] = "write_error"
    else:
        result["status"] = "completion_error"
    return result


def parse_metrics(path):
    wanted = {f"server.dispatch.{op}.{suffix}": f"{op}.{suffix}"
              for op in ("Open", "Create", "WriteFH") for suffix in ("requests", "errors")}
    wanted.update({f"client.fuse.{op}.latency_ns": f"{op}.latency_count"
                   for op in ("open", "create", "write")})
    result = {name: None for name in wanted.values()}
    if not Path(path).exists():
        return {"available": False, "values": result}
    with open(path, newline="") as stream:
        for row in csv.reader(line for line in stream if not line.startswith("#")):
            if len(row) >= 4 and row[1] in wanted:
                result[wanted[row[1]]] = int(row[3] if row[0] == "counter" else row[2])
    return {"available": True, "path": str(path), "values": result}


def assess(case, trace_result):
    if not case["direct_requested"] or case["status"] == "pass":
        return
    if not trace_result.get("attached"):
        case["evidence_assessment"] = "backend path indeterminate: server strace unavailable"
        return
    try:
        lines = [line for line in Path(trace_result["path"]).read_text(errors="replace").splitlines()
                 if case["case"] in line]
    except OSError as exc:
        case["evidence_assessment"] = "trace unreadable: " + str(exc)
        return
    opens = [line for line in lines if "openat2(" in line]
    writes = [line for line in lines if "pwrite64(" in line or "write(" in line]
    if case["status"] == "open_error":
        if any("= -1 " in line for line in opens):
            case["evidence_assessment"] = "named backend openat2 failed; inspect full flags/resolve/errno before assigning a narrower cause"
        elif opens:
            case["evidence_assessment"] = "named backend openat2 observed; inspect its return (or resumed line) before assigning the visible open error"
        else:
            case["evidence_assessment"] = "no named backend openat2 was captured; kernel-FUSE, client, and server pre-open rejection remain undifferentiated"
    elif (case["status"] in ("write_error", "completion_error") and
          any("= -1 " in line for line in writes)):
        case["evidence_assessment"] = "a named backend write syscall failed; see its exact errno"


def trace_excerpt(result):
    if not result.get("path") or not Path(result["path"]).exists():
        return []
    lines = [line for line in Path(result["path"]).read_text(errors="replace").splitlines()
             if any(name in line for name in NAMES) and
             ("openat2(" in line or "pwrite64(" in line or "write(" in line)]
    return [line if len(line) <= 900 else line[:900] + "...[see full trace]" for line in lines[:40]]


def run_arm(label, client, args, fusermount):
    fixture = G.Fixture("direct-" + label, 1)
    export = tempfile.mkdtemp(prefix="vbaurfs-direct-" + label + ".", dir=str(args.export_parent))
    tracer = None
    trace_result = {}
    output = {"arm": label, "client": str(client), "export_parent": str(args.export_parent),
              "export_fs": mount_entry(export)[1]}
    try:
        os.rmdir(fixture.export)
        os.symlink(export, fixture.export)
        native_root = Path(export) / 'native'
        native_root.mkdir()
        output["native"] = [one_case(native_root, native_root, spec) for spec in CASES]
        G.SERVER = str(args.server)
        G.FUSERMOUNT = fusermount
        metrics = Path(fixture.root) / "server-metrics.csv"
        clean = G.clean_child_env
        def server_env():
            env = clean()
            env.update(VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=str(metrics))
            return env
        G.clean_child_env = server_env
        try:
            fixture.start_server()
        finally:
            G.clean_child_env = clean
        output["server"] = identity(fixture.server, args.server, fixture)
        tracer, trace_result = start_tracer(fixture.server.pid, fixture.root)
        output["strace"] = trace_result
        argv = [str(client), "--server", f"127.0.0.1:{fixture.port}", "--auth-token-file", fixture.token,
                "--foreground", "--mount", fixture.mnt]
        if label == "candidate-buffered":
            argv.append("--buffered-append")
        client_metrics = Path(fixture.root) / "client-metrics.csv"
        env = clean()
        env.update(VBAURFS_METRICS="1", VBAURFS_METRICS_FILE=str(client_metrics))
        log_path = Path(fixture.root) / "client.log"
        with log_path.open("w") as stream:
            process = subprocess.Popen(argv, stdout=stream, stderr=subprocess.STDOUT, env=env,
                                       start_new_session=True)
        fixture.clients.append(process)
        fixture.mounts.append(fixture.mnt)
        deadline = time.monotonic() + 10
        while not mounted(fixture.mnt):
            if process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("client mount failed or timed out: " + log_path.read_text(errors="replace"))
            time.sleep(0.025)
        output["mount"] = mounted(fixture.mnt)
        output["fuse"] = [one_case(fixture.mnt, export, spec, output["server"]) for spec in CASES]
        native = {case["case"]: case["status"] for case in output["native"]}
        output["native_direct_control_sufficient"] = all(
            native[name] == "pass" for name in ("direct-create", "direct-existing"))
        output["stop_trace_returncode"] = stop_tracer(tracer)
        tracer = None
        for case in output["fuse"]:
            case["native_control_status"] = native[case["case"]]
            assess(case, trace_result)
    except BaseException as exc:
        output["harness_error"] = error_record(exc)
    finally:
        if fixture.server is not None:
            G.resume_server(fixture.server.pid)
        if tracer is not None:
            output["stop_trace_returncode"] = stop_tracer(tracer)
        try:
            fixture.close()
        except BaseException as exc:
            output.setdefault("cleanup_errors", []).append(str(exc))
        output["server_metrics"] = parse_metrics(Path(fixture.root) / "server-metrics.csv")
        output["client_metrics"] = parse_metrics(Path(fixture.root) / "client-metrics.csv")
        output["strace_excerpt"] = trace_excerpt(trace_result)
        output["fixture_logs"] = fixture.root
        try:
            shutil.rmtree(export)
            output["export_removed"] = True
        except BaseException as exc:
            output["export_removed"] = False
            output.setdefault("cleanup_errors", []).append(str(exc))
    return output


def native_nfs_open(scratch):
    entry = mount_entry(scratch)
    result = {"scratch_fs": None if entry is None else entry[1]}
    if entry is None or not entry[1].startswith("nfs") or not hasattr(os, "O_DIRECT"):
        result["status"] = "not_applicable"
        return result
    path = Path(scratch) / "native-nfs-direct-open"
    try:
        fd = os.open(path, APPEND | os.O_CREAT | os.O_EXCL | os.O_DIRECT, 0o600)
    except OSError as exc:
        result.update(status="open_error", error=error_record(exc))
    else:
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        os.close(fd)
        retained = bool(flags & os.O_DIRECT)
        result.update(status="open_ok" if retained else "open_ok_direct_not_retained",
                      direct_flag_retained=retained, write_tested=False)
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--base-client", required=True, type=Path)
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--export-parent", type=Path, default=Path("/dev/shm"),
                        help="local parent for private backend data; choose /var/tmp for an XFS control")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prototype", required=True, type=Path,
                        help="buffered-append/prototype/test-buffered-append.py")
    args = parser.parse_args()
    for name in ("candidate", "base_client", "server", "prototype"):
        path = getattr(args, name).resolve()
        if not path.is_file() or (name != "prototype" and not os.access(path, os.X_OK)):
            parser.error(f"missing required executable/input: {path}")
        setattr(args, name, path)
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("buffered_append_fixture", args.prototype)
    global G
    G = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(G)
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
    if not fusermount or not Path("/dev/fuse").exists():
        parser.error("FUSE device and fusermount are required")
    args.export_parent = args.export_parent.resolve()
    export_mount = mount_entry(args.export_parent) if args.export_parent.is_dir() else None
    if export_mount is None or export_mount[1].startswith("nfs"):
        parser.error("--export-parent must be an existing local, non-NFS directory")
    args.scratch = args.scratch.resolve()
    args.scratch.mkdir(mode=0o700, parents=True)
    os.chmod(args.scratch, 0o711)
    (args.scratch / 'fixtures').mkdir(mode=0o711)
    os.environ["VBAURFS_TEST_ROOT"] = str(args.scratch / "fixtures")
    binaries = {name: {"path": str(getattr(args, name)), "sha256": digest(getattr(args, name))}
                for name in ("candidate", "base_client", "server")}
    report = {"schema": 1, "binaries": binaries, "native_nfs_open": native_nfs_open(args.scratch), "arms": []}
    arms = (("frozen-default", args.base_client), ("candidate-default", args.candidate),
            ("candidate-buffered", args.candidate))
    for label, client in arms:
        report["arms"].append(run_arm(label, client, args, fusermount))
    report["harness_errors"] = [f"{arm['arm']}: {arm['harness_error']}" for arm in report["arms"]
                                if "harness_error" in arm]
    report["cleanup_errors"] = [f"{arm['arm']}: {error}" for arm in report["arms"]
                                for error in arm.get("cleanup_errors", [])]
    report["control_failures"] = [
        f"{arm['arm']}:{scope}:{case['case']}:{case['status']}"
        for arm in report["arms"] for scope in ("native", "fuse")
        for case in arm.get(scope, []) if not case["direct_requested"] and case["status"] != "pass"]
    report["harness_errors"].extend(report["control_failures"])
    report["insufficient_native_direct_controls"] = [
        arm["arm"] for arm in report["arms"] if not arm.get("native_direct_control_sufficient", False)]
    report["interpretation_limits"] = [
        "direct pass requires retained O_DIRECT, an exact aligned append, remote-stop exclusion on FUSE, successful close, and exact backing bytes",
        "native open(2) and server openat2 with confinement and added flags are different syscall shapes; compare full trace fields",
        "a native direct control is sufficient only when its open and aligned write both pass; use --export-parent /var/tmp for a local non-tmpfs control",
        "plain cases are positive controls; direct open_error or unsupported is never a direct-write pass",
        "native NFS control is direct-open only; no FUSE/NFS matrix or network throughput inference",
    ]
    encoded = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded)
    else:
        sys.stdout.write(encoded)
    return 2 if report["harness_errors"] or report["cleanup_errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
