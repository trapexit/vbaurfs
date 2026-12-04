#!/usr/bin/env python3
"""Stage and run one isolated, explicitly pinned buffered-append experiment."""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import secrets
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
WORK = HERE.parent
BASELINE_CLIENT_SHA = "57db1de6a75bd13c7cace2a86ab7e5bce9c4233b694a31360a6f4a37cad548ca"
# Protocol 17 (st_dev in stat records) cannot interoperate with the frozen
# v16 server, so every vbaurfs arm uses the candidate's own server; the
# frozen v16 client is staged only as a hash-verified, unmounted companion.
SAFE_PREFIX = "/dev/shm/vbaurfs-parity-impl.buffered-append."


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(argv, timeout=120, stdout=None):
    return subprocess.run(argv, stdin=subprocess.DEVNULL,
                          stdout=stdout if stdout is not None else subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False)


def ssh(host, remote, timeout=120, stdout=None):
    return run(["ssh", "-T", "-o", "BatchMode=yes", host] + remote,
               timeout=timeout, stdout=stdout)


def scp(source, destination, timeout=180, recursive=False):
    argv = ["scp", "-q", "-o", "BatchMode=yes"]
    if recursive:
        argv.append("-r")
    argv += [str(source), destination]
    return run(argv, timeout=timeout)


def require_success(answer, description):
    if answer.returncode:
        raise RuntimeError("%s: rc=%d stderr=%s" % (
            description, answer.returncode, answer.stderr.decode("ascii", "replace")[-2000:]))


def stage_file(host, source, remote_path):
    answer = scp(source, host + ":" + str(remote_path))
    require_success(answer, "staging %s to %s" % (source, host))


def prepare_host(host, root, files):
    answer = ssh(host, ["test ! -e %s && umask 077 && mkdir -p %s/bin %s/export %s/runtime" %
                        (root, root, root, root)])
    require_success(answer, "private root setup on " + host)
    for source, name in files:
        stage_file(host, source, root / "bin" / name)


def rescue(host, root, role, output):
    with open(output, "wb") as stream:
        answer = ssh(host, ["timeout 90 python3 %s/bin/rescue.py %s %s" % (root, root, role)],
                     timeout=105, stdout=stream)
    pathlib.Path(str(output) + ".stderr").write_bytes(answer.stderr)
    return answer.returncode


