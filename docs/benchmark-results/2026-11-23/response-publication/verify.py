#!/usr/bin/env python3
"""Offline validation and deterministic rendering for this frozen study.

The default action validates analysis.json and README.md. Generation flags are
explicit because this script normally treats every artifact as immutable input.
"""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import tarfile

ROOT = Path(__file__).resolve().parent
ARMS = ("vb", "ssh377", "ssh377x4", "ssh377-uncached")
RUNS = (
    ("baseline-20261123T084059-1034", "First baseline"),
    ("server-candidate-20261123T085115-2447", "Response-publication candidate"),
    ("server-control-20261123T085138-24821", "Immediate control"),
)
METRIC_RUN = "append-metrics-20261123T084308-8979"
EXPECTED_ERRORS = []


def require(condition, message):
    if not condition:
        raise ValueError(message)
    return condition


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fields(path):
    return dict(item.split("=", 1) for item in path.read_text().split())


def parse_probe(path, kind):
    text = path.read_text()
    values = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    require("PASS mode=" + kind in text.splitlines(), "missing probe success line")
    for key in ("first_eight_max_ms", "all_response_max_ms"):
        require(key in values and math.isfinite(float(values[key])), "missing probe timing")
    return {key: round(float(values[key]), 3) for key in ("first_eight_max_ms", "all_response_max_ms")}


def check_publication_kind(kind, timing):
    if kind == "early":
        require(timing["first_eight_max_ms"] < 75.0, "early responses did not precede delay")
    else:
        require(timing["first_eight_max_ms"] >= 75.0, "late control did not wait for delay")
    require(timing["all_response_max_ms"] >= timing["first_eight_max_ms"], "inverted probe timings")


def checked_probe(path, kind):
    timing = parse_probe(path, kind)
    check_publication_kind(kind, timing)
    return timing


def content_sha(byte_count):
    return hashlib.sha256(b"Z" * byte_count).hexdigest()


def check_digest(expected, actual, byte_count):
    require(expected == actual, "application content SHA-256 mismatch")
    require(actual == content_sha(byte_count), "application bytes are not the generated Z sequence")


def first_hash(path):
    row = path.read_text().splitlines()[0].split()
    require(len(row) >= 2, "malformed identity row")
    return row[0]


def check_binary(role, expected_sha):
    target = ROOT / "binaries" / role
    require(target.is_file() and not target.is_symlink(), "missing measured executable: " + role)
    require(sha256(target) == expected_sha, "measured executable mismatch: " + role)


