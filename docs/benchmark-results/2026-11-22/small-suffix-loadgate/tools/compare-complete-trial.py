#!/usr/bin/env python3
"""Derive complete-trial FIO throughput from two preserved full-matrix legs."""

import argparse
import csv
import json
import runpy
import statistics
import sys
from pathlib import Path

sys.dont_write_bytecode = True


def load_comparator():
    """Load validation and schema helpers without importing a package or writing pycache."""
    path = Path(__file__).resolve().with_name("compare-loadgate-controlled.py")
    return runpy.run_path(str(path), run_name="vbaurfs_loadgate_controlled")


def complete_trial_values(leg, api):
    """Return external throughput values indexed by (arm, workload)."""
    require = api["require"]
    fio = api["FIO"]
    fio_arms = api["FIO_ARMS"]
    raw_dir = Path(leg["path"]) / "receipts"
    trials = api["load_jsonl"](raw_dir / "trial-order.jsonl")
    selected = {}
    for row in trials:
        key = (row.get("arm"), row.get("workload"), row.get("rep"))
        if key[0] in fio_arms and key[1] in fio:
            require(key not in selected,
                    "duplicate FIO trial (arm, workload, rep) in %s: %r" % (leg["label"], key))
            selected[key] = row
    require(len(selected) == len(fio_arms) * len(fio) * 5,
            "incomplete FIO trial-record coverage: %s" % leg["label"])

    result = {}
    for arm in fio_arms:
        for workload in fio:
            direction = api["FIO_SHAPES"][workload]["direction"]
            values = []
            for repetition in range(1, 6):
                key = (arm, workload, repetition)
                require(key in selected, "missing FIO trial %r: %s" % (key, leg["label"]))
                row = selected[key]
                filename = "%s-%s-r%d.json" % (workload, arm, repetition)
                require(Path(row.get("output", "")).name == filename,
                        "unexpected FIO receipt filename for %r: %s" % (key, leg["label"]))
                path = raw_dir / "fio" / filename
                require(path.is_file(), "missing FIO receipt: %s" % path)
                start = row["start_epoch_ns"]
                end = row["end_epoch_ns"]
                require(start > 0 and end > start,
                        "nonpositive or non-increasing FIO wrapper interval for %r: %s" %
                        (key, leg["label"]))
                payload = api["load_json"](path)
                io_bytes = sum(job[direction]["io_bytes"] for job in payload["jobs"])
                require(io_bytes > 0, "nonpositive complete-trial I/O bytes for %r: %s" %
                        (key, leg["label"]))
                values.append(io_bytes * 1e9 / (end - start) / api["MIB"])
            result[(arm, workload)] = values
    return result


def leg_projection(leg):
    return {key: leg[key] for key in
            ("label", "root", "path", "runtime_path", "layout", "provenance", "receipt_counts")}


