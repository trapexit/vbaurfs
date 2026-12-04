#!/usr/bin/env python3
"""Validate and summarize the two completed serialized C2 snapshots."""
import csv
import pathlib
import sys

EXPECTED = 65536


def final_metrics(path):
    rows = {}
    with path.open(newline="") as stream:
        for row in csv.reader(line for line in stream if not line.startswith("#")):
            if row and row[0] == "counter":
                rows[row[1]] = (int(row[3]), int(row[3]), int(row[3]), int(row[3]))
            elif row and row[0] == "summary":
                rows[row[1]] = tuple(map(int, row[2:6]))
    return rows


def require(condition, message):
    if not condition:
        raise SystemExit(f"FAIL: {message}")


def count(rows, name):
    return rows.get(name, (0, 0, 0, 0))[0]


def mean_ns(rows, name):
    values = rows[name]
    return values[1] / values[0]


def csv_row(arm, group, name, values):
    count, total, minimum, maximum = values
    if name in ("transport.send.direct", "transport.send.direct_deferred"):
        return [arm, group, name, str(count), "count", "", "", ""]
    if name in ("transport.sender.batch_size", "transport.outbox.size"):
        return [arm, group, name, str(count), "requests_or_items",
                f"{total/count:.6f}", str(minimum), str(maximum)]
    return [arm, group, name, str(count), "us", f"{total/count/1000:.6f}",
            f"{minimum/1000:.6f}", f"{maximum/1000:.6f}"]


def derived_row(arm, group, name, value_ns, definition):
    return [arm, group, name, f"{value_ns/1000:.6f}", definition]


