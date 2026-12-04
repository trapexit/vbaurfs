#!/usr/bin/env python3
"""Validate and summarize the five-pair QD32 server-binary experiment."""
import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import median

BASE_SHA = "7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff"
CAND_SHA = "ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979"
CLIENT_SHA = "3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749"


def finite(value, label):
    number = float(value)
    assert math.isfinite(number) and number > 0, (label, value)
    return number


def load_trial(root, variant):
    config = {}
    for line in (root / "runtime/config.txt").read_text().splitlines():
        key, value = line.split("=", 1)
        config[key] = value
    assert config["mode"] == "qd32" and config["metrics"] == "0", config
    assert config["client_extra"] == "", config
    server_line = (root / "runtime/server-hashes.txt").read_text().strip()
    server_sha = server_line.split()[0]
    expected_sha = BASE_SHA if variant == "base" else CAND_SHA
    assert server_sha == expected_sha, (root, server_line, expected_sha)
    client_sha = (root / "runtime/client-hashes.txt").read_text().splitlines()[0].split()[0]
    assert client_sha == CLIENT_SHA, (root, client_sha)
    pair = root.name.removeprefix("pair-").split("-")[0]
    label = f"wake1-p{pair}-{variant}"
    assert config["label"] == label, (config, label)
    assert f"cleanup_complete label={label}" in (root / "runtime/cleanup.txt").read_text(), root
    matches = list((root / "receipts/fio").glob("randread-4k-qd32-vb-r1.json"))
    assert len(matches) == 1, (root, matches)
    path = matches[0]
    raw = path.read_bytes()
    document = json.loads(raw)
    assert len(document["jobs"]) == 1, path
    job = document["jobs"][0]
    options = job["job options"]
    for key, value in {"rw": "randread", "bs": "4k", "size": "67108864",
                       "direct": "1", "iodepth": "32", "number_ios": "10000"}.items():
        assert options[key] == value, (path, key, options[key], value)
    assert options["ioengine"].endswith("/fio-libaio.so"), (path, options["ioengine"])
    read = job["read"]
    checks = {
        "zero_job_error": job["error"] == 0,
        "one_ten_thousand_reads": read["io_bytes"] == 40960000 and read["total_ios"] == 10000,
        "no_short_or_drop": read["short_ios"] == read["drop_ios"] == 0,
        "ten_thousand_completion_samples": read["clat_ns"]["N"] == 10000,
        "no_writes": job["write"]["io_bytes"] == 0,
    }
    assert all(checks.values()), (path, checks)
    record = {
        "case": root.name,
        "variant": variant,
        "server_sha256": server_sha,
        "client_sha256": client_sha,
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "iops": finite(read["iops"], path),
        "mean_clat_us": finite(read["clat_ns"]["mean"], path) / 1000,
        "p95_clat_us": finite(read["clat_ns"]["percentile"]["95.000000"], path) / 1000,
        "checks": checks,
    }
    (root / "validation.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return record


def summary(values):
    return {"median": median(values), "minimum": min(values), "maximum": max(values)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    orders = [json.loads(line) for line in (args.root / "order.jsonl").read_text().splitlines() if line]
    assert len(orders) == 10, len(orders)
    assert {(row["pair"], row["variant"]) for row in orders} == {
        (pair, variant) for pair in range(1, 6) for variant in ("base", "cand")}, orders
    trials = {}
    for order in orders:
        root = args.root / f"pair-{order['pair']}-{order['variant']}"
        record = load_trial(root, order["variant"])
        record["pair"] = order["pair"]
        trials[(order["pair"], order["variant"])] = record
    pairs = []
    for pair in range(1, 6):
        base = trials[(pair, "base")]
        cand = trials[(pair, "cand")]
        pairs.append({
            "pair": pair, "base": base, "cand": cand,
            "iops_ratio": cand["iops"] / base["iops"],
            "mean_clat_ratio": cand["mean_clat_us"] / base["mean_clat_us"],
            "p95_clat_ratio": cand["p95_clat_us"] / base["p95_clat_us"],
        })
    aggregates = {metric: summary([pair[metric] for pair in pairs])
                  for metric in ("iops_ratio", "mean_clat_ratio", "p95_clat_ratio")}
    lines = [
        "| Pair | Base IOPS | Candidate IOPS | IOPS cand/base | Base mean clat us | Candidate mean clat us | Mean cand/base | Base p95 clat us | Candidate p95 clat us | P95 cand/base |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for pair in pairs:
        b, c = pair["base"], pair["cand"]
        lines.append(f"| {pair['pair']} | {b['iops']:.3f} | {c['iops']:.3f} | {pair['iops_ratio']:.4f} | {b['mean_clat_us']:.3f} | {c['mean_clat_us']:.3f} | {pair['mean_clat_ratio']:.4f} | {b['p95_clat_us']:.3f} | {c['p95_clat_us']:.3f} | {pair['p95_clat_ratio']:.4f} |")
    lines.extend([
        "",
        f"Median paired ratios over five pairs: IOPS {aggregates['iops_ratio']['median']:.4f}, mean clat {aggregates['mean_clat_ratio']['median']:.4f}, p95 clat {aggregates['p95_clat_ratio']['median']:.4f}.",
        "Values below 1.0 favor the candidate for latency; values above 1.0 favor it for IOPS. Ratios compare the two members of each chronological pair. They are not comparisons to unrelated repetitions or to SSHFS.",
        "PASS: ten validated QD32 trials, 10,000 reads and 10,000 completion samples per trial, metrics disabled, one alternating five-pair comparison.",
    ])
    result = {"schema": 1, "workload": "randread-4k-qd32", "basis": "FIO clat_ns",
              "orders": orders, "pairs": pairs, "aggregate": aggregates, "rendered": lines}
    (args.root / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    (args.root / "comparison.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
