#!/usr/bin/env python3
"""Regenerate summaries and paired-FIO analysis from a compact evidence pack.

Usage: summarize.py PACK [-o EMPTY_REPORT_DIR] [--baseline vb-baseline]
                           [--candidate vb-default]

No original phase directory is needed. SHA256SUMS and index.json authenticate
pack integrity (not authorship); source-artifact hashes provide provenance.
"""

import argparse
import hashlib
import json
import pathlib
import re
import statistics
import sys

SCHEMA = "vbaurfs-compact-evidence-v1"
INDEX_SCHEMA = "vbaurfs-compact-evidence-index-v1"
MIB = 1024 * 1024
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class EvidenceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def median(values):
    return statistics.median(list(values))


def ns_ms(value):
    return value / 1e6


def digest(data):
    return hashlib.sha256(data).hexdigest()


def is_sha256(value):
    return isinstance(value, str) and HEX64.fullmatch(value) is not None


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("ascii")


def rate(trial):
    require(trial["consumer_bytes"] > 0 and trial["wall_ns"] > 0, "zero-work FIO trial")
    value = trial["consumer_bytes"] * 1e9 / (trial["wall_ns"] * MIB)
    require(value > 0, "invalid FIO rate")
    return value


def trial_clat(trial, percentile):
    direction = trial["primary_direction"]
    return median(job["operations"][direction]["clat_ns"][percentile] for job in trial["jobs"])


def validate_trial(trial, arm_names):
    require(trial["arm"] in arm_names, "FIO trial has undeclared arm")
    require(type(trial["measured"]) is bool and type(trial["rep"]) is int and
            ((trial["measured"] and trial["rep"] >= 0) or
             (not trial["measured"] and trial["rep"] < 0)), "invalid measured/repetition status")
    require(trial["consumer_bytes"] > 0 and trial["wall_ns"] > 0, "zero-work FIO trial")
    require(trial["jobs"] and trial["returncode"] == 0, "FIO trial has no jobs or failed")
    for job in trial["jobs"]:
        require(job["error"] == 0, "nonzero FIO job error")
        direction = trial["primary_direction"]
        operation = job["operations"][direction]
        require(operation["total_ios"] > 0 and operation["io_bytes"] > 0, "zero-work FIO job")
        require(operation["clat_ns"]["N"] == operation["total_ios"], "FIO latency count mismatch")
        for value in job["operations"].values():
            require(value["short_ios"] == 0 and value["drop_ios"] == 0, "short/dropped FIO I/O")
    require(sum(job["operations"][trial["primary_direction"]]["io_bytes"]
                for job in trial["jobs"]) == trial["consumer_bytes"], "FIO total byte mismatch")


def validate_repetition_plan(phase, arm_names):
    rounds = phase.get("rounds")
    require(type(rounds) is int and rounds > 0, "invalid requested rounds")
    observed = {}
    for measurement, rows in (("fio", phase["fio_trials"]), ("append", phase["append_trials"])):
        for row in rows:
            if not row["measured"]:
                continue
            cell = ((row.get("family"), row.get("allocation_policy"), row.get("queue_depth"))
                    if measurement == "fio" else (row.get("workload"),))
            key = (measurement, cell, row["arm"])
            observed.setdefault(key, []).append(row["rep"])
    expected_keys = set()
    for measurement, cell, unused_arm in observed:
        for arm in arm_names:
            expected_keys.add((measurement, cell, arm))
    plans = phase.get("repetition_plan")
    require(isinstance(plans, list), "missing repetition plan")
    plan_keys = set()
    for plan in plans:
        key = (plan.get("measurement"), tuple(plan.get("cell", [])), plan.get("arm"))
        require(key in expected_keys and key not in plan_keys, "unexpected/duplicate repetition plan entry")
        plan_keys.add(key)
        measurement, unused_cell, arm = key
        kind = plan.get("kind")
        if kind == "declared-three-rep-exploration":
            require(measurement == "fio" and phase["phase"] in ("multiwrite", "multi-placebo") and
                    arm == "vb-w16-bytes1m" and plan.get("scope"),
                    "undeclared shortened repetition plan")
            expected_reps = list(range(min(rounds, 3)))
            selected = next(item for item in phase["arms"] if item["name"] == arm)
            require(selected.get("vb_extra") ==
                    ["--write-max-in-flight", "16", "--write-max-in-flight-bytes", "1048576"],
                    "exploratory arm settings changed")
        else:
            require(kind == "requested-rounds", "unknown repetition plan kind")
            expected_reps = list(range(rounds))
        found_reps = sorted(observed.get(key, []))
        require(len(found_reps) == len(set(found_reps)), "duplicate empirical repetition ID")
        require(plan.get("expected_reps") == expected_reps and plan.get("found_reps") == found_reps and
                plan.get("expected_count") == len(expected_reps) and
                plan.get("observed_count") == len(found_reps) and
                plan.get("complete") is (expected_reps == found_reps),
                "empirical repetition IDs do not match the declared plan")
        if phase["admission"] == "completed":
            require(plan["complete"] is True, "incomplete cell admitted as completed")
    require(plan_keys == expected_keys, "repetition plan does not cover every measured cell and explicit arm")


