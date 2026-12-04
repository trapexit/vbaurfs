#!/usr/bin/env python3
"""Validate and summarize the paired 50 us O_APPEND confirmation run.

Usage: analyze-paired-results.py [/absolute/final/paired-confirmation-raw]

Raw data is read-only. Derived files go into a new sibling directory named
<raw-directory>-analysis; paired-analysis.json and analysis-summary.txt are
closed and hashed into paired-analysis.sha256 before the summary is printed.
"""

import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import sys

PAIRS = 9
REPS = 4
ARMS_PER_SIDE = PAIRS * REPS
CLIENT_HOST = "iml310.nyp-lab.ms.com"
SERVER_HOST = "iml39.nyp-lab.ms.com"
BASELINE_CLIENT_SHA = "3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749"
CANDIDATE_CLIENT_SHA = "b91dde79ed72b0f19780561e2bdc307732fe6350c9b01284c52d4facc16ee4ca"
SERVER_SHA = "ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979"
EXPECTED_CLIENT_SHA = {
    "baseline": BASELINE_CLIENT_SHA,
    "candidate": CANDIDATE_CLIENT_SHA,
}
EXPECTED_VARIANT = {
    "candidate": {"a": "baseline", "b": "candidate"},
    "placebo": {"a": "baseline", "b": "baseline"},
}


class EvidenceError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def require_int(value, label, positive=False):
    require(type(value) is int, "%s must be an integer" % label)
    if positive:
        require(value > 0, "%s must be positive" % label)
    return value


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key: %s" % key)
        result[key] = value
    return result


def load_json(path):
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text, object_pairs_hook=reject_duplicate_keys)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise EvidenceError("cannot read JSON %s: %s" % (path, error)) from error


def read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise EvidenceError("cannot read %s: %s" % (path, error)) from error


def sha256_file(path):
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as error:
        raise EvidenceError("cannot hash %s: %s" % (path, error)) from error
    return digest.hexdigest()


def safe_child(root, relative):
    path = Path(relative)
    require(not path.is_absolute() and ".." not in path.parts,
            "unsafe raw-relative path: %s" % relative)
    result = root / path
    require(result.is_file(), "missing raw file: %s" % result)
    return result


def derive_rate(trial):
    """Derive MiB/s from raw counts and wall_ns; never read mib_per_second."""
    writers = require_int(trial.get("writers"), "writers", positive=True)
    records = require_int(trial.get("records_per_writer"),
                          "records_per_writer", positive=True)
    wall_ns = require_int(trial.get("wall_ns"), "wall_ns", positive=True)
    return ((writers * records * 16384 / 1048576) * 1e9 / wall_ns), wall_ns


def validate_workload(trial, label):
    require(isinstance(trial, dict), "%s trial must be an object" % label)
    require(trial.get("mode") == "shared", "%s is not shared mode" % label)
    require(trial.get("writers") == 2, "%s writer count is not two" % label)
    require(trial.get("records_per_writer") == 1024,
            "%s record count is not 1024" % label)
    return derive_rate(trial)


def load_trials(path):
    text = read_text(path)
    lines = text.splitlines()
    require(len(lines) == REPS, "%s must contain exactly four records" % path)
    require(all(line.strip() for line in lines), "%s contains a blank record" % path)
    samples = []
    for expected_rep, line in enumerate(lines):
        try:
            record = json.loads(line, object_pairs_hook=reject_duplicate_keys)
        except json.JSONDecodeError as error:
            raise EvidenceError("bad trial JSON in %s: %s" % (path, error)) from error
        require(isinstance(record, dict), "%s record must be an object" % path)
        require(record.get("phase") == "shared", "%s phase is not shared" % path)
        require(record.get("rep") == expected_rep,
                "%s repetition sequence is not 0,1,2,3" % path)
        rate, wall_ns = validate_workload(record.get("trial"),
                                          "%s rep %d" % (path, expected_rep))
        samples.append({"rep": expected_rep, "wall_ns": wall_ns,
                        "rate_mib_per_second": rate})
    return samples


def load_warmup(path):
    record = load_json(path)
    require(isinstance(record, dict), "%s warmup must be one object" % path)
    rate, wall_ns = validate_workload(record, "%s warmup" % path)
    return {"wall_ns": wall_ns, "rate_mib_per_second": rate}