def remove_root(host, root):
    code = "'import shutil,sys;shutil.rmtree(sys.argv[1])'"
    return ssh(host, ["python3 -c %s %s" % (code, root)], timeout=120).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--client-host", default="iml310.nyp-lab.ms.com")
    parser.add_argument("--server-host", default="iml39.nyp-lab.ms.com")
    parser.add_argument("--server-ip", default="10.253.3.139")
    parser.add_argument("--candidate-client-binary", type=pathlib.Path,
                        default=WORK / "candidate/build/vbaurfs-client")
    parser.add_argument("--candidate-client-sha256", required=True)
    parser.add_argument("--baseline-client-binary", type=pathlib.Path,
                        default=WORK / "base/build/vbaurfs-client")
    parser.add_argument("--baseline-client-sha256", default=BASELINE_CLIENT_SHA)
    parser.add_argument("--server-binary", type=pathlib.Path,
                        default=WORK / "candidate/build/vbaurfs-server")
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--buffered-arg", action="append", default=[],
                        help="one candidate buffered argv token; repeat and use = for leading dashes")
    parser.add_argument("--off-arg", action="append", default=[],
                        help="one explicit candidate flag-off argv token; repeat and use = for leading dashes")
    parser.add_argument("--mode", choices=("fsync-close", "close-only"), default="fsync-close")
    parser.add_argument("--proof-arm", choices=("off", "buffered"),
                        help="separate unscored metrics-on candidate leg")
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--append-mibs", default="64,128")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--results-root", type=pathlib.Path, default=WORK / "results")
    args = parser.parse_args()
    if args.proof_arm:
        args.rounds = 1
        args.append_mibs = "64"
        args.mode = "fsync-close"
    elif args.rounds < 5:
        parser.error("at least five rounds are required")
    if not args.buffered_arg:
        parser.error("explicit --buffered-arg tokens are required; a placebo run is forbidden")
    if not args.label or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                             for char in args.label):
        parser.error("--label must be nonempty ASCII alphanumerics, dash, or underscore")
    binary_args = [
        ("candidate client", args.candidate_client_binary, args.candidate_client_sha256),
        ("baseline client", args.baseline_client_binary, args.baseline_client_sha256),
        ("candidate server", args.server_binary, args.server_sha256),
    ]
    hashes = {}
    for name, path, expected in binary_args:
        actual = sha256(path)
        if actual != expected:
            parser.error("%s hash mismatch: actual=%s expected=%s path=%s" %
                         (name, actual, expected, path))
        hashes[name] = actual
    if args.baseline_client_sha256 != BASELINE_CLIENT_SHA:
        parser.error("this experiment requires the exact frozen protocol-v16 client pin")
    if args.candidate_client_sha256 == args.baseline_client_sha256:
        parser.error("candidate and frozen v16 client executables must differ")
    args.results_root.mkdir(parents=True, exist_ok=True)
    identity = secrets.token_hex(6)
    remote_root = pathlib.Path(SAFE_PREFIX + identity)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    label = "buffered-%s%s-%s-%s-%s" % (
        args.mode, ("-metrics-" + args.proof_arm) if args.proof_arm else "",
        args.label, stamp, identity)
    result_dir = args.results_root / label
    result_dir.mkdir(exist_ok=False)
    driver_args = [
        "--root", str(remote_root), "--server-host", args.server_host,
        "--server-ip", args.server_ip, "--client-sha256", args.candidate_client_sha256,
        "--baseline-client-sha256", args.baseline_client_sha256,
        "--server-sha256", args.server_sha256, "--phase", "append",
        "--rounds", str(args.rounds), "--append-mibs", args.append_mibs,
        "--mode", args.mode,
    ]
    driver_args += ["--candidate-vb-extra=" + token for token in args.buffered_arg]
    driver_args += ["--candidate-off-extra=" + token for token in args.off_arg]
    if args.proof_arm:
        driver_args.append("--proof-arm=" + args.proof_arm)
    driver_source = "metrics_driver.py" if args.proof_arm else "buffered_driver.py"
    helper_files = [
        (driver_source, "driver.py"),
        ("buffered_driver.py", "buffered_driver.py"),
        ("driver.py", "parity_driver.py"),
        ("backend.py", "backend.py"),
        ("append_backend.py", "append_backend.py"),
        ("rescue.py", "rescue.py"),
        ("ssh-bound", "ssh-bound"),
    ]
    harness_hashes = {source: sha256(HERE / source) for source, name in helper_files}
    for source in ("run_buffered_append.py", "analyze_buffered_append.py",
                   "analyze_metrics_proof.py"):
        harness_hashes[source] = sha256(HERE / source)
    invocation = {
        "schema_version": 1, "label": label, "started_utc": stamp,
        "remote_root": str(remote_root), "client_host": args.client_host,
        "server_host": args.server_host, "server_ip": args.server_ip,
        "candidate_client_binary": str(args.candidate_client_binary),
        "candidate_client_sha256": args.candidate_client_sha256,
        "baseline_client_binary": str(args.baseline_client_binary),
        "baseline_client_sha256": args.baseline_client_sha256,
        "server_binary": str(args.server_binary), "server_sha256": args.server_sha256,
        "buffered_args": args.buffered_arg, "off_args": args.off_arg,
        "mode": args.mode, "rounds": args.rounds, "append_mibs": args.append_mibs,
        "harness_sha256": harness_hashes, "driver_args": driver_args,
        "local_command": [sys.executable] + sys.argv,
        "metrics": ("enabled for this separate unscored mechanism proof" if args.proof_arm else
                    "disabled; inherited VBAURFS_* is rejected on both hosts"),
        "proof_arm": args.proof_arm,
        "run_authority": "invoked only after parent start authorization and local validity screening",
        "integrity": "one immediate full backend tagged-order/SHA-256 verification after close on every trial",
        "resampling": "none; this label is a single predeclared run",
    }
    (result_dir / "invocation.json").write_text(
        json.dumps(invocation, indent=2, sort_keys=True) + "\n", encoding="ascii")
    staged = []
    driver_rc = 125
    client_rescue = server_rescue = collection_rc = 125
    client_remove = server_remove = None
    try:
        client_files = [(HERE / source, name) for source, name in helper_files]
        client_files += [(args.candidate_client_binary, "vbaurfs-client"),
                         (args.baseline_client_binary, "vbaurfs-client-baseline")]
        prepare_host(args.client_host, remote_root, client_files)
        staged.append(args.client_host)
        server_files = [(HERE / "backend.py", "backend.py"),
                        (HERE / "append_backend.py", "append_backend.py"),
                        (HERE / "rescue.py", "rescue.py"),
                        (HERE / "ssh-bound", "ssh-bound"),
                        (args.server_binary, "vbaurfs-server")]
        prepare_host(args.server_host, remote_root, server_files)
        staged.append(args.server_host)
        with open(result_dir / "driver.stdout.log", "wb") as stdout, \
                open(result_dir / "driver.stderr.log", "wb") as stderr:
            process = subprocess.Popen(
                ["ssh", "-T", "-o", "BatchMode=yes", args.client_host,
                 "python3", str(remote_root / "bin/driver.py")] + driver_args,
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
            try:
                driver_rc = process.wait(timeout=args.timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
                driver_rc = 124
    except BaseException as error:
        (result_dir / "launcher-error.txt").write_text(repr(error) + "\n", encoding="ascii")
    finally:
        if args.client_host in staged:
            client_rescue = rescue(args.client_host, remote_root, "client",
                                   result_dir / "cleanup-client.json")
        if args.server_host in staged:
            server_rescue = rescue(args.server_host, remote_root, "server",
                                   result_dir / "cleanup-server.json")
        if args.client_host in staged:
            answer = scp(args.client_host + ":" + str(remote_root / "results/."),
                         str(result_dir), timeout=600, recursive=True)
            collection_rc = answer.returncode
            (result_dir / "collection.stderr.log").write_bytes(answer.stderr)
            nested = result_dir / "results"
            if collection_rc == 0 and nested.is_dir():
                for item in list(nested.iterdir()):
                    destination = result_dir / item.name
                    if destination.exists():
                        raise RuntimeError("collection filename collision: " + str(destination))
                    os.replace(item, destination)
                nested.rmdir()
        if args.client_host in staged and client_rescue == 0 and collection_rc == 0:
            client_remove = remove_root(args.client_host, remote_root)
        if args.server_host in staged and server_rescue == 0 and collection_rc == 0:
            server_remove = remove_root(args.server_host, remote_root)
    status = {
        "driver_rc": driver_rc, "client_rescue_rc": client_rescue,
        "server_rescue_rc": server_rescue, "collection_rc": collection_rc,
        "client_runtime_remove_rc": client_remove, "server_runtime_remove_rc": server_remove,
        "remote_root": str(remote_root),
    }
    analysis_rc = None
    if (result_dir / "results.json").exists():
        with open(result_dir / "analysis.stdout.log", "wb") as stdout, \
                open(result_dir / "analysis.stderr.log", "wb") as stderr:
            analyzer = "analyze_metrics_proof.py" if args.proof_arm else "analyze_buffered_append.py"
            analysis_rc = subprocess.run(
                [sys.executable, str(HERE / analyzer), str(result_dir)],
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr).returncode
    status["analysis_rc"] = analysis_rc
    (result_dir / "launcher-status.json").write_text(
        json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="ascii")
    print(json.dumps({"result_dir": str(result_dir), "status": status}, sort_keys=True))
    ok = all(value == 0 for value in (driver_rc, client_rescue, server_rescue, collection_rc,
                                      client_remove, server_remove, analysis_rc))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
