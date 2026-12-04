#!/usr/bin/env python3
"""Validate raw write-attribution receipts; no network or mounts required."""
import copy
import csv
import hashlib
import json
import statistics
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOTAL = 2 * 1024 ** 3
ARMS = ("legacy", "current", "big-writes", "local-xattr", "combined", "server-exclusive")
PROBES = ("legacy-serial-control", "legacy-entry-control", "combined-gate-counter")
CURRENT_CLIENT_SHA = "3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749"


class ValidationError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive_member(archive, name):
    with tarfile.open(archive, "r:gz") as tree:
        member = tree.extractfile(name)
        require(member is not None, f"missing source archive member: {archive.name}:{name}")
        return member.read()


def validate_source_identities():
    current = archive_member(ROOT / "source/current-source.tar.gz", "src/client.cpp")
    require(digest(current) == "ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f", "current client source pin")
    require(digest(current) == digest((ROOT / "source/current-client.cpp").read_bytes()), "current client archive/plaintext mismatch")
    server = archive_member(ROOT / "source/current-source.tar.gz", "src/server.cpp")
    require(digest(server) == "cac98e8137cd00ad92ddab408ff10145c66369a0f8ff8ca790e3364d6fa170cf", "current server source pin")
    require(digest(server) == digest((ROOT / "source/current-server.cpp").read_bytes()), "current server archive/plaintext mismatch")
    legacy = ROOT / "source/legacy-source.tar.gz"
    require(digest(archive_member(legacy, "src/client.cpp")) == "199e483de71f57d1bc3d103c440ff9cf660ec0b7313d2f425021ab928ed4720b", "legacy client source pin")
    require(digest(archive_member(legacy, "src/server.cpp")) == "8ced66dae7aec22c3c1a3b37c6d257091c6d67483b5a6a66938e84d67ca2c67d", "legacy server source pin")
    lines = (ROOT / "source/runtime-inputs.sha256").read_text().splitlines()
    for suffix in ("/current/build/vbaurfs-client", "/server-exclusive-current/build/vbaurfs-client"):
        values = [line.split(maxsplit=1)[0] for line in lines if line.split(maxsplit=1)[1].strip().endswith(suffix)]
        require(len(values) == 1 and values[0] == CURRENT_CLIENT_SHA, f"current/control executable identity: {suffix}")
    validate_per_arm_identities()


def validate_per_arm_identities():
    expected = {
        "big-write-only-evidence": ("flag-only-input-hashes.sha256", "input-hashes.sha256"),
        "combined-evidence": ("input-hashes-extra.sha256", "input-hashes.sha256"),
        "local-xattr-only-evidence": ("input-hashes-extra.sha256", "input-hashes.sha256"),
        "busy-control-evidence": ("input-hashes.sha256", "probe-input-hashes.sha256"),
        "busy-counter-evidence": ("input-hashes.sha256", "probe-input-hashes.sha256"),
        "combined-busy-evidence": ("input-hashes.sha256", "probe-input-hashes.sha256"),
        "server-exclusive-evidence": ("input-hashes.sha256", "probe-input-hashes.sha256"),
        "protocol-matched-evidence": ("input-hashes.sha256",),
        "matrix-evidence": ("input-hashes.sha256", "matrix-input-hashes.sha256"),
    }
    records = {}
    original_pins = {
        "/legacy/src/client.cpp": "199e483de71f57d1bc3d103c440ff9cf660ec0b7313d2f425021ab928ed4720b",
        "/legacy/src/server.cpp": "8ced66dae7aec22c3c1a3b37c6d257091c6d67483b5a6a66938e84d67ca2c67d",
        "/current/src/client.cpp": "ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f",
        "/current/src/server.cpp": "cac98e8137cd00ad92ddab408ff10145c66369a0f8ff8ca790e3364d6fa170cf",
    }
    for phase, filenames in expected.items():
        rows = []
        for filename in filenames:
            path = ROOT / "source/per-arm-input-hashes" / phase / filename
            require(path.is_file(), f"missing per-arm identity manifest: {phase}/{filename}")
            for line in path.read_text().splitlines():
                parts = line.split(maxsplit=1)
                require(len(parts) == 2 and len(parts[0]) == 64, f"invalid identity row: {path}")
                require(all(c in "0123456789abcdef" for c in parts[0]), f"invalid identity digest: {path}")
                name = parts[1].strip()
                require(name.startswith("/"), f"identity path is not the recorded absolute input: {path}")
                for suffix, pin in original_pins.items():
                    if name.endswith(suffix):
                        require(parts[0] == pin, f"archive/manifest source mismatch: {name}")
                rows.append((parts[0], name))
        records[phase] = rows
    require(sum(len(paths) for paths in expected.values()) == 17 and len(records) == 9,
            "per-arm/probe manifest coverage")
    for phase in ("busy-control-evidence", "busy-counter-evidence", "combined-busy-evidence", "server-exclusive-evidence"):
        require(any(name.endswith("/src/server.cpp") for _, name in records[phase]), f"counter server source identity: {phase}")
        require(any(name.endswith("/build/vbaurfs-server") for _, name in records[phase]), f"counter server binary identity: {phase}")
    bindings = set()
    for phase, rows in records.items():
        source = {sha for sha, name in rows if name.endswith("/legacy-big-write-only/src/client.cpp")}
        binary = {sha for sha, name in rows if name.endswith("/legacy-big-write-only/build/vbaurfs-client")}
        for source_sha in source:
            for binary_sha in binary:
                bindings.add((source_sha, binary_sha))
    require(bindings == {
        ("ba697cde0211d34a87b7b163f8ae6fa450ea2a44f5bc42ad9b2b0ef42da0cf9e",
         "4e45b4abc8c76e0e21be74436b74b5366ca6c3e9d1e7479e127fcb350baaaf92"),
        ("f9881fdc826eea5ff9d1dbbdbd3c1e302b6eea3f574a0f3b6e27ae98187e8372",
         "40aaf834e75bd5c19ee06a9166d513275e1c29aaf300c7ecb26ca796c5f413f3"),
    }, "big-write and combined source-to-executable bindings")
    require(digest((ROOT / "source/control-source/flag-only-client.cpp").read_bytes()) ==
            "ba697cde0211d34a87b7b163f8ae6fa450ea2a44f5bc42ad9b2b0ef42da0cf9e", "archived big-write client source")