def parse_binary_hashes(path):
    found = {}
    pattern = re.compile(r"^([0-9a-f]{64}) [ *](.+)$")
    for line in read_text(path).splitlines():
        match = pattern.match(line)
        require(match is not None, "malformed sha256 record in %s" % path)
        digest, filename = match.groups()
        name = Path(filename).name
        require(name in ("vbaurfs-client", "vbaurfs-server"),
                "unexpected binary in %s: %s" % (path, name))
        require(name not in found, "duplicate binary in %s: %s" % (path, name))
        found[name] = digest
    require(set(found) == {"vbaurfs-client", "vbaurfs-server"},
            "%s must contain exactly the client and server hashes" % path)
    return found


def retry_total(path):
    total = 0
    matches = 0
    for line in read_text(path).splitlines():
        fields = line.split(",")
        for index, field in enumerate(fields):
            if field != "client.append.retry_before_write":
                continue
            require(index + 2 < len(fields),
                    "truncated retry counter in %s" % path)
            try:
                value = int(fields[index + 2])
            except ValueError as error:
                raise EvidenceError("bad retry counter in %s" % path) from error
            require(value >= 0, "negative retry counter in %s" % path)
            total += value
            matches += 1
    require(matches > 0, "no retry counter record in %s" % path)
    return total


def validate_retry_totals(path, client_a, client_b):
    text = read_text(path)
    require(text.strip(), "%s is empty" % path)
    require(client_a + client_b > 0,
            "%s has no measured append contention" % path)
    modern = re.fullmatch(r"RETRY_TOTALS mode=shared retries=(\d+)\s*", text)
    if modern is not None:
        require(int(modern.group(1)) == client_a + client_b,
                "%s does not match mounted-client counters" % path)
        return
    legacy = re.fullmatch(r"RETRY_TOTALS single=(\d+) shared_same_file=(\d+) separate_files=(\d+)\s*", text)
    require(legacy is not None, "%s has no recognized retry summary" % path)
    require(int(legacy.group(2)) == client_a + client_b,
            "%s does not match mounted-client counters" % path)


def validate_loadavg(path):
    text = read_text(path)
    require("LOADAVG_CAPTURE_COMPLETE\n" in text,
            "incomplete loadavg capture: %s" % path)
    match = re.search(r"^loadavg=([^\n]+)$", text, re.MULTILINE)
    require(match is not None, "missing loadavg value: %s" % path)
    fields = match.group(1).split()
    require(len(fields) == 5, "unexpected /proc/loadavg shape: %s" % path)
    for value in fields[:3]:
        try:
            converted = float(value)
        except ValueError as error:
            raise EvidenceError("bad loadavg value: %s" % path) from error
        require(math.isfinite(converted) and converted >= 0,
                "bad loadavg value: %s" % path)


def pair_delta_sign(delta):
    if delta > 0:
        return "B_FASTER"
    if delta < 0:
        return "B_SLOWER"
    return "TIE"


def summarize_side(arms):
    rates = [sample["rate_mib_per_second"] for arm in arms
             for sample in arm["samples"]]
    require(len(rates) == ARMS_PER_SIDE,
            "expected 36 measured samples per side, got %d" % len(rates))
    return {
        "sample_count": len(rates),
        "median_mib_per_second": statistics.median(rates),
        "range_mib_per_second": {"minimum": min(rates), "maximum": max(rates)},
    }


def evaluate_promotion(candidate_gain_pct, candidate_wins,
                       candidate_median_delta, placebo_max_absolute_delta):
    criteria = {
        "candidate_median_relative_gain_at_least_20_pct":
            candidate_gain_pct >= 20.0,
        "candidate_faster_all_9_pairs": candidate_wins == PAIRS,
        "candidate_median_delta_greater_than_placebo_max_absolute_delta":
            candidate_median_delta > placebo_max_absolute_delta,
    }
    return criteria, all(criteria.values())