def validate_phase(phase, index_row):
    require(phase.get("schema") == SCHEMA and phase.get("label") == index_row["label"] and
            phase.get("phase") == index_row["phase"] and phase.get("status") == index_row["status"] and
            phase.get("admission") == index_row["admission"], "phase/index metadata mismatch")
    require((phase["status"] == "COMPLETE") == (phase["admission"] == "completed"),
            "incomplete phase promoted to completed evidence")
    if phase["admission"] == "completed":
        require(not phase.get("completion_gaps"), "completed phase has repetition gaps")
    else:
        require(phase["admission"] == "deliberate-noncomplete", "unapproved partial/failed phase")
    artifacts = phase.get("source_artifacts")
    require(isinstance(artifacts, dict), "missing source artifact hashes")
    for name, row in artifacts.items():
        require(isinstance(row, dict) and HEX64.fullmatch(row.get("sha256", "")) and
                type(row.get("bytes")) is int and row["bytes"] >= 0,
                "invalid source artifact hash/size: %s" % name)
    require(artifacts["results.json"]["sha256"] == index_row["source_results_sha256"],
            "results.json provenance mismatch")
    cleanup_hashes = phase["cleanup"].get("artifact_sha256")
    require(isinstance(cleanup_hashes, dict), "missing cleanup hashes")
    for role, filename in (("client", "cleanup-client.json"), ("server", "cleanup-server.json")):
        require(HEX64.fullmatch(cleanup_hashes.get(role, "")) and
                cleanup_hashes[role] == artifacts.get(filename, {}).get("sha256"),
                "wrong/missing %s cleanup hash" % role)
    require(phase["cleanup"].get("scope") == "<RUN_ROOT>", "unscoped cleanup")
    require(phase["cleanup"]["client"].get("ok") is True and
            phase["cleanup"]["server"].get("ok") is True and
            phase["cleanup"]["server"].get("owned_server_pids_after") == [],
            "failed cleanup in evidence pack")
    arms = phase["arms"]
    arm_names = [arm["name"] for arm in arms]
    require(len(arm_names) == len(set(arm_names)), "duplicate arms")
    for arm in arms:
        require(arm["mount_write_options"] in ("direct-write", "no-direct-write", "sshfs_sync,direct_io", "mixed", "default"), "unknown mount write options")
        require(arm["source_binary_sha256"] == phase["binary_sha256"][arm["source_binary"]],
                "arm source binary hash mismatch")
    labels = set()
    for trial in phase["fio_trials"]:
        require(trial["label"] not in labels, "duplicate FIO trial label")
        labels.add(trial["label"])
        require(trial["raw_artifact"] in artifacts, "missing raw FIO artifact hash")
        validate_trial(trial, set(arm_names))
    append_integrity = {row["label"]: row for row in phase["integrity"]["append_trials"]}
    timing_labels = [row["label"] for row in phase["append_trials"]]
    require(len(timing_labels) == len(set(timing_labels)) and
            len(append_integrity) == len(timing_labels) and
            set(append_integrity) == set(timing_labels), "append timing/integrity linkage mismatch")
    seen_measurements = set()
    for timing in phase["append_trials"]:
        row = append_integrity[timing["label"]]
        require(timing["arm"] in arm_names and timing["bytes"] > 0 and timing["records"] > 0 and
                timing["open_to_close_ns"] > 0 and timing["write_ns"] > 0, "invalid/zero-work append timing")
        require(type(timing["measured"]) is bool and type(timing["rep"]) is int and
                ((timing["measured"] and timing["rep"] >= 0) or
                 (not timing["measured"] and timing["rep"] < 0)), "invalid append measured status")
        require((row["arm"], row["rep"], row["measured"]) ==
                (timing["arm"], timing["rep"], timing["measured"]), "append identity mismatch")
        key = (timing["arm"], timing["rep"], timing["measured"], timing.get("workload"))
        require(key not in seen_measurements, "duplicate append arm/repetition")
        seen_measurements.add(key)
        require(type(row["valid"]) is bool and type(row["immediate_valid"]) is bool,
                "invalid append integrity status")
        if row["valid"]:
            backend = row["backend"]
            require(backend.get("ok") is True and is_sha256(row["expected_sha256"]) and
                    backend.get("sha256") == row["expected_sha256"] and
                    backend.get("expected_sha256") == row["expected_sha256"] and
                    backend.get("size") == timing["bytes"] and
                    backend.get("expected_size") == timing["bytes"] and
                    row["client_size_after_close"] == timing["bytes"],
                    "append timing included without backend hash/size validity")
    validate_repetition_plan(phase, arm_names)
    return phase