root = pathlib.Path(sys.argv[1]).resolve()
c1_root = pathlib.Path(sys.argv[2]).resolve()
arms = [root / name for name in ("c2-01", "c2-02")]
summary_names = [
    "transport.outbox.enqueue_to_send_ns",
    "transport.outbox.size",
    "transport.sender.batch_size",
    "transport.sender.send_ns",
    "transport.send.direct",
    "transport.send.direct_deferred",
    "transport.response.read_to_publish_ns",
    "transport.request.publish_to_resume_ns",
    "transport.request.BenchmarkSink.latency_ns",
    "client.rpc.BenchmarkSink.latency_ns",
    "transport.request.BenchmarkSource.latency_ns",
    "client.rpc.BenchmarkSource.latency_ns",
]
server_names = [
    "server.frontend.read_to_submit_ns",
    "server.work.enqueue_to_dequeue_ns",
    "server.response.enqueue_to_dequeue_ns",
    "server.dispatch.BenchmarkSink.latency_ns",
    "server.request.BenchmarkSink.worker_ns",
    "server.dispatch.BenchmarkSource.latency_ns",
    "server.request.BenchmarkSource.worker_ns",
]
summary = []
derived = []
loaded = {}
for arm in arms:
    require(arm.is_dir(), f"missing {arm}")
    require((root / f"run-{arm.name}.rc").read_text().strip() == "driver_rc=0",
            f"{arm.name} driver failed")
    loaded[arm.name] = {
        group: final_metrics(arm / filename)
        for group, filename in (("upload", "client-upload-metrics.csv"),
                                ("download", "client-download-metrics.csv"),
                                ("server", "server-metrics.csv"))
    }
    up = loaded[arm.name]["upload"]
    down = loaded[arm.name]["download"]
    server = loaded[arm.name]["server"]
    require(count(up, "client.rpc.BenchmarkSink.requests") == EXPECTED,
            f"{arm.name}: sink request count")
    require(count(up, "client.rpc.BenchmarkSink.latency_ns") == EXPECTED,
            f"{arm.name}: sink completion count")
    require(count(down, "client.rpc.BenchmarkSource.requests") == EXPECTED,
            f"{arm.name}: source request count")
    require(count(down, "client.rpc.BenchmarkSource.latency_ns") == EXPECTED,
            f"{arm.name}: source completion count")
    require(count(server, "server.dispatch.BenchmarkSink.requests") == EXPECTED and
            count(server, "server.dispatch.BenchmarkSource.requests") == EXPECTED,
            f"{arm.name}: server operation counts")
    batch = up["transport.sender.batch_size"]
    require(batch[0] == EXPECTED and batch[1] == EXPECTED and
            batch[2] == 1 and batch[3] == 1,
            f"{arm.name}: queued sender batches are not all one message")
    depth = up["transport.outbox.size"]
    require(depth[0] == EXPECTED and depth[1] == EXPECTED and
            depth[2] == 1 and depth[3] == 1,
            f"{arm.name}: outbox depth is not identically one")
    require(count(up, "transport.outbox.enqueue_to_send_ns") == EXPECTED,
            f"{arm.name}: C2 observations do not match successful sink send batches")
    require(count(up, "transport.outbox.enqueue_to_send_ns") == batch[0],
            f"{arm.name}: C2/batch count mismatch")
    require(count(up, "transport.sender.send_ns") == EXPECTED,
            f"{arm.name}: send instrumentation count mismatch")
    require(count(down, "transport.outbox.enqueue_to_send_ns") == 0 and
            count(down, "transport.sender.batch_size") == 0,
            f"{arm.name}: direct download unexpectedly engaged sender queue")
    require(count(down, "transport.send.direct") >= EXPECTED,
            f"{arm.name}: direct download sender path not proven")
    for group, rows in loaded[arm.name].items():
        names = server_names if group == "server" else summary_names
        for name in names:
            if name in rows:
                summary.append(csv_row(arm.name, group, name, rows[name]))
    for group, op in (("upload", "BenchmarkSink"), ("download", "BenchmarkSource")):
        rows = loaded[arm.name][group]
        rpc = mean_ns(rows, f"client.rpc.{op}.latency_ns")
        request = mean_ns(rows, f"transport.request.{op}.latency_ns")
        derived.append(derived_row(
            arm.name, group, "client.rpc_identity_residual", rpc - request,
            "client.rpc mean - transport.request mean; exact whole-caller mean identity"))
        derived.append(derived_row(
            arm.name, group, "response.read_to_publish", mean_ns(
                rows, "transport.response.read_to_publish_ns"),
            "nested inside transport.request; never added to transport.request"))
    for name in ("server.frontend.read_to_submit_ns",
                 "server.work.enqueue_to_dequeue_ns"):
        derived.append(derived_row(
            arm.name, "server", name + ".combined_mean", mean_ns(server, name),
            "C2 group mean across 131074 items (65536 sink + 65536 source + 2 other)"))
    derived.append(derived_row(
        arm.name, "server", "frontend_plus_work_disjoint",
        mean_ns(server, "server.frontend.read_to_submit_ns") +
        mean_ns(server, "server.work.enqueue_to_dequeue_ns"),
        "C2 only: frontend capture precedes submit_batch and WorkItem enqueue stamp"))

# Retain the conservative handling of old C1's overlapping frontend/work timing.
for arm in sorted(c1_root.glob("c1-*")):
    if not arm.is_dir():
        continue
    server = final_metrics(arm / "server-metrics.csv")
    frontend = mean_ns(server, "server.frontend.read_to_submit_ns")
    work = mean_ns(server, "server.work.enqueue_to_dequeue_ns")
    derived.append(derived_row(arm.name, "server", "frontend_work_safe_lower",
                               max(frontend, work),
                               "C1 conservative max(frontend,work); submit/work overlap not separated"))
    derived.append(derived_row(arm.name, "server", "frontend_work_naive_upper_only",
                               frontend + work,
                               "C1 naive sum; upper-only arithmetic, not a disjoint interval"))

with (root / "summary-c2.csv").open("w", newline="") as stream:
    writer = csv.writer(stream)
    writer.writerow(["arm", "group", "metric", "count", "unit", "mean", "min", "max"])
    writer.writerows(summary)
with (root / "derived-attribution.csv").open("w", newline="") as stream:
    writer = csv.writer(stream)
    writer.writerow(["arm", "group", "quantity", "mean_us", "definition"])
    writer.writerows(derived)
for row in derived:
    print(",".join(row))
print("PASS: two C2 runs, request counts, one-message batches/depth, sink C2/send parity, direct-download zero C2")