def read_metrics(path):
    with path.open(newline="") as handle:
        raw = list(csv.reader(handle))
    header = next((i for i, row in enumerate(raw) if len(row) >= 4 and row[1:4] == ["name", "count", "total"]), None)
    require(header is not None, f"commented metric header not found: {path}")
    names = ["type"] + raw[header][1:]
    output = {}
    for values in raw[header + 1:]:
        if len(values) != len(names):
            continue
        row = dict(zip(names, values))
        output[row["name"]] = {key: int(value) if key not in ("type", "name") else value for key, value in row.items()}
    require(output, f"no metrics parsed: {path}")
    return output


def validate_fio(body, exit_status, case_name):
    require(body["error"] == 0, f"FIO error: {case_name}")
    require(exit_status == 0, f"FIO process failure: {case_name}")
    expected = {"rw": "write", "bs": "1m", "size": "2g", "ioengine": "sync", "direct": "0",
                "end_fsync": "0", "verify": "crc32c", "verify_fatal": "1", "verify_dump": "1", "unlink": "1"}
    got = body["job options"]
    for key, value in expected.items():
        require(str(got.get(key)) == value, f"FIO option {key}: {case_name}")
    for direction in ("write", "read"):
        require(body[direction]["io_bytes"] == TOTAL, f"2 GiB {direction}/CRC readback: {case_name}")


def load_cases():
    cases = {}
    for label in ARMS + PROBES:
        repetitions = 1 if label in PROBES else 3
        cases[label] = {}
        for rep in range(1, repetitions + 1):
            folder = ROOT / "raw" / label / str(rep)
            job = json.loads((folder / "fio.json").read_text())
            require(len(job["jobs"]) == 1, f"job count: {label}/{rep}")
            cases[label][rep] = {"job": job["jobs"][0],
                               "fio_exit_status": int((folder / "fio.exit-status").read_text()),
                               "client": read_metrics(folder / "client-metrics.csv"),
                               "server": read_metrics(folder / "server-metrics.csv")}
    return cases


def total(case, role, metric):
    row = case[role].get(metric)
    return 0 if row is None else row["total"]


def count(case, role, metric):
    row = case[role].get(metric)
    return 0 if row is None else row["count"]


def summary(case, role, metric):
    require(metric in case[role], f"missing required metric {metric}")
    return case[role][metric]