def build_analysis(raw_root):
    recipe_path = raw_root / "recipe.json"
    complete_path = raw_root / "driver-complete.json"
    recipe = load_json(recipe_path)
    complete = load_json(complete_path)
    require(recipe.get("schema_version") == 1, "unsupported recipe schema")
    require(recipe.get("pairs_per_series") == PAIRS,
            "recipe does not require nine pairs per series")
    require(recipe.get("measured_repetitions_per_arm") == REPS,
            "recipe does not require four measured repetitions")
    require(recipe.get("warmups_per_arm") == 1,
            "recipe does not require one warmup")
    require(recipe.get("series") == EXPECTED_VARIANT,
            "recipe series variants differ from the fixed design")
    require(recipe.get("execution_order") ==
            {"even_pair": ["a", "b"], "odd_pair": ["b", "a"]},
            "recipe order rule differs from the fixed design")
    require(recipe.get("client_host") == CLIENT_HOST and
            recipe.get("server_host") == SERVER_HOST,
            "recipe lab hosts differ from the qualified workflow")
    port_scheme = recipe.get("port_scheme")
    require(isinstance(port_scheme, dict) and
            port_scheme.get("unique_port_per_arm") is True,
            "per-pair shared-port policy is missing")
    base_port = require_int(port_scheme.get("base"), "port scheme base",
                            positive=True)
    placebo_port_offset = require_int(port_scheme.get("placebo_offset"),
                                      "placebo port offset", positive=True)
    sources = recipe.get("sources")
    require(isinstance(sources, dict), "recipe sources are missing")
    for variant in ("baseline", "candidate"):
        source = sources.get(variant)
        require(isinstance(source, dict), "missing recipe source %s" % variant)
        require(source.get("client_sha256") == EXPECTED_CLIENT_SHA[variant],
                "wrong expected client hash for %s" % variant)
        require(source.get("server_sha256") == SERVER_SHA,
                "wrong expected server hash for %s" % variant)
        require(source.get("path", "").startswith("/"),
                "source path is not absolute for %s" % variant)
    require(complete.get("schema_version") == 1 and
            complete.get("complete") is True and
            complete.get("arms_completed") == 4 * PAIRS and
            complete.get("pairs_per_series") == PAIRS and
            complete.get("measured_repetitions_per_arm") == REPS and
            complete.get("warmups_per_arm") == 1 and
            complete.get("measured_samples_per_series_side") == ARMS_PER_SIDE,
            "driver completion record is absent or inconsistent")

    series_data = {"candidate": {}, "placebo": {}}
    sequence = 0
    for series in ("candidate", "placebo"):
        arms = {"a": [], "b": []}
        for pair in range(PAIRS):
            order = ["a", "b"] if pair % 2 == 0 else ["b", "a"]
            by_side = {}
            for position, side in enumerate(order):
                variant = EXPECTED_VARIANT[series][side]
                pair_rel = "series-%s/pair-%02d" % (series, pair)
                arm_base_rel = "%s/%s-%s" % (pair_rel, side, variant)
                metadata_rel = arm_base_rel + ".execution.json"
                metadata_path = safe_child(raw_root, metadata_rel)
                metadata = load_json(metadata_path)
                require(metadata.get("schema_version") == 1 and
                        metadata.get("sequence") == sequence and
                        metadata.get("series") == series and
                        metadata.get("pair") == pair and
                        metadata.get("side") == side and
                        metadata.get("position_in_pair") == position and
                        metadata.get("variant") == variant,
                        "execution identity/order mismatch at %s" % metadata_rel)
                require(metadata.get("source") == sources[variant]["path"],
                        "execution source mismatch at %s" % metadata_rel)
                expected_hashes = metadata.get("expected_hashes")
                require(expected_hashes ==
                        {"client_sha256": EXPECTED_CLIENT_SHA[variant],
                         "server_sha256": SERVER_SHA},
                        "execution hash identity mismatch at %s" % metadata_rel)
                runner = metadata.get("runner")
                require(isinstance(runner, dict) and
                        runner.get("exit_code") == 0 and
                        runner.get("status") == "completed" and
                        runner.get("validation_error") == "",
                        "runner did not complete at %s" % metadata_rel)
                environment = runner.get("environment")
                require(isinstance(environment, dict) and
                        environment.get("VBAURFS_BENCH_SOURCE") == sources[variant]["path"] and
                        environment.get("VBAURFS_BENCH_MODES") == "shared" and
                        environment.get("VBAURFS_BENCH_REPS") == "4",
                        "runner recipe mismatch at %s" % metadata_rel)
                require(environment.get("VBAURFS_BENCH_RUNTIME") == metadata.get("runtime"),
                        "runtime identity mismatch at %s" % metadata_rel)
                # Preserve the original absolute invocation while allowing an
                # immutable evidence bundle to be verified from another root.
                output_arg = Path(environment.get("VBAURFS_BENCH_OUT", ""))
                recorded_output_parts = Path(metadata.get("raw_dir", "")).parts
                require(output_arg.is_absolute() and bool(recorded_output_parts) and
                        output_arg.parts[-len(recorded_output_parts):] == recorded_output_parts,
                        "raw output argument mismatch at %s" % metadata_rel)
                expected_port = (base_port + 2 * pair + position +
                                 (placebo_port_offset if series == "placebo" else 0))
                require(1024 <= expected_port <= 65535,
                        "pair port is outside the unprivileged range at %s" % metadata_rel)
                require(environment.get("VBAURFS_BENCH_PORT") == str(expected_port) and
                        metadata.get("port") == expected_port,
                        "paired port identity mismatch at %s" % metadata_rel)

                raw_rel = arm_base_rel + ".raw"
                require(metadata.get("raw_dir") == raw_rel,
                        "raw output path mismatch at %s" % metadata_rel)
                raw_dir = raw_root / raw_rel
                require(raw_dir.is_dir(), "missing raw arm directory: %s" % raw_dir)

                required = [
                    "shared.results.jsonl", "shared-client-a.log",
                    "shared-client-b.log", "shared-warmup.json",
                    "lab-identities.txt", "frozen-binary.sha256",
                    "retry-totals.txt", "negative-control.log",
                ]
                raw_paths = {name: safe_child(raw_dir, name) for name in required}
                samples = load_trials(raw_paths["shared.results.jsonl"])
                warmup = load_warmup(raw_paths["shared-warmup.json"])
                negative = read_text(raw_paths["negative-control.log"])
                require("payload byte mismatch" in negative and
                        "NEGATIVE_CONTROL_REJECTED" in negative,
                        "negative control did not reject corruption at %s" % raw_rel)
                hashes = parse_binary_hashes(raw_paths["frozen-binary.sha256"])
                require(hashes == {"vbaurfs-client": EXPECTED_CLIENT_SHA[variant],
                                   "vbaurfs-server": SERVER_SHA},
                        "raw frozen-binary hashes differ at %s" % raw_rel)
                lab_text = read_text(raw_paths["lab-identities.txt"])
                require(SERVER_SHA in lab_text and "vbaurfs-server" in lab_text,
                        "lab server identity is missing at %s" % raw_rel)
                retries_a = retry_total(raw_paths["shared-client-a.log"])
                retries_b = retry_total(raw_paths["shared-client-b.log"])
                require(retries_a > 0 and retries_b > 0,
                        "both mounted clients need nonzero retries at %s" % raw_rel)
                validate_retry_totals(raw_paths["retry-totals.txt"],
                                      retries_a, retries_b)

                loadavg = metadata.get("loadavg")
                require(isinstance(loadavg, dict), "loadavg metadata missing at %s" % metadata_rel)
                loadavg_digests = {}
                for phase in ("start", "end"):
                    require(isinstance(loadavg.get(phase), dict),
                            "missing %s loadavg metadata at %s" % (phase, metadata_rel))
                    for host in (CLIENT_HOST, SERVER_HOST):
                        load_path = safe_child(raw_root, loadavg[phase].get(host, ""))
                        validate_loadavg(load_path)
                        loadavg_digests["%s.%s" % (phase, host)] = sha256_file(load_path)
                require(loadavg.get("end_capture_exit_codes") ==
                        {"client": 0, "server": 0},
                        "end loadavg capture failed at %s" % metadata_rel)

                driver_hashes_path = safe_child(
                    raw_root, metadata.get("driver_executable_sha256", ""))
                driver_hashes = parse_binary_hashes(driver_hashes_path)
                require(driver_hashes == hashes,
                        "driver/raw executable hashes differ at %s" % metadata_rel)
                auxiliary_paths = {
                    "execution": metadata_path,
                    "runner_log": safe_child(
                        raw_root, metadata.get("runner_log", "")),
                    "driver_executable_sha256": driver_hashes_path,
                }
                raw_digests = {name: sha256_file(path)
                               for name, path in raw_paths.items()}
                raw_digests.update({name: sha256_file(path)
                                    for name, path in auxiliary_paths.items()})
                raw_digests.update(loadavg_digests)
                by_side[side] = {
                    "pair": pair,
                    "side": side,
                    "variant": variant,
                    "sequence": sequence,
                    "position_in_pair": position,
                    "samples": samples,
                    "warmup": warmup,
                    "retry_counters": {"client_a": retries_a, "client_b": retries_b},
                    "negative_control_rejected": True,
                    "frozen_binary_sha256": hashes,
                    "raw_sha256": raw_digests,
                }
                sequence += 1
            for side in ("a", "b"):
                arms[side].append(by_side[side])
        series_data[series] = arms

    result = {
        "schema_version": 1,
        "analysis": "bounded 50 microsecond O_APPEND paired confirmation",
        "raw_schema": {
            "series": ["candidate", "placebo"],
            "pairs_per_series": PAIRS,
            "measured_repetitions_per_arm": REPS,
            "samples_per_series_side": ARMS_PER_SIDE,
            "rate_formula": "(writers * records_per_writer * 16384 / 1048576) * 1e9 / wall_ns",
            "helper_mib_per_second_used": False,
            "delta_convention": "B-arm median minus A-arm median; positive means B is faster",
        },
        "source_manifest_sha256": {
            "recipe.json": sha256_file(recipe_path),
            "driver-complete.json": sha256_file(complete_path),
        },
        "series": {},
    }

    for series in ("candidate", "placebo"):
        arms = series_data[series]
        pair_records = []
        for pair in range(PAIRS):
            a_rates = [sample["rate_mib_per_second"]
                       for sample in arms["a"][pair]["samples"]]
            b_rates = [sample["rate_mib_per_second"]
                       for sample in arms["b"][pair]["samples"]]
            a_median = statistics.median(a_rates)
            b_median = statistics.median(b_rates)
            delta = b_median - a_median
            pair_records.append({
                "pair": pair,
                "a_median_mib_per_second": a_median,
                "b_median_mib_per_second": b_median,
                "delta_b_minus_a_mib_per_second": delta,
                "delta_sign": pair_delta_sign(delta),
                "b_relative_gain_pct": (b_median / a_median - 1.0) * 100.0,
            })
        deltas = [record["delta_b_minus_a_mib_per_second"] for record in pair_records]
        a_summary = summarize_side(arms["a"])
        b_summary = summarize_side(arms["b"])
        relative_gain = ((b_summary["median_mib_per_second"] /
                          a_summary["median_mib_per_second"] - 1.0) * 100.0)
        result["series"][series] = {
            "a": a_summary,
            "b": b_summary,
            "median_relative_gain_pct": relative_gain,
            "paired_median_delta_mib_per_second": statistics.median(deltas),
            "median_absolute_pair_delta_mib_per_second": statistics.median(
                [abs(delta) for delta in deltas]),
            "max_absolute_pair_delta_mib_per_second": max(abs(delta) for delta in deltas),
            "b_faster_pair_count": sum(delta > 0 for delta in deltas),
            "pairs": pair_records,
            "arms": arms,
        }

    candidate = result["series"]["candidate"]
    placebo = result["series"]["placebo"]
    candidate_gain = candidate["median_relative_gain_pct"]
    candidate_wins = candidate["b_faster_pair_count"]
    candidate_median_delta = candidate["paired_median_delta_mib_per_second"]
    placebo_max_delta = placebo["max_absolute_pair_delta_mib_per_second"]
    criteria, qualifies = evaluate_promotion(
        candidate_gain, candidate_wins, candidate_median_delta, placebo_max_delta)
    result["promotion"] = {
        "criterion_fixed_before_results": True,
        "criteria": criteria,
        "qualifying_gain_demonstrated": qualifies,
        "decision": ("qualifying gain demonstrated for this paired run" if qualifies
                     else "no demonstrated qualifying gain"),
        "observed": {
            "candidate_median_relative_gain_pct": candidate_gain,
            "candidate_pair_wins": candidate_wins,
            "candidate_median_delta_mib_per_second": candidate_median_delta,
            "placebo_max_absolute_delta_mib_per_second": placebo_max_delta,
        },
        "required": {
            "candidate_median_relative_gain_pct_minimum": 20.0,
            "candidate_pair_wins": 9,
            "candidate_median_delta_strictly_greater_than_placebo_max_absolute_delta": True,
        },
    }
    result["scope"] = {
        "confidence_intervals_reported": False,
        "universal_throughput_claim": False,
        "earlier_exploratory_blocks_included": False,
        "note": "Only these paired shared-mode measurements inform the decision.",
    }
    return result