def load_pack(directory):
    directory = directory.resolve(strict=True)
    sums_path = directory / "SHA256SUMS"
    sums = {}
    for line in sums_path.read_text(encoding="ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._/-]+)", line)
        require(match, "malformed SHA256SUMS line")
        name = match.group(2)
        path = pathlib.PurePosixPath(name)
        require(not path.is_absolute() and ".." not in path.parts and name not in sums,
                "unsafe/duplicate SHA256SUMS entry")
        require((directory / name).is_file(), "missing packed artifact: %s" % name)
        sums[name] = match.group(1)
    require("index.json" in sums, "index.json has no SHA256")
    for name, expected in sums.items():
        require(digest((directory / name).read_bytes()) == expected, "SHA256 mismatch: %s" % name)
    index = json.loads((directory / "index.json").read_text(encoding="ascii"))
    require(index.get("schema") == INDEX_SCHEMA and index.get("phase_count") == len(index.get("phases", [])),
            "invalid pack index")
    indexed_names = {row["file"] for row in index["phases"]} | {"index.json"}
    require(indexed_names == set(sums), "index/SHA256SUMS coverage mismatch")
    result = []
    for row in index["phases"]:
        phase = json.loads((directory / row["file"]).read_text(encoding="ascii"))
        result.append(validate_phase(phase, row))
    return directory, result


def fio_summary(phase):
    groups = {}
    for trial in phase["fio_trials"]:
        if not trial["measured"]:
            continue
        key = (trial["family"], trial["arm"], trial.get("allocation_policy"), trial.get("queue_depth"))
        groups.setdefault(key, []).append(trial)
    result = []
    for (family, arm, policy, depth), rows in sorted(groups.items(), key=lambda item: tuple(str(x) for x in item[0])):
        rates = [rate(row) for row in rows]
        result.append({
            "family": family, "arm": arm, "allocation_policy": policy, "queue_depth": depth,
            "trials": len(rows), "median_consumer_mib_per_s": median(rates),
            "min_consumer_mib_per_s": min(rates), "max_consumer_mib_per_s": max(rates),
            "median_wall_ms": median(ns_ms(row["wall_ns"]) for row in rows),
            "median_p50_clat_ms": median(ns_ms(trial_clat(row, "p50")) for row in rows),
            "median_p95_clat_ms": median(ns_ms(trial_clat(row, "p95")) for row in rows),
            "median_p99_clat_ms": median(ns_ms(trial_clat(row, "p99")) for row in rows),
            "median_write_job_iops": median(
                sum(job["operations"][row["primary_direction"]]["iops"] for job in row["jobs"]) for row in rows),
            "median_iodepth_level": [row["jobs"][0].get("iodepth_level") for row in rows],
        })
    return result


def append_summary(phase):
    integrity = {row["label"]: row for row in phase["integrity"]["append_trials"]}
    groups = {}
    for trial in phase["append_trials"]:
        if trial["measured"]:
            groups.setdefault(trial["arm"], []).append(trial)
    result = []
    for arm, all_rows in sorted(groups.items()):
        rows = [row for row in all_rows if integrity[row["label"]]["valid"]]
        item = {
            "arm": arm, "trials": len(rows), "invalid_trials_excluded": len(all_rows) - len(rows),
            "backend_valid_trials": len(rows),
            "backend_immediate_valid_trials": sum(integrity[row["label"]]["immediate_valid"] for row in rows),
            "validity_filter": "measured backend SHA256+size valid trials only",
        }
        numeric = {
            "median_data_mib_per_s": lambda row: row["bytes"] * 1e9 / (row["write_ns"] * MIB),
            "median_open_to_close_mib_per_s": lambda row: row["bytes"] * 1e9 / (row["open_to_close_ns"] * MIB),
            "median_close_ms": lambda row: ns_ms(row["close_ns"]),
            "median_fsync_ms": lambda row: ns_ms(row["fsync_ns"]),
            "median_total_ms": lambda row: ns_ms(row["open_to_close_ns"]),
            "median_write_p50_ms": lambda row: ns_ms(row["latency"]["p50_ns"]),
            "median_write_p95_ms": lambda row: ns_ms(row["latency"]["p95_ns"]),
            "median_write_p99_ms": lambda row: ns_ms(row["latency"]["p99_ns"]),
        }
        for key, value in numeric.items():
            item[key] = median(value(row) for row in rows) if rows else None
        result.append(item)
    return result


