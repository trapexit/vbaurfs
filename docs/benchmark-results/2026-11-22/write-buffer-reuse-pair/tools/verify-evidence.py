#!/usr/bin/env python3
"""Verify this frozen C01 evidence bundle without lab access."""
import ast
import hashlib
from pathlib import Path, PurePosixPath
import json
import os
import subprocess
import sys
import tarfile
import tempfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(value, dict), str(path) + ": expected a JSON object")
    return value


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            digest.update(block)
    return digest.hexdigest()


def main():
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
    manifest = root / "SHA256SUMS"
    listed = set()
    for line in manifest.read_text(encoding="ascii").splitlines():
        digest, name = line.strip().split(maxsplit=1)
        relative = PurePosixPath(name[2:] if name.startswith("./") else name)
        require(not relative.is_absolute() and ".." not in relative.parts,
                "unsafe manifest path: " + name)
        filename = str(relative)
        require(filename != "SHA256SUMS", "manifest includes itself")
        path = root / relative
        require(path.is_file() and not path.is_symlink(), "missing or linked artifact: " + filename)
        require(sha256_file(path) == digest, "sha256 mismatch: " + filename)
        require(filename not in listed, "duplicate manifest path: " + filename)
        listed.add(filename)
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*")
              if path.is_file() and path.name != "SHA256SUMS"}
    require(actual == listed, "file-set mismatch versus SHA256SUMS")

    raw = root / "raw/paired-v1"
    original = read_json(raw / "analysis.log")
    scratch_parent = os.environ.get("TMPDIR")
    with tempfile.TemporaryDirectory(prefix="verify-c01-", dir=scratch_parent) as temp:
        run = subprocess.run([sys.executable, str(root / "tools/analyze-paired-client.py"),
                              str(raw / "receipts"), temp + "/replayed"],
                             text=True, capture_output=True, check=False)
        require(run.returncode == 0, "analysis replay failed: " + run.stderr)
        replayed = json.loads(run.stdout)
    require(replayed == original, "replayed analysis differs from the frozen analysis")
    require(original["metadata"]["fio_trials"] == 72, "wrong FIO trial count")
    require(original["metadata"]["pattern_verified_backend_files"] == 180,
            "wrong number of backend payload validations")
    require(original["metadata"]["ordered_alternation_validated"] is True,
            "alternation was not validated")
    for workload in ("single", "multi"):
        result = original["workloads"][workload]
        require(result["verdict"] == "NO_DEMONSTRATED_GAIN", "unexpected performance verdict")
        require(result["faster_pairs_of_nine"] == 5, "unexpected favorable-pair count")
        require(result["median_paired_change_percent"] < result["maximum_absolute_placebo_change_percent"],
                "candidate exceeds the placebo noise bound")

    control_log = (root / "checks/analyzer-selftest.log").read_text(encoding="ascii")
    for marker in ("SYNTHETIC_ANALYZER_VALID_FIXTURE_PASS",
                   "SYNTHETIC_ANALYZER_UNKNOWN_PREFIX_REJECTED",
                   "SYNTHETIC_ANALYZER_BAD_BACKEND_DIGEST_REJECTED",
                   "SYNTHETIC_ANALYZER_INCOMPLETE_FIO_JOB_REJECTED"):
        require(marker in control_log, "missing analyzer control: " + marker)

    source_sha = {}
    for line in (raw / "c01-pairs-v1-source.sha256").read_text(encoding="ascii").splitlines():
        digest, old_path = line.strip().split(maxsplit=1)
        for prefix, arm in (("pair-baseline-src", "baseline"), ("pair-c01-src", "candidate")):
            if "/" + prefix + "/src/client.cpp" in old_path:
                saved_arm = "control" if arm == "baseline" else arm
                actual_sha = sha256_file(root / "source" / (saved_arm + "-client.cpp"))
                require(actual_sha == digest, "source binding mismatch: " + arm)
                source_sha[arm] = digest
                with tarfile.open(root / "source" / (saved_arm + "-source.tar.gz"), "r:gz") as archive:
                    member = archive.getmember("src/client.cpp")
                    require(member.isfile(), "archived client source is not a regular file: " + arm)
                    stream = archive.extractfile(member)
                    require(stream is not None and hashlib.sha256(stream.read()).hexdigest() == digest,
                            "source archive mismatch: " + arm)
    require(set(source_sha) == {"baseline", "candidate"}, "incomplete source bindings")

    console = (root / "checks/offset-v8-console.log").read_text(encoding="ascii")
    allocate_line = next(line for line in console.splitlines() if line.startswith("ALLOCATION_AB_VALIDATED "))
    allocate = ast.literal_eval(allocate_line.split(" ", 1)[1])
    require(allocate["baseline_requests"] == 2048 and allocate["c01_requests"] == 4,
            "unexpected allocation probe counts")
    require(abs(allocate["reduction_percent"] - (1.0 - 4.0 / 2048.0) * 100.0) < 1e-12,
            "wrong allocation reduction")
    pinned_clients = {}
    for line in (raw / "c01-pairs-v1-binaries.sha256").read_text(encoding="ascii").splitlines():
        digest, path = line.strip().split(maxsplit=1)
        pinned_clients[path] = digest
    for arm in ("baseline", "candidate"):
        config = (root / "offset-v8" / arm / "runtime/config.txt").read_text(encoding="ascii")
        binary = next(line.split("=", 1)[1] for line in config.splitlines() if line.startswith("client_bin="))
        require(binary.endswith("/pair-baseline-src/build/vbaurfs-client") if arm == "baseline"
                else binary.endswith("/pair-c01-src/build/vbaurfs-client"), "wrong client binary role: " + arm)
        hashes = (root / "offset-v8" / arm / "runtime/client-hashes.txt").read_text(encoding="ascii")
        actual_digest = next((line.split(maxsplit=1)[0] for line in hashes.splitlines()
                              if line.split(maxsplit=1)[1] == binary), None)
        require(actual_digest is not None, "missing client binary digest: " + arm)
        require(pinned_clients.get(binary) == actual_digest,
                "validation client differs from the timed binary: " + arm)

    payload_line = next(line for line in console.splitlines() if line.startswith("PAYLOAD_BYTE_IDENTITY_VALIDATED "))
    payload_summary = ast.literal_eval(payload_line.split(" ", 1)[1])
    payload_sha = None
    for arm in ("baseline", "candidate"):
        receipts = [read_json(root / "offset-v8" / arm / "receipts" / name)
                    for name in ("source.json", "backend.json")]
        expected = {"algorithm": "SHAKE-256(SEED || uint64le(chunk index) || uint32le(chunk bytes))",
                    "seed_id": "vbaurfs-c01-vary-offset-v1", "bytes": 2 * 1024**3,
                    "chunks": 2048, "chunk_bytes": 1024**2}
        for operation, record in zip(("write", "verify"), receipts):
            require(record["operation"] == operation, "wrong payload operation: " + arm)
            for key, value in expected.items():
                require(record[key] == value, "payload schema mismatch: " + arm + "/" + key)
            require(record["path"] == "vary-offset.0.bin", "unexpected payload filename")
        require(receipts[0]["sha256"] == receipts[1]["sha256"], "source/backend digest mismatch: " + arm)
        require(receipts[0]["sha256"] == payload_summary["sha256"],
                "console digest does not match payload receipts")
        payload_sha = payload_summary["sha256"] if payload_sha is None else payload_sha
        require(receipts[0]["sha256"] == payload_sha, "different payload digests across arms")

    independently = hashlib.sha256()
    seed = b"vbaurfs-c01-vary-offset-v1"
    for index in range(2048):
        chunk = hashlib.shake_256(seed + index.to_bytes(8, "little") + (1024**2).to_bytes(4, "little")).digest(1024**2)
        independently.update(chunk)
    require(independently.hexdigest() == payload_sha,
            "independently generated full payload digest mismatch")
    print(json.dumps({"status": "PASS", "fio_trials": 72, "backend_files_verified": 180,
                      "recorded_allocation_requests": allocate["baseline_requests"],
                      "candidate_allocation_requests": allocate["c01_requests"],
                      "full_variable_payload_bytes_independently_hashed": 2 * 1024**3,
                      "payload_sha256": payload_sha, "source_sha256": source_sha,
                      "performance_verdict": "NO_DEMONSTRATED_GAIN"}, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