def summarize():
    runs = []
    client_hashes = set()
    for name, label in RUNS:
        directory = ROOT / "receipts" / "append" / name
        config = fields(directory / "config.txt")
        expectation = fields(directory / "content-expectation.txt")
        iterations = int(config["iterations"])
        blocks = int(config["block_bytes"])
        require(int(config["reps"]) == 3, "unexpected case repetition count")
        require(config["metrics"] == "0", "instrumented case included in clean timing")
        require(int(expectation["expected_bytes"]) == blocks * iterations, "case byte-count mismatch")
        client_hash = first_hash(directory / "client-input-hashes.txt")
        client_hashes.add(client_hash)
        expected_server = "vbaurfs-server-early-publication" if name.startswith("server-candidate") else "vbaurfs-server-control"
        check_binary(expected_server, first_hash(directory / "server-input-hashes.txt"))
        rows = [json.loads(s) for s in (directory / "trials.jsonl").read_text().splitlines() if s]
        require(len(rows) == 12, "case does not have twelve measurements")
        require(all(r.get("status") == "passed" for r in rows), "failed application trial")
        arm_output = {}
        for arm in ARMS:
            selected = [r for r in rows if r["arm"] == arm]
            require([r["rep"] for r in selected] == [1, 2, 3], "case/repetition mismatch: " + arm)
            samples = []
            for r in selected:
                check_digest(expectation["expected_sha256"], r["content_sha256"], int(expectation["expected_bytes"]))
                text = (directory / ("append-%s-r%d.out" % (arm, r["rep"]))).read_text()
                tokens = text.split()
                require(tokens[0] == "RESULT", "invalid microprobe result")
                out = dict(part.split("=", 1) for part in tokens[1:])
                require(out["mode"] == "append", "wrong microprobe operation")
                require(int(out["block_bytes"]) == blocks and int(out["write_calls"]) == iterations, "write geometry mismatch")
                require(int(out["operation_bytes"]) == blocks * iterations and int(out["final_bytes"]) == blocks * iterations, "operation byte mismatch")
                duration = r["end_ns"] - r["start_ns"]
                require(duration > 0 and int(out["operation_ns"]) > 0, "nonpositive measured interval")
                assertion = (directory / ("append-%s-r%d.err" % (arm, r["rep"]))).read_bytes()
                require(assertion == b"", "application stderr was not empty")
                samples.append({
                    "rep": r["rep"],
                    "wrapper_mib_s": round(blocks * iterations / duration * 1e9 / 1048576, 6),
                    "operation_mib_s": round(blocks * iterations / int(out["operation_ns"]) * 1e9 / 1048576, 6),
                })
            arm_output[arm] = {
                "samples": samples,
                "median_wrapper_mib_s": round(statistics.median(x["wrapper_mib_s"] for x in samples), 6),
                "median_operation_mib_s": round(statistics.median(x["operation_mib_s"] for x in samples), 6),
                "wrapper_range_mib_s": [min(x["wrapper_mib_s"] for x in samples), max(x["wrapper_mib_s"] for x in samples)],
                "operation_range_mib_s": [min(x["operation_mib_s"] for x in samples), max(x["operation_mib_s"] for x in samples)],
            }
        runs.append({
            "name": name,
            "label": label,
            "block_bytes": blocks,
            "iterations": iterations,
            "bytes_per_trial": blocks * iterations,
            "arm_count": 4,
            "repetitions_per_arm": 3,
            "arms": arm_output,
        })
    require(len(client_hashes) == 1, "append cases used different clients")
    client_sha = next(iter(client_hashes))
    check_binary("vbaurfs-client-frozen", client_sha)
    setup_attempts = sorted(path for path in (ROOT / "receipts" / "setup-attempts").iterdir() if path.is_dir())
    require(len(setup_attempts) == 2, "unexpected original setup-attempt directory count")
    for file in setup_attempts:
        require(not (file / "trials.jsonl").exists(), "setup-only directory contains a measured trial")
    metric_dir = ROOT / "receipts" / "append" / METRIC_RUN
    metric_config = fields(metric_dir / "config.txt")
    require(metric_config["metrics"] == "1" and metric_config["reps"] == "1", "unexpected metrics-run posture")
    check_binary("vbaurfs-client-frozen", first_hash(metric_dir / "client-input-hashes.txt"))
    check_binary("vbaurfs-server-control", first_hash(metric_dir / "server-input-hashes.txt"))
    metrics = {}
    counters = {}
    for kind in ("client", "server"):
        for row in csv.reader((metric_dir / (kind + "-metrics.csv")).open()):
            if len(row) < 6:
                continue
            if row[1] in ("server.dispatch.WriteFH.latency_ns", "server.request.WriteFH.worker_ns", "client.rpc.WriteFH.latency_ns", "server.dispatch.GetAttr.latency_ns", "client.rpc.GetAttr.latency_ns"):
                metrics[row[1]] = {"count": int(row[2]), "sum_ns": int(row[3]), "mean_us": round(int(row[3]) / int(row[2]) / 1000, 3)}
            if row[1] in ("client.rpc.WriteFH.requests", "client.rpc.GetAttr.requests"):
                counters[row[1]] = int(row[3])
    require(counters["client.rpc.WriteFH.requests"] == int(metric_config["iterations"]) + 128, "unexpected append RPC count")
    publication = {}
    for kind in ("late", "early"):
        timing = checked_probe(ROOT / "receipts" / "publication" / (kind + "-probe.log"), kind)
        require(timing["all_response_max_ms"] > 150.0, "probe did not observe the injected delay")
        publication[kind] = timing
        expected_binary = "vbaurfs-server-probe-" + kind
        check_binary(expected_binary, first_hash(ROOT / "receipts" / "publication" / (kind + "-binary.txt")))
        build_log = (ROOT / "build-logs" / ("probe-" + kind + ".log")).read_text()
        flag = "1" if kind == "early" else "0"
        require("-DVBAURFS_EARLY_PUBLISH=" + flag in build_log, "probe flag mismatch")
        require("-DVBAURFS_EARLY_PUBLISH_TEST_DELAY_NS=150000000" in build_log, "missing artificial delay flag")
    candidate_build = (ROOT / "build-logs" / "server-candidate.log").read_text()
    require("-DVBAURFS_EARLY_PUBLISH=1" in candidate_build, "candidate flag missing")
    require("VBAURFS_EARLY_PUBLISH_TEST_DELAY_NS" not in candidate_build, "delay accidentally enabled in timed candidate")
    probe = (ROOT / "receipts" / "publication" / "response-publication-probe.py").read_text()
    require("PROTOCOL_VERSION = 15" in probe and "BENCHMARK_SINK = 44" in probe, "wire protocol mismatch")
    require("REQUEST_IDS = tuple(range(1, 17))" in probe, "unexpected raw request count")
    archive = ROOT / "source" / "current-source.tar.gz"
    with tarfile.open(archive, "r:gz") as tf:
        source_names = set(tf.getnames())
        require("src/client.cpp" in source_names and "src/server.cpp" in source_names, "source archive incomplete")
        require(all(not n.startswith("/") and ".." not in Path(n).parts for n in source_names), "unsafe source archive path")
        base_client_sha = hashlib.sha256(tf.extractfile("src/client.cpp").read()).hexdigest()
        base_server_sha = hashlib.sha256(tf.extractfile("src/server.cpp").read()).hexdigest()
    for path in ROOT.rglob("*"):
        require(not path.is_symlink(), "symlink in evidence bundle")
        if path.is_file() and path.name != "SHA256SUMS":
            require("token" not in path.name.lower(), "credential-like file admitted: " + str(path))
    cleanup = (ROOT / "receipts" / "lab-cleanup.log").read_text()
    for host in ("iml39.nyp-lab.ms.com", "iml310.nyp-lab.ms.com"):
        require(host + " scoped_processes=0 scoped_mounts=0 live_tokens=0" in cleanup, "missing host cleanup proof")
    require("recorded_listening_endpoints=0" in cleanup, "missing endpoint cleanup proof")
    candidate_median = runs[1]["arms"]["vb"]["median_operation_mib_s"]
    control_median = runs[2]["arms"]["vb"]["median_operation_mib_s"]
    return {
        "schema": 1,
        "study": "2026-11-23 append and bounded response-publication study",
        "runs": runs,
        "clean_application_trials": sum(r["arm_count"] * r["repetitions_per_arm"] for r in runs),
        "candidate_control_operation_median_ratio": round(candidate_median / control_median, 6),
        "separate_metrics_run": {"name": METRIC_RUN, "iterations": int(metric_config["iterations"]), "block_bytes": int(metric_config["block_bytes"]), "metrics": metrics, "rpc_counts": counters},
        "publication": publication,
        "provenance": {
            "setup_attempt_count": len(setup_attempts),
            "frozen_client_sha256": client_sha,
            "source_archive_sha256": sha256(archive),
            "source_client_cpp_sha256": base_client_sha,
            "source_server_cpp_sha256": base_server_sha,
            "candidate_server_cpp_sha256": sha256(ROOT / "source" / "server-early-publication.cpp"),
            "append_driver_sha256": sha256(ROOT / "receipts" / "publication" / "run-append-probe.sh"),
        },
    }