def render_summary(result):
    lines = [
        "PAIRED O_APPEND CONFIRMATION ANALYSIS",
        "Rates are derived from raw counts/wall_ns; helper mib_per_second is ignored.",
        "Each side has 36 measured samples (9 pairs x 4 repetitions).",
        "Pair delta = B-arm median - A-arm median; positive means B is faster.",
        "Candidate: A=baseline 1 ms, B=candidate 50 us. Placebo: A=B=baseline.",
        "",
    ]
    for series, title in (("candidate", "CANDIDATE SERIES"),
                          ("placebo", "PLACEBO SERIES")):
        data = result["series"][series]
        lines.append(title)
        for side in ("a", "b"):
            side_data = data[side]
            value_range = side_data["range_mib_per_second"]
            lines.append(
                "  %s: median %.9f MiB/s; range [%.9f, %.9f] MiB/s; n=%d" %
                (side.upper(), side_data["median_mib_per_second"],
                 value_range["minimum"], value_range["maximum"],
                 side_data["sample_count"]))
        lines.append("  B median/A median - 1: %.9f%%" %
                     data["median_relative_gain_pct"])
        lines.append("  Pair deltas (MiB/s):")
        for pair in data["pairs"]:
            lines.append(
                "    pair %d: A %.9f; B %.9f; delta %+.9f; %s" %
                (pair["pair"], pair["a_median_mib_per_second"],
                 pair["b_median_mib_per_second"],
                 pair["delta_b_minus_a_mib_per_second"], pair["delta_sign"]))
        lines.append("  Median per-pair delta: %+.9f MiB/s" %
                     data["paired_median_delta_mib_per_second"])
        lines.append("  Median absolute per-pair delta: %.9f MiB/s" %
                     data["median_absolute_pair_delta_mib_per_second"])
        lines.append("  Max absolute per-pair delta: %.9f MiB/s" %
                     data["max_absolute_pair_delta_mib_per_second"])
        lines.append("  B-faster pairs: %d/9" % data["b_faster_pair_count"])
        lines.append("")

    promotion = result["promotion"]
    observed = promotion["observed"]
    criteria = promotion["criteria"]
    lines.extend([
        "PROMOTION CRITERIA (fixed before results)",
        "  Candidate median relative gain >= 20%%: observed %.9f%%; %s" %
        (observed["candidate_median_relative_gain_pct"],
         "MET" if criteria["candidate_median_relative_gain_at_least_20_pct"] else "NOT MET"),
        "  Candidate faster 9/9 pairs: observed %d/9; %s" %
        (observed["candidate_pair_wins"],
         "MET" if criteria["candidate_faster_all_9_pairs"] else "NOT MET"),
        "  Candidate median delta > placebo max absolute delta: observed %+.9f > %.9f; %s" %
        (observed["candidate_median_delta_mib_per_second"],
         observed["placebo_max_absolute_delta_mib_per_second"],
         "MET" if criteria["candidate_median_delta_greater_than_placebo_max_absolute_delta"]
         else "NOT MET"),
        "PROMOTION_DECISION %s" % promotion["decision"],
        "",
        "Scope: only these paired shared-mode runs; earlier exploratory blocks are excluded.",
        "No confidence intervals or universal throughput claims are made.",
        "Analysis hashes: paired-analysis.sha256 (written after both analysis files were closed).",
        "",
    ])
    return "\n".join(lines)


