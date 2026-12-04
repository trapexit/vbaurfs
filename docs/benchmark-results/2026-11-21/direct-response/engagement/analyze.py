#!/usr/bin/env python3
"""Validate the preserved direct-response engagement and emit its summary."""
import csv
import hashlib
import json
from pathlib import Path
import re
import sys


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent)
    raw = root / "raw"
    metrics_bytes = (raw / "server-metrics.csv").read_bytes()
    assert metrics_bytes == (raw / "server-side-metrics.csv").read_bytes(), (
        "the preserved and independent server-side snapshots differ"
    )
    lines = metrics_bytes.decode("ascii").splitlines()
    rows = list(csv.DictReader([lines[1].removeprefix("# "), *lines[2:]]))
    counters = {row["name"]: int(row["total"]) for row in rows if row["type"] == "counter"}
    summaries = {row["name"]: int(row["count"]) for row in rows if row["type"] == "summary"}
    requests = {
        match.group(1): value
        for name, value in counters.items()
        if (match := re.fullmatch(r"server[.]dispatch[.]([^.]+)[.]requests", name))
    }
    direct = {
        match.group(1): value
        for name, value in counters.items()
        if (match := re.fullmatch(r"server[.]response[.]([^.]+)[.]direct_frames", name))
    }
    trials = [
        json.loads(line)
        for line in (raw / "receipts/trial-order.jsonl").read_text().splitlines()
    ]
    assert len(trials) == 1
    trial = trials[0]
    assert trial["arm"] == "vb" and trial["workload"] == "metadata" and trial["rep"] == 1
    snapshot_ns = int(re.fullmatch(
        r"# vbaurfs metrics snapshot unix_ns=(\d+)", lines[0]
    ).group(1))
    assert snapshot_ns > trial["end_epoch_ns"] > trial["start_epoch_ns"]
    assert set(direct) == set(requests) and len(requests) == 14
    queued = counters["server.response.enqueued"]
    assert sum(requests.values()) == counters["server.scheduler.batch_enqueued"]
    assert sum(requests.values()) == sum(direct.values()) + queued
    assert sum(direct.values()) == summaries["server.response.direct_send_ns"]
    assert requests["GetAttr"] - direct["GetAttr"] == queued
    assert all(requests[op] == direct[op] for op in requests if op != "GetAttr")
    metadata = json.loads((raw / "receipts/metadata/vb-r1.json").read_text())
    assert metadata["status"] == "ok" and metadata["payloads_verified"] == 2000
    assert metadata["files"] == 2000 and metadata["directories"] == 40
    assert {row["workload"] for row in metadata["workloads"]} == {
        "mkdir", "create_write_close", "stat", "open_read_close", "chmod",
        "rename", "readdir", "unlink", "rmdir",
    }
    assert all(row["operations_per_second"] > 0 for row in metadata["workloads"])
    assert (raw / "cleanup-final.txt").read_text() == "cleanup_complete label=direct01-engage\n"
    server_hash_line = (raw / "runtime/server-hashes.txt").read_text().strip()
    server_sha256, server_path = server_hash_line.split(maxsplit=1)
    assert re.fullmatch(r"[0-9a-f]{64}", server_sha256)
    assert (raw / "runtime/config.txt").read_text().splitlines()[1:4] == [
        "label=direct01-engage", "mode=metadata-probe", "metrics=1",
    ]
    summary = {
        "schema": 1,
        "scope": "mounted metadata workload execution, not a throughput comparison",
        "metrics_sha256": hashlib.sha256(metrics_bytes).hexdigest(),
        "server_binary_sha256": server_sha256,
        "server_binary_path": server_path,
        "snapshot_unix_ns": snapshot_ns,
        "trial_end_epoch_ns": trial["end_epoch_ns"],
        "snapshot_after_trial_ns": snapshot_ns - trial["end_epoch_ns"],
        "operation_types": len(requests),
        "requests": sum(requests.values()),
        "direct_frames": sum(direct.values()),
        "queued_responses": queued,
        "non_GetAttr_operations_fully_direct": True,
        "GetAttr": {
            "requests": requests["GetAttr"],
            "direct_frames": direct["GetAttr"],
            "queued_responses": queued,
        },
        "metadata_status": metadata["status"],
        "payloads_verified": metadata["payloads_verified"],
        "metric_copy_resolution": (
            "The first preservation copy left server-metrics.unavailable before the "
            "server's exit snapshot existed. The cleanup path retried after waiting "
            "for the server; the independent server-side stream is byte-identical."
        ),
    }
    (root / "analysis.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
