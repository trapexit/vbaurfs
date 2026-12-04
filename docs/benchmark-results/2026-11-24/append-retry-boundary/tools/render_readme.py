#!/usr/bin/env python3
"""Render README.md from the preserved paired analysis and raw configuration."""
import json
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def source_pacing(root):
    diff = (root / "source/candidate-client.diff").read_text(encoding="ascii")
    old = re.search(r"^-.*std::chrono::milliseconds\((\d+)\)\);$", diff, re.MULTILINE)
    new = re.search(r"^\+.*std::chrono::microseconds\((\d+)\)\);$", diff, re.MULTILINE)
    require(old is not None and new is not None, "cannot derive candidate pacing values")
    return old.group(1), new.group(1)


def startup_facts(root):
    path = root / "diagnostics/startup"
    attribution = (path / "port-attribution.txt").read_text(encoding="ascii")
    port = re.search(r"PORT_(\d+)_LISTENERS", attribution)
    listener = re.search(r'vbaurfs-server",pid=(\d+),fd=', attribution)
    cmdline = re.search(r"^cmdline=(\S+)", attribution, re.MULTILINE)
    cleanup = (path / "stale-server-cleanup.log").read_text(encoding="ascii")
    stopped = re.search(r"OWNED_STALE_SERVER_STOPPED pid=(\d+)", cleanup)
    require(port is not None and listener is not None and cmdline is not None and
            stopped is not None and stopped.group(1) == listener.group(1) and
            "candidate50us1" in cmdline.group(1),
            "cannot derive startup listener identity")
    return {"port": port.group(1), "stale_pid": listener.group(1),
            "runtime_marker": "candidate50us1"}


def mount_options(root):
    text = (root / "harness/run-mount-phase.sh").read_text(encoding="ascii")
    names = ("min-connections", "max-connections", "idle-connection-timeout",
             "attr-timeout", "entry-timeout", "metadata-cache-timeout",
             "readdir-cache", "direct-write")
    options = []
    for name in names:
        if name == "direct-write":
            pattern = r"--direct-write(?=\s|\\|$)"
        else:
            pattern = r"--" + re.escape(name) + r"\s+([^\s\\]+)"
        matches = re.findall(pattern, text, re.MULTILINE)
        require(matches, "mount option is absent: " + name)
        value = matches[0]
        require(all(match == value for match in matches),
                "mount option differs between mounts: " + name)
        options.append("--" + name if name == "direct-write" else "--%s %s" % (name, value))
    return options


def paired_facts(root, analysis):
    recipe = read_json(root / "paired/recipe.json")
    complete = read_json(root / "paired/driver-complete.json")
    require(complete["complete"] is True, "paired driver is incomplete")
    probe = (root / "harness/append-probe.cpp").read_text(encoding="ascii")
    record_match = re.search(r"kRecordSize\s*=\s*(\d+);", probe)
    require(record_match is not None, "record size is absent")
    record_size = int(record_match.group(1))
    arms = []
    geometries = set()
    for series in ("candidate", "placebo"):
        for side in ("a", "b"):
            for arm in analysis["series"][series]["arms"][side]:
                name = "%s-%s" % (side, arm["variant"])
                metadata_rel = "series-%s/pair-%02d/%s.execution.json" % (
                    series, arm["pair"], name)
                metadata = read_json(root / "paired" / metadata_rel)
                raw_dir = root / "paired" / metadata["raw_dir"]
                for path in [raw_dir / "shared.results.jsonl", raw_dir / "shared-warmup.json"]:
                    if path.name.endswith(".jsonl"):
                        trials = [json.loads(line)["trial"] for line in
                                  path.read_text(encoding="utf-8").splitlines()]
                    else:
                        trials = [read_json(path)]
                    for trial in trials:
                        require(trial["mode"] == "shared", "non-shared paired workload")
                        geometries.add((trial["writers"], trial["records_per_writer"]))
                arms.append((metadata, raw_dir))
    require(len(geometries) == 1, "paired workload geometry is not uniform")
    writers, records = next(iter(geometries))
    arm_count = len(arms)
    reps = recipe["measured_repetitions_per_arm"]
    warmups_per_arm = recipe["warmups_per_arm"]
    trial_count = arm_count * reps
    warmup_count = arm_count * warmups_per_arm
    operations_per_trial = writers * records
    bytes_per_trial = operations_per_trial * record_size
    backend_receipt_count = 0
    negative_control_count = 0
    for unused_metadata, raw_dir in arms:
        for suffix in ("warm", "0", "1", "2", "3"):
            receipt = raw_dir / ("vbaurfs-probe-shared-%s.backend-verify.txt" % suffix)
            require(receipt.read_text(encoding="utf-8").startswith("VERIFY_OK "),
                    "backend payload receipt is not affirmative")
            backend_receipt_count += 1
        negative = (raw_dir / "negative-control.log").read_text(encoding="utf-8")
        require("NEGATIVE_CONTROL_REJECTED" in negative, "negative control did not reject")
        negative_control_count += 1
    return {
        "recipe": recipe,
        "arm_count": arm_count,
        "repetitions": reps,
        "trial_count": trial_count,
        "warmup_count": warmup_count,
        "writers": writers,
        "records": records,
        "record_size": record_size,
        "operations_per_trial": operations_per_trial,
        "bytes_per_trial": bytes_per_trial,
        "operations_total": operations_per_trial * trial_count,
        "bytes_total": bytes_per_trial * trial_count,
        "backend_receipt_count": backend_receipt_count,
        "negative_control_count": negative_control_count,
    }