def metric_case(label, rep, case):
    big = label in ("current", "big-writes", "combined", "combined-gate-counter", "server-exclusive")
    expected_size = 1048576 if big else 4096
    fuse = summary(case, "client", "client.write.fh.accepted_bytes")
    require(fuse["max"] == expected_size and fuse["min"] == expected_size, f"FUSE delivery size: {label}/{rep}")
    require(fuse["count"] * expected_size == TOTAL and fuse["total"] == TOTAL, f"FUSE callback payload: {label}/{rep}")
    logical = summary(case, "client", "client.write.async_bytes")
    require(logical["count"] == 2048 and logical["total"] == TOTAL, f"coalesced logical writes: {label}/{rep}")
    written = summary(case, "server", "server.write.handle.written_bytes")
    require(written["count"] == 2048 and written["total"] == TOTAL, f"accepted server writes: {label}/{rep}")
    xattr = summary(case, "client", "client.fuse.getxattr.latency_ns")
    wait = summary(case, "client", "client.write.inflight_wait_ns")
    if label in ("legacy", "big-writes"):
        require(xattr["total"] > 1_000_000_000 and wait["total"] > 1_000_000_000, f"long settle signature: {label}/{rep}")
        require(summary(case, "client", "client.write.inflight_depth")["max"] == 1, f"old serialization: {label}/{rep}")
    elif label in ("local-xattr", "combined", "current"):
        require(xattr["total"] < 10_000_000 and wait["total"] < 10_000_000, f"settle removal: {label}/{rep}")
    if label == "combined":
        require(case["client"]["client.write.inflight_depth"]["total"] > 4096, f"restored concurrency: {label}/{rep}")
    rpc_count = summary(case, "client", "client.rpc.WriteFH.request_bytes")["count"]
    retries = rpc_count - 2048
    require(retries >= 0, f"RPC accounting: {label}/{rep}")
    sync = count(case, "client", "client.write.remote_sync_request_bytes")
    require(sync == retries, f"extra RPCs versus client synchronous reissues: {label}/{rep}")
    if "server.write.retry_before_write" in case["server"]:
        require(total(case, "server", "server.write.retry_before_write") == sync, f"matched retry counter: {label}/{rep}")
    if big:
        require(total(case, "client", "client.fuse.big_writes_requested") == 1, f"big-write capability requested: {label}/{rep}")
    else:
        require("client.fuse.big_writes_requested" not in case["client"], f"unexpected big-write request: {label}/{rep}")


def validate_cases(cases):
    validate_source_identities()
    for label in ARMS + PROBES:
        for rep, case in cases[label].items():
            validate_fio(case["job"], case["fio_exit_status"], f"{label}/{rep}")
            metric_case(label, rep, case)
    case = cases["legacy-serial-control"][1]
    require("server.write.gate_probe_calls" not in case["server"], "uninstrumented serialized control role")
    case = cases["legacy-entry-control"][1]
    require(total(case, "server", "server.write.gate_probe_calls") == 2048, "serialized gate entry positive control")
    require(total(case, "server", "server.write.exclusive_gate_busy") == 0, "serialized case must not gate-reject")
    case = cases["combined-gate-counter"][1]
    busy = total(case, "server", "server.write.exclusive_gate_busy")
    sync = count(case, "client", "client.write.remote_sync_request_bytes")
    require(busy > 0 and busy == sync, "legacy combined-client gate rejection/reissue equality")
    rpc_count = summary(case, "client", "client.rpc.WriteFH.request_bytes")["count"]
    require(total(case, "server", "server.write.gate_probe_calls") == rpc_count, "instrumented old server entered every write gate")
    for rep in (1, 2, 3):
        case = cases["server-exclusive"][rep]
        require(total(case, "server", "server.write.retry_before_write") > 0, f"exclusive-server negative-control effect: {rep}")
        require(total(case, "server", "server.write.retry_before_write") == count(case, "client", "client.write.remote_sync_request_bytes"), f"v15 gate rejection/reissue equality: {rep}")


def self_test(cases):
    def mutate(label, path, value):
        changed = copy.deepcopy(cases)
        target = changed[label[0]][label[1]]
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
        return changed

    mutations = [
        (("legacy", 1), ("job", "read", "io_bytes"), 1),
        (("big-writes", 1), ("client", "client.write.fh.accepted_bytes", "max"), 4096),
        (("legacy-entry-control", 1), ("server", "server.write.gate_probe_calls", "total"), 0),
        (("combined-gate-counter", 1), ("server", "server.write.exclusive_gate_busy", "total"), 0),
        (("server-exclusive", 1), ("client", "client.write.remote_sync_request_bytes", "count"), 0),
    ]
    rejected = 0
    for label, field, value in mutations:
        try:
            validate_cases(mutate(label, field, value))
        except ValidationError:
            rejected += 1
        else:
            raise ValidationError(f"validator accepted injected defect: {label} {field}")
    require(rejected == len(mutations), "injected-defect coverage")
    print(f"PASS: validator rejected all {rejected} injected counter/payload defects")


def medians(cases):
    return {label: statistics.median(case[rep]["job"]["write"]["bw_bytes"] / 1048576 for rep in (1, 2, 3))
            for label, case in cases.items() if label in ARMS}


def main():
    cases = load_cases()
    try:
        if "--self-test" not in sys.argv[1:]:
            validate_cases(cases)
            print("PASS: 21 cases, each with a 2 GiB write and 2 GiB CRC verification read")
            print("PASS: source/binary identities, 17 per-arm/probe manifests, FUSE sizes, settle signatures, and retry accounting")
            for label, value in medians(cases).items():
                print(f"RATE {label} median_MiB_per_s={value:.6f}")
        self_test(cases)
    except (ValidationError, KeyError, ValueError, TypeError, IndexError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
