#!/usr/bin/env python3
"""Verify the packaged shared-root QD32 attribution evidence using stdlib only."""
from pathlib import Path, PurePosixPath
import csv
import hashlib
import json
import shlex

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
REPORT = json.loads((ROOT / "interleave-read-attribution.json").read_text(encoding="ascii"))
MARKDOWN = (ROOT / "interleave-read-attribution.md").read_text(encoding="ascii")
FIO = Path("receipts/fio/randread-4k-qd32-vb-r1.json")
INPUT_KINDS = {
    "fio": FIO,
    "metrics": Path("server-metrics.csv"),
    "trial_order": Path("receipts/trial-order.jsonl"),
    "config": Path("runtime/config.txt"),
    "server_argv": Path("runtime/server.argv"),
    "server_hashes": Path("runtime/server-hashes.txt"),
}
EXPECTED_LABELS = {
    f"interleave-read02-{arm}-r{pair}"
    for pair in range(1, 5) for arm in ("base", "candidate")
}
OPS = ("GetAttr", "Hello", "Open", "ReadFH", "Release")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def packaged_input(relative):
    pure = PurePosixPath(relative)
    assert not pure.is_absolute() and ".." not in pure.parts, relative
    assert pure.parts[:2] == ("complete-comparison", "artifacts"), relative
    target = RAW.joinpath(*pure.parts)
    assert target.is_file(), target
    return target


def counter(values, name):
    row = values.get(("counter", name))
    return int(row["total"]) if row else 0


assert REPORT["schema"] == "vbaurfs-interleave-read-attribution-v1"
assert len(REPORT["pairs"]) == 4
assert [p["pair"] for p in REPORT["pairs"]] == [1, 2, 3, 4]
assert "start_epoch_ns" in REPORT["execution_order_rule"]
assert "start_epoch_ns" in REPORT["execution_order_provenance"]
assert "total_ns / count / 1000" in REPORT["units"]["duration_us"]
assert "all direct response opcodes" in REPORT["units"]["direct_send"]
assert REPORT["metrics_provenance"]["artifact_run_byte_identity_verified_for_all_cases"]
assert REPORT["metrics_provenance"]["snapshot_after_trial_end_verified_for_all_cases"]

expected_inputs = {
    f"complete-comparison/artifacts/{label}/{relative.as_posix()}"
    for label in EXPECTED_LABELS for relative in INPUT_KINDS.values()
}
assert len(expected_inputs) == 48
assert set(REPORT["input_sha256"]) == expected_inputs
for relative, wanted in sorted(REPORT["input_sha256"].items()):
    assert sha256(packaged_input(relative)) == wanted, relative

run_metrics = {
    (PurePosixPath("complete-comparison/run") / label / "server-metrics.csv").as_posix()
    for label in EXPECTED_LABELS
}
packaged_files = {
    path.relative_to(RAW).as_posix() for path in RAW.rglob("*") if path.is_file()
}
assert packaged_files == expected_inputs | run_metrics
assert len(packaged_files) == 56