def render(root, analysis):
    facts = paired_facts(root, analysis)
    startup = startup_facts(root)
    functional_log = (root / "diagnostics/additional-verification/deferred-candidate-local-test.log").read_text(encoding="ascii")
    functional_passes = sum(line.startswith("PASS:") for line in functional_log.splitlines())
    cleanup_status = read_json(root / "diagnostics/cleanup/lab-cleanup-validation.json")["status"]
    recipe = facts["recipe"]
    baseline_ms, candidate_us = source_pacing(root)
    options = mount_options(root)
    candidate = analysis["series"]["candidate"]
    placebo = analysis["series"]["placebo"]
    observed = analysis["promotion"]["observed"]
    required = analysis["promotion"]["required"]
    criteria = analysis["promotion"]["criteria"]
    gain = observed["candidate_median_relative_gain_pct"]
    delta = observed["candidate_median_delta_mib_per_second"]
    wins = observed["candidate_pair_wins"]
    placebo_max = observed["placebo_max_absolute_delta_mib_per_second"]
    require(not analysis["promotion"]["qualifying_gain_demonstrated"],
            "report template expects the measured non-promotion result")
    require(gain < required["candidate_median_relative_gain_pct_minimum"],
            "gain criterion unexpectedly passed")
    require(criteria["candidate_faster_all_9_pairs"] and
            criteria["candidate_median_delta_greater_than_placebo_max_absolute_delta"],
            "secondary criteria differ from this frozen result")
    option_text = ", ".join("`%s`" % option for option in options)
    lines = [
        "# Append retry pacing boundary (2026-11-24)",
        "",
        "## Decision",
        "",
        "This was a one-line retry-pacing experiment: after `client.append.retry_before_write`, "
        "the candidate changed the delay from %s ms to %s us in `append_write_rpc`. "
        "It did not add an ordered pipeline or protocol-v16, and it is not a complete append-latency fix."
        % (baseline_ms, candidate_us),
        "",
        "Rates below are MiB/s derived from raw record counts and `wall_ns`; the probe's auxiliary rate field is unused. "
        "Pair delta is B-arm median minus A-arm median. Candidate A is the %s ms baseline and B is the %s us candidate; placebo A and B are both baseline."
        % (baseline_ms, candidate_us),
        "",
        "| Series | A median | B median | Median paired B-A delta | B-faster pairs | Maximum absolute pair delta |",
        "|---|---:|---:|---:|---:|---:|",
        "| Candidate | %.9f | %.9f | %+.9f | %d/%d | %.9f |" % (
            candidate["a"]["median_mib_per_second"], candidate["b"]["median_mib_per_second"],
            candidate["paired_median_delta_mib_per_second"], candidate["b_faster_pair_count"],
            len(candidate["pairs"]), candidate["max_absolute_pair_delta_mib_per_second"]),
        "| Placebo (baseline vs baseline) | %.9f | %.9f | %+.9f | %d/%d | %.9f |" % (
            placebo["a"]["median_mib_per_second"], placebo["b"]["median_mib_per_second"],
            placebo["paired_median_delta_mib_per_second"], placebo["b_faster_pair_count"],
            len(placebo["pairs"]), placebo["max_absolute_pair_delta_mib_per_second"]),
        "",
        "The candidate's B-median/A-median effect is **%.9f%%** (computed value %.12f%%); its median paired delta is **%+.9f MiB/s**, versus the same-binary placebo maximum absolute delta of **%.9f MiB/s**."
        % (gain, gain, delta, placebo_max),
        "",
        "| Predeclared promotion criterion | Observed | Result |",
        "|---|---|---|",
        "| Candidate median relative gain >= %.0f%% | %.9f%% | **NOT MET** |" % (
            required["candidate_median_relative_gain_pct_minimum"], gain),
        "| Candidate faster in all %d pairs | %d/%d | **MET** |" % (
            required["candidate_pair_wins"], wins, len(candidate["pairs"])),
        "| Candidate median delta > placebo maximum absolute delta | %+.9f > %.9f MiB/s | **MET** |" % (
            delta, placebo_max),
        "",
        "**Disposition: NOT PROMOTED. Production source and the production default remain unchanged.** "
        "The consistently positive pairing and placebo clearance do not replace the required gain threshold. "
        "This bounded result is not a refutation that the candidate has an effect: one required criterion failed while the other two passed.",
        "",
        "## Exact workload and evidence counts",
        "",
        "Each of the %d completed arms used two independent FUSE mounts on `%s`, one frozen-server process on `%s`, "
        "and the **same file** in the shared arm. Each writer used independent mounted access to that file, %d-byte `O_APPEND` records, and %d records per trial. "
        "The server used a private warm-memory tmpfs export; the mount phase set %s and one connection per mount."
        % (facts["arm_count"], recipe["client_host"], recipe["server_host"],
           facts["record_size"], facts["records"], option_text),
        "",
        "Each arm had %d warmup and %d measured records, with A/B order alternating by pair. "
        "There are **%d measured trial records** (%d arms x %d; each is one logical same-file trial accessed through two mounts) and **%d warmups**. "
        "Each measured trial contains %d append calls and %d bytes, giving %d measured append calls and %d bytes excluding warmups."
        % (recipe["warmups_per_arm"], facts["repetitions"], facts["trial_count"],
           facts["arm_count"], facts["repetitions"], facts["warmup_count"],
           facts["operations_per_trial"], facts["bytes_per_trial"],
           facts["operations_total"], facts["bytes_total"]),
        "",
        "The retained receipts include %d successful backend payload checks (%d warmups plus four measured checks per arm) and %d per-arm corrupted-payload negative controls; every negative control rejected its altered file. "
        "The offline verifier checks per-trial writer and record counts alongside those retained backend receipts. No dsync, physical-durability, latency, confidence-interval, or cross-filesystem ranking claim is made."
        % (facts["backend_receipt_count"], facts["arm_count"], facts["negative_control_count"]),
        "",
        "## Exploratory records are separate",
        "",
        "The earlier chronological four-repetition single/shared/separate blocks remain under [`exploratory/baseline/`](exploratory/baseline/) and [`exploratory/candidate/`](exploratory/candidate/). "
        "They document setup and independent controls. Because their baseline and candidate runs were chronological blocks rather than the final alternating pairs, they do not enter any paired gain, pair-win, placebo, or promotion statistic above. "
        "The separate-file records remain exploratory independent controls and are excluded from the shared-workload decision.",
        "",
        "## Failed first startup and harness correction",
        "",
        "The first new-paired-campaign arm is preserved under [`diagnostics/startup/`](diagnostics/startup/). Its new server logged `listen: Address already in use` on port %s while the old runner accepted an existing listener; both clients logged authentication rejection. "
        "This is a preserved partial startup failure, not an application-level authentication diagnosis and not a measured or discarded timing sample. It contributes nothing to the %d completed arms."
        % (startup["port"], facts["arm_count"]),
        "",
        "`port-attribution.txt` identifies the old listener as PID %s with the prior `%s` executable path. After checking that recorded PID's argv0/runtime identity, the operator stopped it; `stale-server-cleanup.log` records the verified stop."
        % (startup["stale_pid"], startup["runtime_marker"]),
        "The record does not infer why the earlier process lingered. The corrected readiness check requires both `/proc/$pid/exe` to match the newly launched server and the listening socket to name that same PID. "
        "Final execution metadata records unique per-arm ports, and cleanup uses the recorded owned PID and wait/stop checks.",
        "",
        "## Additional functional and cleanup receipts",
        "",
        "A separate deferred-write-error test used the same candidate client and frozen server identities and recorded **%d PASS lines**, covering reader-during-open behavior, deferred EFBIG reporting, overlap/disjoint ordering, and O_SYNC/O_DSYNC waiting/readback behavior. "
        "Its final teardown says both clients and the server were reaped with no fixture mount remaining. The [test log](diagnostics/additional-verification/deferred-candidate-local-test.log) and [identity receipt](diagnostics/additional-verification/deferred-candidate-local-identity.txt) are retained. This is functional coverage against the frozen candidate, not another performance trial, a physical-durability claim, or a reason to promote it."
        % functional_passes,
        "",
        "The separately collected [lab cleanup records](diagnostics/cleanup/) report `%s` and are preserved as historical cleanup evidence only. Offline verification cross-checks their measured/exploratory/startup runtime relationships and does not probe live systems; these receipts do not alter the paired decision."
        % cleanup_status,
        "",
        "## Source, binaries, and artifact map",
        "",
        "- [`analysis/paired-analysis.json`](analysis/paired-analysis.json) and [`analysis/analysis-summary.txt`](analysis/analysis-summary.txt) are regenerated from [`paired/`](paired/) by the copied analyzer; [`analysis/paired-analysis.sha256`](analysis/paired-analysis.sha256) binds both files.",
        "- [`source/baseline-source.tar`](source/baseline-source.tar) is the complete retained baseline source input with `.git` and build-output directories excluded. Its per-file hash list, candidate hash list, and derived identities are in [`source/`](source/). This is an experiment input, not a claim of Git HEAD or a new production default.",
        "- [`source/candidate-client.cpp`](source/candidate-client.cpp) and the normalized one-hunk [`source/candidate-client.diff`](source/candidate-client.diff) isolate the sole production-source difference. The ordinary `client.write.retry_before_write` one-millisecond continuation remains unchanged.",
        "- [`binaries/`](binaries/) contains the baseline client, candidate client, and frozen server. [`source/identities.json`](source/identities.json) derives their hashes, source/archive hashes, harness hashes, and build-log hashes; it also records the pre-copy byte comparison of the baseline/control servers.",
        "- [`harness/`](harness/) and [`build-logs/`](build-logs/) retain the executed scripts, workload producer, analyzer, unchanged control build, and one-file candidate build. The recipe's runner hash is rechecked offline.",
        "- [`verification.json`](verification.json) is the deterministic closure record, including negative controls. [`SHA256SUMS`](SHA256SUMS) covers every other bundle file except itself.",
        "",
        "## Offline regeneration and closure",
        "",
        "Run from this bundle directory:",
        "",
        "```bash",
        "# Rederive paired analysis from paired/ and deterministically render this report.",
        "python3 -B verify.py --write-analysis --render",
        "",
        "# Recheck all evidence and run rejecting self-tests in an external temporary directory.",
        "python3 -B verify.py --check --self-test --record",
        "",
        "# Freeze every artifact except SHA256SUMS itself, then independently check it.",
        "python3 -B verify.py --manifest",
        "set -o pipefail",
        "sha256sum --quiet -c SHA256SUMS",
        "",
        "# Optional final read-only validation after the manifest exists.",
        "python3 -B verify.py --check --self-test",
        "```",
        "",
        "The verifier uses only the Python standard library and bundle files: no lab path, token file, mount, network, SSH, or live service is accessed. "
        "If verifier stdout is captured, redirect it to an external scratch path, **never into this bundle while it is being hashed**. "
        "The verifier's self-tests mutate only disposable copies outside the immutable bundle.",
        "",
    ]
    text = "\n".join(lines)
    text.encode("ascii")
    return text


def main():
    analysis = read_json(ROOT / "analysis/paired-analysis.json")
    destination = ROOT / "README.md"
    with destination.open("w", encoding="ascii", newline="\n") as stream:
        stream.write(render(ROOT, analysis))
    print("RENDERED README.md")


if __name__ == "__main__":
    main()