def main(argv):
    if len(argv) > 2 or (len(argv) == 2 and argv[1] in ("-h", "--help")):
        if len(argv) == 2:
            print(__doc__.strip())
            return 0
        raise EvidenceError("usage: analyze-paired-results.py [FINAL_RAW_DIRECTORY]")
    script_dir = Path(__file__).resolve().parent
    raw_root = (Path(argv[1]) if len(argv) == 2
                else script_dir / "paired-confirmation-raw")
    try:
        raw_root = raw_root.resolve(strict=True)
    except OSError as error:
        raise EvidenceError("raw directory does not resolve: %s" % error) from error
    require(raw_root.is_dir(), "raw input is not a directory: %s" % raw_root)
    output_dir = raw_root.with_name(raw_root.name + "-analysis")
    require(not output_dir.exists() and not output_dir.is_symlink(),
            "refusing existing analysis output: %s" % output_dir)

    result = build_analysis(raw_root)
    summary = render_summary(result)
    summary.encode("ascii")
    analysis_text = json.dumps(result, indent=2, sort_keys=True,
                               ensure_ascii=True, allow_nan=False) + "\n"
    output_dir.mkdir()
    analysis_path = output_dir / "paired-analysis.json"
    summary_path = output_dir / "analysis-summary.txt"
    manifest_path = output_dir / "paired-analysis.sha256"
    with analysis_path.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(analysis_text)
    with summary_path.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(summary)
    # Both files are closed here. No active log is included in this hash walk.
    manifest = "".join("%s  %s\n" % (sha256_file(path), path.name)
                       for path in (analysis_path, summary_path))
    with manifest_path.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(manifest)
    sys.stdout.write(summary)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except EvidenceError as error:
        print("PAIRED_ANALYSIS_ERROR %s" % error, file=sys.stderr)
        sys.exit(1)