def build_complete_trial_report(baseline, candidate, external, original, api):
    stats = api["stats"]
    fio = api["FIO"]
    ssh_cache = api["SSH_CACHE"]
    original_rows = {row["workload"]: row for row in original["primary"]}
    table = []

    for workload in fio:
        old = original_rows[workload]
        selected_arm = old["strongest_cached_sshfs_arm_baseline_leg"]
        reference = external["baseline"][(selected_arm, workload)]
        cross_leg = [
            (label, arm, statistics.median(external[label][(arm, workload)]))
            for label in ("baseline", "candidate") for arm in ssh_cache
        ]
        strongest_label, strongest_arm, strongest_median = max(cross_leg, key=lambda row: row[2])
        baseline_median = statistics.median(external["baseline"][("vb", workload)])
        candidate_median = statistics.median(external["candidate"][("vb", workload)])
        reference_median = statistics.median(reference)
        table.append({
            "workload": workload,
            "unit": "MiB/s complete-trial",
            "baseline_vb": stats(external["baseline"][("vb", workload)]),
            "candidate_vb": stats(external["candidate"][("vb", workload)]),
            "original_baseline_leg_reference": {
                "label": baseline["label"],
                "arm": selected_arm,
                "internal_metric_median_mib_s": old["strongest_cached_sshfs_baseline_leg"],
                "external": stats(reference),
            },
            "baseline_vb_over_original_baseline_reference": baseline_median / reference_median,
            "candidate_over_original_baseline_reference": candidate_median / reference_median,
            "strongest_external_cross_leg_cached": {
                "label": baseline["label"] if strongest_label == "baseline" else candidate["label"],
                "arm": strongest_arm,
                "median": strongest_median,
                "external": stats(external[strongest_label][(strongest_arm, workload)]),
            },
            "candidate_over_strongest_external_cross_leg_cached":
                candidate_median / strongest_median,
            "cached_sshfs_external": {
                arm: {label: stats(external[label][(arm, workload)])
                      for label in ("baseline", "candidate")}
                for arm in ssh_cache
            },
        })

    fio_names = set(fio)
    metadata_rows = [row for row in original["primary"] if row["workload"] not in fio_names]
    fio_counts = {
        "baseline_vb_above_original_baseline_reference": sum(
            row["baseline_vb_over_original_baseline_reference"] > 1 for row in table),
        "candidate_vb_above_original_baseline_reference": sum(
            row["candidate_over_original_baseline_reference"] > 1 for row in table),
        "candidate_vb_above_strongest_external_cross_leg_cached": sum(
            row["candidate_over_strongest_external_cross_leg_cached"] > 1 for row in table),
    }
    metadata_count_keys = {
        "baseline_vb_above_original_baseline_reference": "baseline_over_baseline_leg_sshfs",
        "candidate_vb_above_original_baseline_reference": "candidate_over_baseline_leg_sshfs",
        "candidate_vb_above_strongest_external_cross_leg_cached": "candidate_over_any_leg_sshfs",
    }
    metadata_counts = {
        output_key: sum(row[original_key] > 1 for row in metadata_rows)
        for output_key, original_key in metadata_count_keys.items()
    }
    combined_counts = {key: fio_counts[key] + metadata_counts[key] for key in fio_counts}

    return {
        "schema": 1,
        "status": "valid_complete_trial_offline_derivation",
        "performance_study": False,
        "derivation_only": True,
        "scope": "Offline derivation from preserved runs; no new measurements or paired study.",
        "repetitions": 5,
        "fio_workload_count": len(fio),
        "cached_metadata_count": len(metadata_rows),
        "uncached_metadata_count": original["uncached_metric_count"],
        "units": {
            "fio": "MiB/s complete-trial (sum job direction io_bytes * 1e9 / wrapper interval ns / 1048576)",
            "metadata": "operations/s (unchanged original internal metrics)",
        },
        "metric": {
            "name": "complete-trial throughput",
            "formula": "sum(job[direction].io_bytes) * 1e9 / (end_epoch_ns-start_epoch_ns) / 1048576",
            "interval": "Whole FIO process wrapper interval, including setup/open/close/fsync and other wrapper work.",
            "direction_source": "compare-loadgate-controlled.py FIO_SHAPES",
            "not_fio_internal_bw": True,
            "metric_gap_attribution": "The difference from FIO internal bandwidth is not attributed solely to fsync.",
        },
        "legs": [leg_projection(leg) for leg in (baseline, candidate)],
        "raw_source_preservation": "All source roots, raw receipt paths, provenance, and receipt counts are retained in legs; preserved inputs are read-only inputs to this derivation.",
        "primary": table,
        "counts": {
            "fio": dict(fio_counts, comparisons=len(fio)),
            "cached_metadata_unchanged": dict(metadata_counts, comparisons=len(metadata_rows)),
            "cached_combined": dict(combined_counts, comparisons=len(fio) + len(metadata_rows)),
        },
        "limits": [
            "The baseline and candidate arms are chronological full legs, not fresh paired A/B runs.",
            "These descriptive observations do not establish a universal ranking.",
            "No source-causal attribution is inferred from either the original or derived metric.",
            "The complete-trial versus internal-bandwidth difference is not attributed solely to fsync.",
        ],
    }