def render(s):
    lines = [
        "# Append latency and bounded response-publication study (2026-11-23)",
        "",
        "## Decision",
        "",
        "This source-bound private experiment measured the remaining serial-append gap and tested one bounded response-publication candidate. **The candidate did not demonstrate an application-level append improvement and was not applied to the repository.** No production source, production default, or earlier user's edit was changed.",
        "",
        "The raw-wire mechanism test did prove its narrow premise: after eight completed responses, publication can precede an intentionally delayed ninth dispatch. That is not proof of a general speedup, a full concurrency-safety review, or a promoted new option. The synthetic delay was not present in the application-timing candidate build.",
        "",
        "## Append measurements",
        "",
        "Each trial created a new file with 16 KiB `O_APPEND` calls, then closed and checked the complete backend file. Each arm has three timed repetitions. The operation column uses the microprobe's append interval; the wrapper column is `trials.jsonl`'s process-wrapper interval. The wrapper includes process startup and the terminal close/sync path. **All rates below are MiB/s, independently calculated from the preserved nanosecond fields.** All 36 clean trials completed successfully; every file's expected size and SHA-256 matched.",
        "",
        "| Case | Bytes per trial | vbaurfs operation | vbaurfs wrapper | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | SSHFS 3.7.7 uncached |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for run in s["runs"]:
        lines.append("| [%s](receipts/append/%s/) | %d | %.3f | %.3f | %.3f | %.3f | %.3f |" % (
            run["label"], run["name"], run["bytes_per_trial"],
            run["arms"]["vb"]["median_operation_mib_s"], run["arms"]["vb"]["median_wrapper_mib_s"],
            run["arms"]["ssh377"]["median_operation_mib_s"], run["arms"]["ssh377x4"]["median_operation_mib_s"],
            run["arms"]["ssh377-uncached"]["median_operation_mib_s"]))
    ratio = s["candidate_control_operation_median_ratio"]
    lines += [
        "",
        "The candidate/control operation-median ratio is **%.6f**, a %.3f%% lower displayed median. There are only three samples per arm and these are chronological treatment/control blocks, not alternating pairs or confidence intervals. This small observed difference is not evidence of harm, and this study does not attribute reference changes to a server-only candidate." % (ratio, (1.0 - ratio) * 100.0),
        "",
        "In the initial baseline, default SSHFS repetition 1 was slower in both its operation interval and its process-wrapper interval than repetitions 2 and 3. No cold or slow sample was removed. The separately named 64 MiB baseline and 32 MiB candidate/control blocks are not pooled or converted into a source-caused trend. The strongest SSHFS operation medians were **%.3f MiB/s** in the initial baseline, **%.3f MiB/s** in the candidate block, and **%.3f MiB/s** in the control block. The reference's variability is retained rather than selecting the best historical number." % (
            max(a["median_operation_mib_s"] for k, a in s["runs"][0]["arms"].items() if k != "vb"),
            max(a["median_operation_mib_s"] for k, a in s["runs"][1]["arms"].items() if k != "vb"),
            max(a["median_operation_mib_s"] for k, a in s["runs"][2]["arms"].items() if k != "vb")),
        "",
        "## Why response batching cannot repair this append path",
        "",
        "A separate metrics-enabled run repeated the same 16 KiB append geometry. Its timing is **excluded** from the clean tables. Metrics were enabled on the vbaurfs client and server, not on the SSHFS arms. The table below reports only measured RPC/queueing costs; it is not a complete CPU profile.",
        "",
        "| Measurement | Requests | Mean latency (microseconds) |",
        "|---|---:|---:|",
    ]
    for name in ("client.rpc.WriteFH.latency_ns", "server.dispatch.WriteFH.latency_ns", "server.request.WriteFH.worker_ns", "client.rpc.GetAttr.latency_ns", "server.dispatch.GetAttr.latency_ns"):
        row = s["separate_metrics_run"]["metrics"][name]
        lines.append("| `%s` | %d | %.3f |" % (name, row["count"], row["mean_us"]))
    lines += [
        "",
        "The metrics run contained **%d `WriteFH` requests** for its 2,048 measured append calls plus a 128-call warmup, rather than an extra attribute exchange per write. The dominant observable behavior is synchronous acknowledgment waiting and transport/FUSE overhead, not the eight-response server batch boundary that this prototype changes. A genuine asynchronous-append design must preserve cooperative append ordering, atomicity, and deferred-error delivery; this response-batch experiment does not attempt to redefine those semantics." % s["separate_metrics_run"]["rpc_counts"]["client.rpc.WriteFH.requests"],
        "",
        "## Response-publication discriminant",
        "",
        "The isolated server patch flushes completed responses through the existing publication path when eight have accumulated. Two otherwise matched artificial-delay builds were compiled with `VBAURFS_EARLY_PUBLISH_TEST_DELAY_NS=150000000`; only publication differed (`0` versus `1`). Servers used `--workers 4`. The Python probe authenticated one v15 TCP connection, sent sixteen fixed-payload `BenchmarkSink` requests in one burst, and verified every request ID, opcode, status, and exact response payload. The table reports elapsed receive times from burst submission.",
        "",
        "| Build | First-eight maximum (ms) | All-response maximum (ms) |",
        "|---|---:|---:|",
        "| Publication off, late control | %.3f | %.3f |" % (s["publication"]["late"]["first_eight_max_ms"], s["publication"]["late"]["all_response_max_ms"]),
        "| Publication on, early publication | %.3f | %.3f |" % (s["publication"]["early"]["first_eight_max_ms"], s["publication"]["early"]["all_response_max_ms"]),
        "",
        "The timing difference shows that the injected ninth-item delay held the first eight responses in the control but not in the early-publication build. It is a positive mechanism control, not a user-workload benchmark. The retained probe recipe rejects an idle server that does not actually exercise the batch-delay boundary. Default/ordinary production compiles do not define the delay macro.",
        "",
        "## Isolation and limitations",
        "",
        "- Private tmpfs exports on iml39 and private FUSE/SSHFS mounts on iml310 supplied the workload. The SSHFS arms are default single-connection, `max_conns=4`, and explicitly uncached configurations of the retained SSHFS 3.7.7 build; they are configuration variants, not different SSHFS releases.",
        "- All three clean cases used the exact same client executable, hash `%s`. The candidate and its immediate control differ by the server patch and publication compile flag. Ordinary server and client binaries were captured from the hosts that actually ran them." % s["provenance"]["frozen_client_sha256"],
        "- These are small-synchronous, warm-memory LAN observations. They do not test physical-disk durability, WAN latency, many-client scalability, encryption, access control, or a universal network-filesystem ranking. Existing [NFS production observations](../../../network-filesystem-comparison.md#class-b-kernel-nfs-production-mount-observations) and [rootless Samba protocol observations](../../../network-filesystem-comparison.md#class-c-samba-smbclient-protocol-transfers) retain their different, explicitly qualified scopes.",
        "- No production performance gate was declared: there was no winning candidate to promote. The mechanism-only patch and injected delay make this a bounded negative application result, not a complete asynchronous-append implementation or a whole-protocol safety certification.",
        "- %d [setup-attempt directories](receipts/setup-attempts/) have no `trials.jsonl` and contribute no measurement. `append-preflight-trace.log` preserves an earlier local-host launcher mistake; the actual append driver was then run on its documented client host iml310. Neither creates a discarded filesystem timing sample." % s["provenance"]["setup_attempt_count"],
        "",
        "## Evidence and executable/source bindings",
        "",
        "- [`analysis.json`](analysis.json): mechanically derived per-trial rates, medians, ranges, RPC means, protocol-probe timings, and source/binary identities.",
        "- [`receipts/append/`](receipts/append/): four independent runs, including the separate metrics run. Configuration, hashes, stdout/stderr, content expectations, raw trial order, metrics, and cleanup receipts are retained.",
        "- [`receipts/publication/`](receipts/publication/): the raw probe, its controller, server/probe logs, binary identities, and endpoint records. Credentials are deliberately excluded.",
        "- [`binaries/`](binaries/): the exact ordinary client, ordinary server, candidate server, and matched artificial-delay probe servers.",
        "- [`source/`](source/): baseline source archive and manifest, candidate `server.cpp`, and the candidate-only patch. The retained archive's SHA-256 is `%s`; its captured `src/client.cpp` and `src/server.cpp` hashes are `%s` and `%s`." % (s["provenance"]["source_archive_sha256"], s["provenance"]["source_client_cpp_sha256"], s["provenance"]["source_server_cpp_sha256"]),
        "- [`build-logs/`](build-logs/): actual compile commands and flags. The application candidate does not define the test-delay macro.",
        "- [`receipts/lab-cleanup.log`](receipts/lab-cleanup.log): zero measured processes, mounts, live token files, and recorded listening endpoints on the relevant hosts.",
        "- [`verification.json`](verification.json): complete closure validation and negative controls, plus [`SHA256SUMS`](SHA256SUMS) for every other artifact.",
        "",
        "The retained source, source manifests, executable identities and captured executables are not claims of equality with a later working tree. The laboratory fixture has been removed; these records describe an immutable experiment, not a turnkey installer for those now-removed lab paths.",
        "",
        "## Offline verification and regeneration",
        "",
        "From this directory:",
        "",
        "```sh",
        "# Regenerate summary and report deterministically from frozen records.",
        "python3 verify.py --write-analysis --render",
        "",
        "# Revalidate every raw trial, identity, generated file and negative control.",
        "python3 verify.py --check --self-test --record",
        "",
        "# Freeze the artifact map, then independently verify it.",
        "python3 verify.py --manifest",
        "sha256sum --quiet -c SHA256SUMS",
        "```",
        "",
        "Capture verifier stdout outside the evidence root when manually reproducing `--record`, so no generated log can change during hashing. No network, remote execution, server, mount or new benchmark is needed for any offline command. The verification run and manifest cover the report itself; `SHA256SUMS` excludes only itself. Read the [general comparison](../../../network-filesystem-comparison.md) for the broader protocol feature matrix and older, separately scoped measurements.",
        "",
    ]
    return "\n".join(lines)


def require_exact_analysis(s):
    expected = ROOT / "analysis.json"
    require(expected.is_file(), "analysis.json is missing")
    require(json.loads(expected.read_text()) == s, "analysis.json is stale or mismatched")


def require_exact_report(s):
    expected = ROOT / "README.md"
    require(expected.is_file(), "README.md is missing")
    text = render(s)
    require(text.encode("ascii").decode("ascii") == text, "non-ASCII generated report")
    require(expected.read_text() == text, "README.md is stale or mismatched")
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if "://" in target or target.startswith("#"):
            continue
        path = (ROOT / target.split("#", 1)[0]).resolve()
        require(path.exists(), "missing report link: " + target)


def check_manifest():
    manifest = ROOT / "SHA256SUMS"
    require(manifest.is_file(), "manifest missing")
    expected = {}
    for line in manifest.read_text().splitlines():
        digest, relative = line.split("  ", 1)
        require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "invalid manifest digest")
        expected[relative] = digest
    expected_paths = {str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file() and p.name != "SHA256SUMS"}
    require(set(expected) == expected_paths, "manifest file inventory mismatch")
    for relative, digest in expected.items():
        require(sha256(ROOT / relative) == digest, "manifest digest mismatch: " + relative)
    return len(expected)