def make_summary(phase):
    integrity = phase["integrity"]
    invalid = [row for row in integrity["append_trials"] if not row["valid"]]
    return {
        "schema_version": 2, "phase": phase["phase"], "label": phase["label"], "status": phase["status"],
        "admission": phase["admission"], "scope": "measured workload cells only; no filesystem-wide parity claim",
        "percentiles": "median across repetitions of median-of-job clat percentiles for FIO; per-trial FIO percentiles",
        "rate_definition": phase["rate_definition"], "repetition_plan": phase["repetition_plan"],
        "binary_sha256": phase["binary_sha256"],
        "arms": phase["arms"], "fio": fio_summary(phase), "append": append_summary(phase),
        "invalid_append_trials_preserved_not_averaged": [
            {"label": row["label"], "arm": row["arm"], "rep": row["rep"], "measured": row["measured"],
             "immediate_valid": row["immediate_valid"], "backend": row["backend"]} for row in invalid],
        "integrity": integrity, "cleanup": phase["cleanup"], "completion_gaps": phase["completion_gaps"],
        "source_artifacts": phase["source_artifacts"],
    }


def paired_analysis(phase, baseline, candidate):
    def index(arm):
        result = {}
        for row in phase["fio_trials"]:
            if row["measured"] and row["arm"] == arm:
                key = (row["family"], row.get("allocation_policy"), row.get("queue_depth"), row["rep"])
                require(key not in result, "duplicate paired arm/repetition")
                result[key] = row
        return result
    base = index(baseline)
    cand = index(candidate)
    if not base or not cand:
        return None
    cells = sorted({key[:3] for key in base} & {key[:3] for key in cand}, key=lambda value: tuple(str(x) for x in value))
    output_cells = []
    for cell in cells:
        pairs = []
        reps = sorted({key[3] for key in base if key[:3] == cell} & {key[3] for key in cand if key[:3] == cell})
        for rep in reps:
            b = base[cell + (rep,)]
            c = cand[cell + (rep,)]
            pairs.append({
                "rep": rep, "baseline_label": b["label"], "candidate_label": c["label"],
                "rate_relative_gain_percent": 100 * (rate(c) / rate(b) - 1),
                "wall_delta_ms": ns_ms(c["wall_ns"] - b["wall_ns"]),
                "p95_clat_delta_ms": ns_ms(trial_clat(c, "p95") - trial_clat(b, "p95")),
                "p99_clat_delta_ms": ns_ms(trial_clat(c, "p99") - trial_clat(b, "p99")),
            })
        if len(pairs) < 2:
            continue
        family, policy, depth = cell
        output_cells.append({
            "family": family, "allocation_policy": policy, "queue_depth": depth,
            "pairs": pairs, "pair_count": len(pairs),
            "faster_rate_pairs": sum(row["rate_relative_gain_percent"] > 0 for row in pairs),
            "shorter_wall_pairs": sum(row["wall_delta_ms"] < 0 for row in pairs),
            "lower_p95_pairs": sum(row["p95_clat_delta_ms"] < 0 for row in pairs),
            "lower_p99_pairs": sum(row["p99_clat_delta_ms"] < 0 for row in pairs),
            "median_paired_rate_gain_percent": median(row["rate_relative_gain_percent"] for row in pairs),
            "median_paired_wall_delta_ms": median(row["wall_delta_ms"] for row in pairs),
            "median_paired_p95_delta_ms": median(row["p95_clat_delta_ms"] for row in pairs),
            "median_paired_p99_delta_ms": median(row["p99_clat_delta_ms"] for row in pairs),
        })
    return {
        "schema_version": 1, "result": phase["label"], "baseline_arm": baseline, "candidate_arm": candidate,
        "binary_sha256": phase["binary_sha256"], "cells": output_cells,
        "scope": "per-repetition median deltas; no combination across workload cells and no equivalence claim",
    }