def render_markdown(report, api):
    lines = [
        "# Offline complete-trial throughput derivation",
        "",
        "This is an offline derivation from preserved runs, not a new study. Complete-trial throughput sums each FIO job's direction-specific io_bytes and divides by the whole FIO process wrapper interval. It therefore includes setup/open/close/fsync and other wrapper work; it is not another FIO internal bw statistic. The difference between these metrics is not attributed solely to fsync.",
        "",
        "All values below are MiB/s. Each median and range uses repetitions 1 through 5. The original reference arm is the arm selected by the unchanged internal-metric report in the baseline leg; its reference median here is externally derived.",
        "",
        "| Workload | Baseline vb median [min..max] | Candidate vb median [min..max] | Original selected arm (external median; original internal median) | Baseline vb / original | Candidate vb / original | Strongest external cross-leg cached median | Candidate vb / strongest |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report["primary"]:
        baseline = row["baseline_vb"]
        candidate = row["candidate_vb"]
        original = row["original_baseline_leg_reference"]
        strongest = row["strongest_external_cross_leg_cached"]
        lines.append(
            "| `%s` | %.6f [%.6f..%.6f] | %.6f [%.6f..%.6f] | %s (%.6f; %.6f) | %.6f | %.6f | %s / %s: %.6f | %.6f |" %
            (row["workload"], baseline["median"], baseline["min"], baseline["max"],
             candidate["median"], candidate["min"], candidate["max"], original["arm"],
             original["external"]["median"], original["internal_metric_median_mib_s"],
             row["baseline_vb_over_original_baseline_reference"],
             row["candidate_over_original_baseline_reference"], strongest["label"],
             strongest["arm"], strongest["median"],
             row["candidate_over_strongest_external_cross_leg_cached"]))

    lines.extend([
        "", "## Every cached-SSHFS complete-trial median", "",
        "The JSON retains median, minimum, maximum, and all five values for every arm and leg.", "",
        "| Workload | Leg | ssh373 | ssh377 | ssh377x4 |",
        "|---|---|---:|---:|---:|",
    ])
    leg_labels = {leg["label"] for leg in report["legs"]}
    for row in report["primary"]:
        for label in sorted(leg_labels):
            role = "baseline" if label == report["legs"][0]["label"] else "candidate"
            arms = row["cached_sshfs_external"]
            lines.append("| `%s` | %s | %.6f | %.6f | %.6f |" %
                         (row["workload"], label, arms["ssh373"][role]["median"],
                          arms["ssh377"][role]["median"], arms["ssh377x4"][role]["median"]))

    fio_counts = report["counts"]["fio"]
    combined = report["counts"]["cached_combined"]
    metadata = report["counts"]["cached_metadata_unchanged"]
    lines.extend([
        "", "## Descriptive favor counts", "",
        "A favor count means the vbaurfs complete-trial median is strictly greater than the stated cached-SSHFS reference median. These counts are outputs, not validator success conditions.", "",
        "| Comparison | FIO favors / 8 | Unchanged cached metadata favors / 9 | Combined cached favors / 17 |",
        "|---|---:|---:|---:|",
        "| Baseline vb vs original baseline-leg-selected arm | %d / %d | %d / %d | %d / %d |" %
        (fio_counts["baseline_vb_above_original_baseline_reference"], fio_counts["comparisons"],
         metadata["baseline_vb_above_original_baseline_reference"], metadata["comparisons"],
         combined["baseline_vb_above_original_baseline_reference"], combined["comparisons"]),
        "| Candidate vb vs the same original selected arm | %d / %d | %d / %d | %d / %d |" %
        (fio_counts["candidate_vb_above_original_baseline_reference"], fio_counts["comparisons"],
         metadata["candidate_vb_above_original_baseline_reference"], metadata["comparisons"],
         combined["candidate_vb_above_original_baseline_reference"], combined["comparisons"]),
        "| Candidate vb vs strongest external cross-leg cached arm | %d / %d | %d / %d | %d / %d |" %
        (fio_counts["candidate_vb_above_strongest_external_cross_leg_cached"], fio_counts["comparisons"],
         metadata["candidate_vb_above_strongest_external_cross_leg_cached"], metadata["comparisons"],
         combined["candidate_vb_above_strongest_external_cross_leg_cached"], combined["comparisons"]),
        "",
        "The nine cached metadata comparisons are the unchanged original internal-metric results. The nine uncached metadata comparisons are also unaffected by this FIO-only derivation.",
        "",
        "The baseline and candidate arms are chronological full legs, not fresh paired A/B runs. These observations do not establish a universal ranking or source-causal attribution.",
        "",
    ])
    text = "\n".join(lines)
    api["require"](text.isascii(), "non-ASCII complete-trial Markdown")
    return text


def write_outputs(output, report, api):
    require = api["require"]
    require(not output.exists(),
            "output already exists; refusing stale success artifacts: %s" % output)
    output.mkdir(parents=True)
    temporary_json = output / "comparison.json.tmp"
    temporary_md = output / "comparison.md.tmp"
    temporary_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")
    temporary_md.write_text(render_markdown(report, api), encoding="utf-8")
    temporary_json.replace(output / "comparison.json")
    temporary_md.replace(output / "comparison.md")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", required=True, type=Path)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--baseline-label", default="baseline-full")
    parser.add_argument("--candidate-label", default="loadgate-controlled-full")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    verification_error = ValueError
    try:
        api = load_comparator()
        verification_error = api["VerificationError"]
        require = api["require"]
        require(not args.output.exists(),
                "output already exists; refusing stale success artifacts: %s" % args.output)
        baseline = api["collect_leg"](args.baseline_root, args.baseline_label, "baseline")
        candidate = api["collect_leg"](args.candidate_root, args.candidate_label, "candidate")
        if baseline["layout"] in ("current", "captured-native") and candidate["layout"] in ("current", "captured-native"):
            require(baseline["provenance"]["client_source_sha256"] ==
                    candidate["provenance"]["client_source_sha256"] and
                    baseline["provenance"]["metrics_source_sha256"] ==
                    candidate["provenance"]["metrics_source_sha256"],
                    "full-matrix client/metrics sources differ")
            require(baseline["provenance"]["runtime_server_sha256"] ==
                    candidate["provenance"]["runtime_server_sha256"],
                    "full-matrix servers differ")
        original = api["build_report"](baseline, candidate)
        external = {
            "baseline": complete_trial_values(baseline, api),
            "candidate": complete_trial_values(candidate, api),
        }
        report = build_complete_trial_report(baseline, candidate, external, original, api)
        write_outputs(args.output, report, api)
        external_trial_count = sum(len(values) for leg_values in external.values()
                                   for values in leg_values.values())
        print("COMPLETE_TRIAL_RECEIPTS_VALIDATED per_leg_fio=205 repetitions=5 external_trials=%d" %
              external_trial_count)
        print("COMPLETE_TRIAL_COMPARISON_RECOMPUTED workloads=8 success_is_independent_of_relative_speed")
        print("OUTPUT " + str(args.output / "comparison.json"))
        print("OUTPUT " + str(args.output / "comparison.md"))
        return 0
    except (verification_error, AssertionError, KeyError, TypeError, ValueError, OSError,
            csv.Error, json.JSONDecodeError) as error:
        print("COMPLETE_TRIAL_VERIFY_FAILED: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