def self_test(s):
    # Positive controls must work before interpreting expected-failure results.
    check_digest(content_sha(10), content_sha(10), 10)
    check_publication_kind("early", s["publication"]["early"])
    checks = 0
    try:
        check_digest("0" * 64, content_sha(1), 1)
        raise RuntimeError("digest negative control did not fail")
    except ValueError:
        checks += 1
    try:
        check_publication_kind("late", s["publication"]["early"])
        raise RuntimeError("timing negative control did not fail")
    except ValueError:
        checks += 1
    try:
        check_binary("vbaurfs-client-frozen", "0" * 64)
        raise RuntimeError("binary negative control did not fail")
    except ValueError:
        checks += 1
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-analysis", action="store_true")
    parser.add_argument("--render", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--manifest", action="store_true")
    args = parser.parse_args()
    if not any((args.write_analysis, args.render, args.check, args.self_test, args.record, args.manifest)):
        args.check = True
    s = summarize()
    if args.write_analysis:
        (ROOT / "analysis.json").write_text(json.dumps(s, indent=2, sort_keys=True) + "\n")
    if args.render:
        (ROOT / "verification.json").touch(exist_ok=True)
        (ROOT / "SHA256SUMS").touch(exist_ok=True)
        text = render(s)
        require(text.encode("ascii").decode("ascii") == text, "non-ASCII report")
        (ROOT / "README.md").write_text(text)
    if args.check or args.manifest:
        require_exact_analysis(s)
        require_exact_report(s)
        if args.manifest and (ROOT / "SHA256SUMS").stat().st_size:
            check_manifest()
    checks = self_test(s) if args.self_test else 0
    if args.record:
        payload = {"status": "passed", "clean_application_trials": s["clean_application_trials"], "raw_records_and_binaries_verified": True, "negative_controls_passed": checks, "frozen_client_sha256": s["provenance"]["frozen_client_sha256"]}
        (ROOT / "verification.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    if args.manifest:
        paths = sorted(p.relative_to(ROOT) for p in ROOT.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
        text = "".join(sha256(ROOT / p) + "  " + str(p) + "\n" for p in paths)
        (ROOT / "SHA256SUMS").write_text(text)
        print("MANIFEST_WRITTEN files=%d" % len(paths))
    print("VERIFIED clean_trials=%d negative_controls=%d" % (s["clean_application_trials"], checks))


if __name__ == "__main__":
    main()