def text_summary(summary, paired):
    lines = ["phase=%s label=%s status=%s admission=%s" %
             (summary["phase"], summary["label"], summary["status"], summary["admission"])]
    for arm in summary["arms"]:
        lines.append("arm=%s family=%s mount_write_options=%s binary=%s sha256=%s" %
                     (arm["name"], arm["family"], arm["mount_write_options"], arm["source_binary"],
                      arm["source_binary_sha256"]))
    for plan in summary["repetition_plan"]:
        if plan["kind"] == "declared-three-rep-exploration":
            lines.append("repetition_plan arm=%s cell=%s expected=%s observed=%s scope=%s" %
                         (plan["arm"], plan["cell"], plan["expected_reps"], plan["found_reps"], plan["scope"]))
    for row in summary["fio"]:
        lines.append("%s arm=%s policy=%s qd=%s n=%d MiB/s=%.3f wall_ms=%.3f p50_ms=%.6f p95_ms=%.6f p99_ms=%.6f iops=%.3f" %
                     (row["family"], row["arm"], row["allocation_policy"], row["queue_depth"], row["trials"],
                      row["median_consumer_mib_per_s"], row["median_wall_ms"], row["median_p50_clat_ms"],
                      row["median_p95_clat_ms"], row["median_p99_clat_ms"], row["median_write_job_iops"]))
    for row in summary["append"]:
        if row["trials"]:
            lines.append("append arm=%s valid=%d invalid_excluded=%d data_MiB/s=%.3f open_close_MiB/s=%.3f total_ms=%.3f p95_ms=%.6f p99_ms=%.6f" %
                         (row["arm"], row["trials"], row["invalid_trials_excluded"], row["median_data_mib_per_s"],
                          row["median_open_to_close_mib_per_s"], row["median_total_ms"],
                          row["median_write_p95_ms"], row["median_write_p99_ms"]))
        else:
            lines.append("append arm=%s valid=0 invalid_excluded=%d NO_VALID_TIMING_AVERAGE" %
                         (row["arm"], row["invalid_trials_excluded"]))
    for row in summary["integrity"]["append_errors"]:
        backend = row.get("backend", {})
        lines.append("append_error arm=%s error_reported=%s deferred=%s returned=%s backend_size=%s backend_sha256=%s" %
                     (row["arm"], row.get("error_reported"), row.get("deferred_error"),
                      row.get("records_returned"), backend.get("size"), backend.get("sha256")))
    lines.append("cleanup=ok client_sha256=%s server_sha256=%s" %
                 (summary["cleanup"]["artifact_sha256"]["client"], summary["cleanup"]["artifact_sha256"]["server"]))
    if summary["completion_gaps"]:
        lines.append("DELIBERATE_NONCOMPLETE repetition_gaps=%d" % len(summary["completion_gaps"]))
    if paired:
        for row in paired["cells"]:
            lines.append("paired %s policy=%s qd=%s n=%d median_gain=%+.3f%% faster=%d/%d p95_delta_ms=%+.6f p99_delta_ms=%+.6f" %
                         (row["family"], row["allocation_policy"], row["queue_depth"], row["pair_count"],
                          row["median_paired_rate_gain_percent"], row["faster_rate_pairs"], row["pair_count"],
                          row["median_paired_p95_delta_ms"], row["median_paired_p99_delta_ms"]))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=pathlib.Path)
    parser.add_argument("-o", "--output", type=pathlib.Path, help="new or existing empty report directory")
    parser.add_argument("--baseline", default="vb-baseline")
    parser.add_argument("--candidate", default="vb-default")
    args = parser.parse_args(argv)
    pack, phases = load_pack(args.pack)
    output = args.output.resolve() if args.output else None
    if output:
        if output.exists():
            require(output.is_dir() and not output.is_symlink() and not any(output.iterdir()),
                    "--output must be a real empty directory")
        require(output != pack and output not in pack.parents and pack not in output.parents,
                "pack and report output directories must be disjoint")
    if output:
        output.mkdir(parents=True, exist_ok=True)
    rendered = []
    for phase in phases:
        summary = make_summary(phase)
        paired = paired_analysis(phase, args.baseline, args.candidate)
        text = text_summary(summary, paired)
        if output:
            prefix = output / phase["label"]
            prefix.with_name(prefix.name + ".summary.json").write_bytes(json_bytes(summary))
            prefix.with_name(prefix.name + ".summary.txt").write_text(text, encoding="ascii")
            if paired:
                prefix.with_name(prefix.name + ".paired.json").write_bytes(json_bytes(paired))
        rendered.append(text)
    if output:
        print("REPORTS phases=%d output=%s" % (len(phases), output))
    else:
        print("\n".join(rendered), end="")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (EvidenceError, OSError, KeyError, json.JSONDecodeError) as error:
        print("EVIDENCE_ERROR: %s" % error, file=sys.stderr)
        raise SystemExit(2)