seen_labels = set()
completed_reads = 0
base_direct = 0
candidate_direct = 0
verified_orders = []
for pair in REPORT["pairs"]:
    number = pair["pair"]
    observed_order = []
    for arm in ("base", "candidate"):
        case = pair[arm]
        pair_number = case["pair"]
        assert pair_number == number and case["arm"] == arm
        expected_label = f"interleave-read02-{arm}-r{number}"
        assert case["label"] == expected_label
        assert case["label"] not in seen_labels
        seen_labels.add(case["label"])
        artifact = Path("complete-comparison/artifacts") / case["label"]

        # Every recorded case input must resolve to that same case, never another label.
        for kind, relative in INPUT_KINDS.items():
            expected = (Path("complete-comparison/artifacts") / case["label"] / relative).as_posix()
            assert case["inputs"][kind]["path"] == expected
            assert packaged_input(expected).is_file()

        fio_path = RAW / artifact / FIO
        document = json.loads(fio_path.read_text(encoding="ascii"))
        assert len(document["jobs"]) == 1
        job = document["jobs"][0]
        assert job["jobname"] == "randread-4k-qd32"
        assert job["error"] == 0
        assert job["read"]["total_ios"] == 10000
        assert job["job options"]["iodepth"] == "32"
        assert job["iodepth_level"]["32"] > 99
        assert case["iops"] == job["read"]["iops"]
        assert case["completed_random_reads"] == job["read"]["total_ios"]
        assert case["iodepth_32_percent"] == job["iodepth_level"]["32"]
        completed_reads += case["completed_random_reads"]

        metrics_path = RAW / artifact / "server-metrics.csv"
        lines = metrics_path.read_text(encoding="ascii").splitlines()
        assert lines[0].startswith("# vbaurfs metrics snapshot unix_ns=")
        assert lines[1] == "# type,name,count,total,min,max"
        snapshot_ns = int(lines[0].rsplit("=", 1)[1])
        rows = list(csv.DictReader([lines[1][2:], *lines[2:]]))
        values = {(row["type"], row["name"]): row for row in rows}
        assert len(values) == len(rows)
        run_copy = RAW / "complete-comparison/run" / case["label"] / "server-metrics.csv"
        assert metrics_path.read_bytes() == run_copy.read_bytes()

        trials_path = RAW / artifact / "receipts/trial-order.jsonl"
        trials = [json.loads(line) for line in trials_path.read_text(encoding="ascii").splitlines()]
        matching = [
            trial for trial in trials
            if trial.get("arm") == "vb"
            and trial.get("workload") == "randread-4k-qd32"
            and trial.get("rep") == 1
        ]
        assert len(matching) == 1
        trial = matching[0]
        assert snapshot_ns > trial["end_epoch_ns"] >= trial["start_epoch_ns"]
        assert case["loadavg"] == trial["loadavg"]
        observed_order.append((trial["start_epoch_ns"], arm))

        config_path = RAW / artifact / "runtime/config.txt"
        config = dict(line.split("=", 1) for line in config_path.read_text(encoding="ascii").splitlines())
        original_run_root = str(Path(REPORT["root"]) / "complete-comparison")
        expected_server = str(Path(original_run_root) / arm / "vbaurfs-server")
        assert config["session"] == original_run_root
        assert config["label"] == case["label"]
        assert config["mode"] == "qd32" and config["metrics"] == "1"
        assert config["server_bin"] == expected_server

        argv_path = RAW / artifact / "runtime/server.argv"
        argv = shlex.split(argv_path.read_text(encoding="ascii"))
        server_index = argv.index(expected_server)
        server_argv = argv[server_index:]
        export = server_argv[server_argv.index("--export") + 1]
        listen = server_argv[server_argv.index("--listen") + 1]
        assert export == str(Path(original_run_root) / "export")
        assert case["server"]["executable"] == expected_server
        assert case["server"]["shared_export_root"] == export
        assert case["server"]["listen"] == listen
        hash_lines = (RAW / artifact / "runtime/server-hashes.txt").read_text(encoding="ascii").splitlines()
        assert len(hash_lines) == 1
        recorded_hash, recorded_path = hash_lines[0].split(None, 1)
        assert recorded_path.strip() == expected_server
        assert recorded_hash == case["server"]["sha256"]

        requests = counter(values, "server.dispatch.ReadFH.requests")
        assert requests == case["read_fh_requests"] == 10000
        direct = counter(values, "server.response.ReadFH.direct_frames")
        assert direct == case["direct_frames"]
        assert case["enqueued"] == counter(values, "server.response.enqueued")
        assert case["non_direct_read_fh_requests"] == requests - direct
        if arm == "base":
            assert direct == 0
            base_direct += direct
        else:
            assert 0 < direct <= requests
            candidate_direct += direct

        all_direct = sum(counter(values, f"server.response.{op}.direct_frames") for op in OPS)
        dispatch = sum(counter(values, f"server.dispatch.{op}.requests") for op in OPS)
        enqueued = counter(values, "server.response.enqueued")
        assert all_direct == case["all_direct_frames"]
        assert all_direct + enqueued == counter(values, "server.scheduler.batch_enqueued") == dispatch

        summaries = (
            ("pread_handle", "server.syscall.pread_handle_ns"),
            ("read_fh_dispatch", "server.dispatch.ReadFH.latency_ns"),
            ("read_fh_worker", "server.request.ReadFH.worker_ns"),
            ("direct_send", "server.response.direct_send_ns"),
            ("frontend_read_to_submit", "server.frontend.read_to_submit_ns"),
        )
        for key, name in summaries:
            saved = case[key]
            row = values.get(("summary", name))
            if row is None:
                assert saved is None
                assert key == "direct_send" and arm == "base"
                continue
            assert saved["count"] == int(row["count"])
            assert saved["total_ns"] == int(row["total"])
            assert saved["min_us"] == float(row["min"]) / 1000
            assert saved["max_us"] == float(row["max"]) / 1000
            assert saved["mean_us"] == float(row["total"]) / float(row["count"]) / 1000
        if arm == "candidate":
            assert case["direct_send"]["count"] == all_direct
        queue_row = values[("summary", "server.response.queue_depth")]
        queue = case["response_queue_depth"]
        assert queue["count"] == int(queue_row["count"])
        assert queue["total"] == int(queue_row["total"])
        assert queue["mean"] == float(queue_row["total"]) / float(queue_row["count"])

    assert len(observed_order) == 2
    assert observed_order[0][0] != observed_order[1][0]
    derived_order = [arm for _, arm in sorted(observed_order)]
    assert pair["execution_order"] == derived_order
    order_text = " -> ".join(derived_order)
    assert any(line.startswith(f"| {number} | {order_text} |") for line in MARKDOWN.splitlines())
    assert pair["candidate_base_iops_ratio"] == pair["candidate"]["iops"] / pair["base"]["iops"]
    assert pair["candidate_minus_base_iops"] == pair["candidate"]["iops"] - pair["base"]["iops"]
    verified_orders.append(f"pair {number}: {order_text}")

assert seen_labels == EXPECTED_LABELS and len(seen_labels) == 8
coverage = REPORT["coverage"]
assert coverage["pairs"] == 4 and coverage["cases"] == 8
assert coverage["completed_random_reads"] == completed_reads == 80000
assert coverage["base_direct_frames"] == base_direct == 0
assert coverage["candidate_direct_frames"] == candidate_direct == 39696
assert coverage["candidate_direct_frames_all_cases_nonzero"] is True
assert coverage["base_direct_frames_all_cases_zero"] is True

# Package-level credentials and portability checks: historical argv pathnames are not token files.
for path in ROOT.rglob("*"):
    assert not path.is_symlink(), path
    if path.is_file():
        lowered = path.name.lower()
        assert lowered != "token" and lowered not in ("id_rsa", "id_ed25519"), path
        assert path.suffix.lower() not in (".pem", ".key", ".p12", ".pfx"), path

print("PASS: 4 pairs, 8 uniquely assigned cases, 80000 completed random reads")
print("PASS: all 48 embedded input/source hashes and 8 artifact/run metrics identities")
print("PASS: fio correctness, direct-frame expectations, counter identities, timing units and runtime bindings")
for order in verified_orders:
    print("PASS timestamp order:", order)
print("PASS: packaged-input resolution and no token/private-key files")
