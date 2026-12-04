#!/usr/bin/env python3
"""Summarize only completed final metric snapshots from the matched arms."""
import csv
import pathlib
import sys


def final_metrics(path):
    rows = {}
    with path.open(newline="") as stream:
        for row in csv.reader(line for line in stream if not line.startswith("#")):
            if row and row[0] == "counter":
                rows[row[1]] = (int(row[3]),)
            elif row and row[0] == "summary":
                # Merge repeated process-lifetime snapshots, retaining each
                # metric's latest row. Never add periodic counts or durations.
                rows[row[1]] = tuple(map(int, row[2:6]))
    return rows


server_metrics = [
    "server.frontend.read_to_submit_ns",
    "server.work.enqueue_to_dequeue_ns",
    "server.response.enqueue_to_dequeue_ns",
    "server.dispatch.BenchmarkSink.latency_ns",
    "server.request.BenchmarkSink.worker_ns",
    "server.dispatch.BenchmarkSource.latency_ns",
    "server.request.BenchmarkSource.worker_ns",
]
client_metrics = [
    "transport.response.read_to_publish_ns",
    "transport.request.publish_to_resume_ns",
    "transport.request.BenchmarkSink.latency_ns",
    "client.rpc.BenchmarkSink.latency_ns",
    "transport.request.BenchmarkSource.latency_ns",
    "client.rpc.BenchmarkSource.latency_ns",
]

for arm in sorted(pathlib.Path(sys.argv[1]).iterdir()):
    if not arm.is_dir():
        continue
    print(f"\nARM {arm.name}")
    for group, names, filename in (
        ("server", server_metrics, "server-metrics.csv"),
        ("client-upload", client_metrics, "client-upload-metrics.csv"),
        ("client-download", client_metrics, "client-download-metrics.csv"),
    ):
        print(group)
        rows = final_metrics(arm / filename)
        if arm.name.startswith("c1-"):
            new_names = server_metrics[:3] if group == "server" else client_metrics[:2]
            missing = [name for name in new_names if name not in rows or rows[name][0] == 0]
            if missing:
                raise SystemExit(f"FAIL: {arm.name}/{group}: missing C1 observations: {missing}")
        print("metric,count,mean_us,min_us,max_us")
        for name in names:
            if name not in rows:
                print(f"{name},absent,,,")
                continue
            count, total, minimum, maximum = rows[name]
            print(f"{name},{count},{total/count/1000:.3f},{minimum/1000:.3f},{maximum/1000:.3f}")
        for op in ("BenchmarkSink", "BenchmarkSource"):
            if not (group == "client-upload" and op == "BenchmarkSink"
                    or group == "client-download" and op == "BenchmarkSource"):
                continue
            if group == "server":
                count = rows[f"server.dispatch.{op}.requests"][0]
                completed = rows[f"server.dispatch.{op}.latency_ns"][0]
            else:
                count = rows[f"client.rpc.{op}.requests"][0]
                completed = rows[f"client.rpc.{op}.latency_ns"][0]
            if count != 65536 or completed != count:
                raise SystemExit(
                    f"FAIL: {arm.name}/{group}/{op}: "
                    f"request counter {count}, completed-latency count {completed}")
