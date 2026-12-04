#!/usr/bin/env python3
"""Validate receipt-indexed FAllocate control runs and summarize complete wall time."""

import argparse
import csv
import json
import pathlib
import statistics

MIB = 1024 * 1024


def metrics(path, names):
    found = {name: [] for name in names}
    timestamp = None
    with path.open() as stream:
        for line in stream:
            if line.startswith("# vbaurfs metrics snapshot unix_ns="):
                timestamp = int(line.rsplit("=", 1)[1])
                continue
            if line.startswith("#"):
                continue
            fields = next(csv.reader([line]))
            if len(fields) < 6 or fields[0] == "type" or fields[1] not in found:
                continue
            kind, name, count, total, minimum, maximum = fields[:6]
            found[name].append({
                "timestamp_ns": timestamp,
                "kind": kind,
                # A counter's third field is always 1; its fourth is cumulative.
                # A summary's third field is its observation count.
                "count": int(total) if kind == "counter" else int(count),
                "total": int(total),
                "minimum": int(minimum),
                "maximum": int(maximum),
            })
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("raw", type=pathlib.Path)
    parser.add_argument("output", type=pathlib.Path)
    args = parser.parse_args()
    raw = args.raw.resolve()
    receipts = raw / "receipts"
    fiobar = receipts / "fio"
    temporary = sorted(str(p.relative_to(raw)) for p in fiobar.rglob("*.tmp"))
    assert not temporary, f"incomplete FIO outputs: {temporary}"

    trials = []
    for line_number, line in enumerate((receipts / "trial-order.jsonl").read_text().splitlines(), 1):
        row = json.loads(line)
        output = fiobar / pathlib.Path(row["output"]).name
        assert output.is_file() and output.suffix == ".json", (line_number, output)
        arm = row["arm"]
        assert arm.endswith(("-keep", "-none")), arm
        target, variant = arm.rsplit("-", 1)
        assert target in {"vb", "ssh377x4"} and isinstance(row["rep"], int) and 1 <= row["rep"] <= 5
        assert row["workload"] == "multi-write-1m-x4"
        start = int(row["start_epoch_ns"])
        end = int(row["end_epoch_ns"])
        assert start < end
        data = json.loads(output.read_text())
        jobs = data["jobs"]
        assert len(jobs) == 4
        expected_prefix = f"{arm}-fallocate-ab-r{row['rep']}.$jobnum.bin"
        for job in jobs:
            options = job["job options"]
            assert options["filename_format"] == expected_prefix
            assert options["directory"].endswith(f"/{target}/work")
            if variant == "none":
                assert options.get("fallocate") == "none"
            else:
                # This is fio's default allocation flavor, NOT keep_size.
                assert options.get("fallocate") is None
            assert job["error"] == 0
            assert job["write"]["short_ios"] == 0
            assert job["write"]["drop_ios"] == 0
            assert job["write"]["total_ios"] == 512
            assert job["write"]["io_bytes"] == 512 * MIB
        actual_bytes = sum(job["write"]["io_bytes"] for job in jobs)
        assert actual_bytes == 2 * 1024 * MIB
        trials.append({
            "arm": arm,
            "target": target,
            "variant": variant,
            "rep": row["rep"],
            "start_ns": start,
            "end_ns": end,
            "wall_ns": end - start,
            "source": str(output.relative_to(raw)),
            "bytes": actual_bytes,
        })

    assert sum(t["target"] == "vb" for t in trials) in {10, 20}
    targets = {"vb"}
    if any(t["target"] == "ssh377x4" for t in trials):
        targets.add("ssh377x4")
    assert len(trials) == 10 * len(targets)
    indexed = {t["source"] for t in trials}
    actual_json = {str(p.relative_to(raw)) for p in fiobar.glob("*.json")}
    assert indexed == actual_json, (indexed - actual_json, actual_json - indexed)
    for target in sorted(targets):
        previous_end = 0
        for rep in range(1, 6):
            group = sorted((t for t in trials if t["target"] == target and t["rep"] == rep), key=lambda t: t["start_ns"])
            expected_order = ["keep", "none"] if rep % 2 else ["none", "keep"]
            assert [t["variant"] for t in group] == expected_order
            for trial in group:
                assert trial["start_ns"] >= previous_end
                previous_end = trial["end_ns"]

    names = {
        "server.dispatch.FAllocate.requests",
        "server.request.FAllocate.worker_ns",
    }
    server = metrics(raw / "server-metrics.csv", names)
    client = metrics(raw / "runtime/client-vb-metrics.csv", {"client.rpc.FAllocate.requests"})
    for name, rows in {**server, **client}.items():
        assert rows, name
    request_count = server["server.dispatch.FAllocate.requests"][-1]["count"]
    client_count = client["client.rpc.FAllocate.requests"][-1]["count"]
    # SSHFS has its own server, not these vbaurfs RPC metrics.
    expected_requests = 4 * 5
    assert request_count == client_count == expected_requests, (request_count, client_count, expected_requests)
    assert server["server.request.FAllocate.worker_ns"][-1]["count"] == expected_requests

    summary = []
    for target in sorted(targets):
        variants = {}
        for variant in ("keep", "none"):
            values = sorted(t["wall_ns"] for t in trials if t["target"] == target and t["variant"] == variant)
            assert len(values) == 5
            variants[variant] = {
                "wall_ns": values,
                "median_ns": int(statistics.median(values)),
                "mean_ns": int(statistics.mean(values)),
                "minimum_ns": values[0],
                "maximum_ns": values[-1],
            }
        pairs = []
        for rep in range(1, 6):
            keep = next(t for t in trials if t["target"] == target and t["variant"] == "keep" and t["rep"] == rep)
            none = next(t for t in trials if t["target"] == target and t["variant"] == "none" and t["rep"] == rep)
            pairs.append({"rep": rep, "difference_ns": keep["wall_ns"] - none["wall_ns"], "ratio_keep_over_none": keep["wall_ns"] / none["wall_ns"]})
        variants["paired_repetitions"] = pairs
        summary.append({"target": target, **variants})

    result = {
        "scope": "Complete command wall time from trial-order; all timings come from this non-trace control.",
        "keep_semantics": "Unflagged fio default fallocate flavor (job option null), not keep_size. None is an explicit diagnostic counterfactual, not a proposed production behavior change.",
        "cross_backend_caution": "Removing fallocate does not make block allocation free; subsequent writes and close semantics differ. Do not infer an ISO/scoring improvement from a no-allocation control.",
        "validated": {"trials": len(trials), "jobs": 4 * len(trials), "bytes_per_trial": 2 * 1024 * MIB, "temporary_outputs": temporary, "fallocate_requests": request_count},
        "server_fallocate_worker_last_ns": {
            "observations": server["server.request.FAllocate.worker_ns"][-1]["count"],
            "total": server["server.request.FAllocate.worker_ns"][-1]["total"],
            "minimum": server["server.request.FAllocate.worker_ns"][-1]["minimum"],
            "maximum": server["server.request.FAllocate.worker_ns"][-1]["maximum"],
        },
        "summary": summary,
    }
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
