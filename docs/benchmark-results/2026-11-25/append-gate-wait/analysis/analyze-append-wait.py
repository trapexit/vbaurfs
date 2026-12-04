#!/usr/bin/env python3
"""Validate and analyze the append-wait paired raw corpus (stdlib only)."""

import argparse
import csv
import datetime as dt
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
from fractions import Fraction

SCHEMA_VERSION = 2
SERIES = ("candidate", "placebo")
MODES = ("shared", "single")
PAIRS = 9
REPS = 4
WARMUPS = 1
ARMS = 36
EXPECTED_HASHES = {
    "baseline": {
        "client_sha256": "2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d",
        "server_sha256": "596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1",
    },
    "candidate": {
        "client_sha256": "2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d",
        "server_sha256": "737bb35ea940b7bf1d9cfe89038a4430941bd6736e6b6ffba1fd563ef05de06c",
    },
}
EXPECTED_CLIENT = EXPECTED_HASHES["baseline"]["client_sha256"]
VARIANT_FOR = {
    ("candidate", "a"): "baseline",
    ("candidate", "b"): "candidate",
    ("placebo", "a"): "baseline",
    ("placebo", "b"): "baseline",
}
METRIC_HEADER = "# type,name,count,total,min,max"
SERVER_COUNTERS = (
    "server.write.append_gate.waits",
    "server.write.append_gate.timeouts",
    "server.write.retry_before_write",
    "server.frontend.inline_requests",
)
CLIENT_BUSY_COUNTER = "client.append.retry_before_write"


class AnalysisError(Exception):
    """The raw corpus is absent, partial, malformed, or lacks a proof."""


def require(condition, message):
    if not condition:
        raise AnalysisError(message)


def is_plain_int(value):
    return type(value) is int


def require_int(value, where, positive=False):
    require(is_plain_int(value), where + " must be an integer")
    if positive:
        require(value > 0, where + " must be positive")
    return value


def require_keys(record, keys, where):
    require(type(record) is dict, where + " must be a JSON object")
    expected = set(keys)
    actual = set(record)
    require(actual == expected,
            where + " keys differ: missing=" + repr(sorted(expected - actual)) +
            " extra=" + repr(sorted(actual - expected)))


def read_ascii(path):
    try:
        return path.read_text(encoding="ascii")
    except FileNotFoundError:
        raise AnalysisError("missing required file: " + str(path))
    except (UnicodeError, OSError) as error:
        raise AnalysisError("cannot read " + str(path) + ": " + str(error))


def load_json(path):
    text = read_ascii(path)

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError("non-finite JSON number: " + value)

    try:
        return json.loads(text, object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    except (ValueError, TypeError) as error:
        raise AnalysisError("malformed JSON " + str(path) + ": " + str(error))


def relative_file(root, relative, where):
    require(type(relative) is str and relative, where + " must be a relative path")
    pure = PurePosixPath(relative)
    require(not pure.is_absolute() and ".." not in pure.parts and "." not in pure.parts,
            where + " is not a clean relative path: " + repr(relative))
    return root.joinpath(*pure.parts)


def median(values):
    require(len(values) > 0, "internal empty median input")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def rate_fraction(writers, wall_ns):
    # This is the only rate calculation. The helper's printed rate is ignored.
    return Fraction(writers * 1024 * 16384 * 1_000_000_000,
                    1_048_576 * wall_ns)


def decimal_text(value, places=12):
    scaled_numerator = value.numerator * (10 ** places)
    quotient, remainder = divmod(scaled_numerator, value.denominator)
    twice = remainder * 2
    if twice > value.denominator or (twice == value.denominator and quotient % 2):
        quotient += 1
    negative = quotient < 0
    digits = str(abs(quotient)).rjust(places + 1, "0")
    whole = digits[:-places] if places else digits
    fraction = digits[-places:] if places else ""
    text = whole + ("." + fraction if fraction else "")
    text = text.rstrip("0").rstrip(".") if "." in text else text
    if text in ("", "-0"):
        text = "0"
    return ("-" if negative and text != "0" else "") + text


def exact_number(value):
    require(type(value) is Fraction, "internal non-Fraction output")
    return {
        "fraction": (str(value.numerator) if value.denominator == 1 else
                     str(value.numerator) + "/" + str(value.denominator)),
        "decimal": decimal_text(value),
    }


def parse_metrics(path):
    lines = read_ascii(path).splitlines()
    require(lines.count(METRIC_HEADER) == 1,
            "metrics file must have exactly one schema header: " + str(path))
    snapshots = [line for line in lines
                 if line.startswith("# vbaurfs metrics snapshot ")]
    require(len(snapshots) == 1,
            "metrics file must have exactly one snapshot comment: " + str(path))
    try:
        rows = list(csv.reader(lines))
    except csv.Error as error:
        raise AnalysisError("malformed metrics CSV " + str(path) + ": " + str(error))
    metrics = {}
    for row in rows:
        if not row or (row[0].startswith("#")):
            continue
        require(len(row) == 6,
                "metrics row must have six fields in " + str(path) + ": " + repr(row))
        kind, name = row[0], row[1]
        require(kind in ("counter", "summary"),
                "unsupported metric type in " + str(path) + ": " + repr(kind))
        require(bool(name), "empty metric name in " + str(path))
        require(name not in metrics, "duplicate metric " + name + " in " + str(path))
        values = []
        for field, value in zip(("count", "total", "min", "max"), row[2:]):
            require(re.fullmatch(r"[0-9]+", value) is not None,
                    "non-integer " + field + " for " + name + " in " + str(path))
            values.append(int(value))
        metrics[name] = {"type": kind, "count": values[0], "total": values[1],
                         "min": values[2], "max": values[3]}
    for name, metric in metrics.items():
        if name in SERVER_COUNTERS or name == CLIENT_BUSY_COUNTER:
            require(metric["type"] == "counter",
                    "target metric is not a counter: " + name + " in " + str(path))
    return metrics


def counter_value(metrics, name):
    # A missing counter is a legitimate zero in this frozen schema.
    return metrics[name]["total"] if name in metrics else 0


def validate_trial(record, mode, where):
    require_keys(record, ("mode", "writers", "records_per_writer", "wall_ns",
                          "mib_per_second"), where)
    require(record["mode"] == mode, where + " has wrong mode")
    expected_writers = 2 if mode == "shared" else 1
    require_int(record["writers"], where + ".writers")
    require(record["writers"] == expected_writers, where + " has wrong writer count")
    require_int(record["records_per_writer"], where + ".records_per_writer")
    require(record["records_per_writer"] == 1024,
            where + " must use 1024 records per writer")
    require_int(record["wall_ns"], where + ".wall_ns", positive=True)
    printed = record["mib_per_second"]
    require(type(printed) in (int, float),
            where + ".mib_per_second must be numeric and not boolean")
    require(math.isfinite(printed), where + ".mib_per_second must be finite")
    wall_ns = record["wall_ns"]
    return {
        "wall_ns": wall_ns,
        "rate": rate_fraction(expected_writers, wall_ns),
        "writers": expected_writers,
        "records_per_writer": 1024,
    }


def validate_result_file(path, mode):
    lines = read_ascii(path).splitlines()
    require(len(lines) == REPS,
            "expected exactly four measured records in " + str(path))
    trials = []
    seen = set()
    for index, line in enumerate(lines):
        try:
            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate JSON key: " + key)
                    result[key] = value
                return result

            def reject_constant(value):
                raise ValueError("non-finite JSON number: " + value)

            wrapper = json.loads(line, object_pairs_hook=unique_object,
                                 parse_constant=reject_constant)
        except (ValueError, TypeError) as error:
            raise AnalysisError("malformed JSONL " + str(path) + " line " +
                                str(index + 1) + ": " + str(error))
        where = str(path) + " line " + str(index + 1)
        require_keys(wrapper, ("phase", "rep", "trial"), where)
        require(wrapper["phase"] == mode, where + " has wrong phase")
        require_int(wrapper["rep"], where + ".rep")
        rep = wrapper["rep"]
        require(rep not in seen, "duplicate rep in " + str(path) + ": " + str(rep))
        seen.add(rep)
        trial = validate_trial(wrapper["trial"], mode, where + ".trial")
        trial["rep"] = rep
        trials.append(trial)
    require(seen == set(range(REPS)),
            "reps must be exactly 0..3 in " + str(path))
    trials.sort(key=lambda trial: trial["rep"])
    return trials


def validate_backend_verify(path, mode, suffix):
    lines = read_ascii(path).splitlines()
    matching = [line for line in lines if line.startswith("VERIFY_OK ")]
    require(len(matching) == 1 and len(lines) == 1,
            "expected exactly one VERIFY_OK line in " + str(path))
    expected_name = "vbaurfs-probe-" + mode + "-" + suffix
    require(PurePosixPath(matching[0][len("VERIFY_OK "):]).name == expected_name,
            "VERIFY_OK names the wrong payload in " + str(path))


def parse_retry_totals(path, computed):
    lines = read_ascii(path).splitlines()
    require(len(lines) == len(MODES), "retry-totals must have two lines: " + str(path))
    for line, mode in zip(lines, MODES):
        match = re.fullmatch(r"RETRY_TOTALS mode=(shared|single) retries=([0-9]+)", line)
        require(match is not None and match.group(1) == mode,
                "malformed retry-totals row in " + str(path) + ": " + repr(line))
        require(int(match.group(2)) == computed[mode],
                "retry-totals disagrees with client CSV for " + mode + " in " + str(path))


def parse_ini(path):
    values = {}
    for line in read_ascii(path).splitlines():
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        require("=" in line, "malformed server-config.ini row in " + str(path))
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        require(bool(key) and key not in values,
                "empty/duplicate server config key in " + str(path) + ": " + key)
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        else:
            require('"' not in value, "unbalanced quotes in " + str(path))
        values[key] = value
    return values


def validate_loadavg(path, host, phase):
    lines = read_ascii(path).splitlines()
    require("host=" + host in lines and "phase=" + phase in lines and
            lines.count("LOADAVG_CAPTURE_COMPLETE") == 1,
            "incomplete or misbound loadavg receipt: " + str(path))
    require(len(lines) == 4, "unexpected loadavg receipt content: " + str(path))
    load_lines = [line for line in lines if line.startswith("loadavg=")]
    require(len(load_lines) == 1, "missing loadavg sample in " + str(path))
    fields = load_lines[0][len("loadavg="):].split()
    require(len(fields) == 5, "malformed loadavg sample in " + str(path))
    try:
        loads = [float(value) for value in fields[:3]]
    except ValueError:
        raise AnalysisError("malformed load averages in " + str(path))
    require(all(math.isfinite(value) and value >= 0 for value in loads),
            "non-finite loadavg sample in " + str(path))
    require(re.fullmatch(r"[0-9]+/[0-9]+", fields[3]) is not None and
            fields[4].isdigit(), "malformed loadavg tail in " + str(path))


def parse_utc(value, where):
    require(type(value) is str, where + " must be a UTC timestamp")
    try:
        parsed = dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise AnalysisError("malformed UTC timestamp at " + where + ": " + repr(value))
    return parsed.replace(tzinfo=dt.timezone.utc)


def validate_sha_file(path, source, expected_server, where):
    rows = []
    for line in read_ascii(path).splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        require(match is not None, "malformed SHA256 row in " + str(path))
        rows.append((match.group(1), match.group(2)))
    expected = {
        source + "/build/vbaurfs-client": EXPECTED_CLIENT,
        source + "/build/vbaurfs-server": expected_server,
    }
    require(len(rows) == 2 and dict((name, digest) for digest, name in rows) == expected,
            where + " does not contain exactly the authoritative client/server hashes: " +
            str(path))
    return rows


def trial_view(trial, include_rep=True):
    result = {}
    if include_rep:
        result["rep"] = trial["rep"]
    result.update({
        "wall_ns": trial["wall_ns"],
        "writers": trial["writers"],
        "records_per_writer": trial["records_per_writer"],
        "recomputed_mib_per_second": exact_number(trial["rate"]),
    })
    return result


def validate_recipe(root):
    recipe_path = root / "recipe.json"
    recipe = load_json(recipe_path)
    require_int(recipe.get("schema_version"), "recipe.schema_version")
    require(recipe["schema_version"] == SCHEMA_VERSION, "recipe schema_version must be 2")
    require(recipe.get("driver") == "run-append-wait-paired.sh", "wrong paired driver")
    for key, expected in (("pairs_per_series", PAIRS),
                          ("measured_repetitions_per_mode", REPS),
                          ("warmups_per_mode", WARMUPS)):
        require_int(recipe.get(key), "recipe." + key)
        require(recipe[key] == expected, "recipe has wrong " + key)
    require(recipe.get("series") == {
        "candidate": {"a": "baseline", "b": "candidate"},
        "placebo": {"a": "baseline", "b": "baseline"},
    }, "recipe side semantics differ")
    require(recipe.get("delta_convention") == "B-arm median minus A-arm median",
            "recipe delta convention differs")
    require(recipe.get("execution_order") == {
        "even_pair": ["a", "b"], "odd_pair": ["b", "a"]
    }, "recipe execution order differs")
    require(recipe.get("runner_environment") == {
        "VBAURFS_BENCH_MODES": "shared single", "VBAURFS_BENCH_REPS": REPS
    }, "recipe runner environment differs")
    require(type(recipe.get("runner_sha256")) is str and
            re.fullmatch(r"[0-9a-f]{64}", recipe["runner_sha256"]) is not None,
            "recipe has invalid runner hash")
    sources = recipe.get("sources")
    require(type(sources) is dict and set(sources) == {"baseline", "candidate"},
            "recipe sources are incomplete")
    for variant in ("baseline", "candidate"):
        source = sources[variant]
        require(type(source) is dict, "recipe source must be an object for " + variant)
        require(type(source.get("path")) is str and os.path.isabs(source["path"]),
                "recipe source path must be absolute for " + variant)
        require(source.get("client_sha256") == EXPECTED_HASHES[variant]["client_sha256"] and
                source.get("server_sha256") == EXPECTED_HASHES[variant]["server_sha256"],
                "recipe has non-authoritative " + variant + " binary hashes")
    require(type(recipe.get("client_host")) is str and recipe["client_host"] and
            type(recipe.get("server_host")) is str and recipe["server_host"],
            "recipe lab host identities are missing")
    ports = recipe.get("port_scheme")
    require(type(ports) is dict and is_plain_int(ports.get("base")) and
            is_plain_int(ports.get("placebo_offset")) and
            ports.get("unique_port_per_arm") is True,
            "recipe port scheme is incomplete")
    criterion = recipe.get("promotion_criterion_fixed_before_results")
    require(type(criterion) is dict and
            criterion.get("candidate_median_relative_gain_pct_minimum") == 1.5 and
            criterion.get("candidate_pair_wins_required") == 8 and
            criterion.get("candidate_median_delta_strictly_greater_than_placebo_max_absolute_delta") is True and
            criterion.get("candidate_busy_retry_reduction_pct_minimum") == 90.0 and
            criterion.get("single_mode_within_placebo_bound") is True and
            criterion.get("candidate_server_append_gate_wait_must_fire") is True,
            "recipe promotion gates differ from the frozen criteria")
    return recipe


def validate_driver_complete(root):
    path = root / "driver-complete.json"
    record = load_json(path)
    required = {
        "schema_version": SCHEMA_VERSION,
        "complete": True,
        "series": list(SERIES),
        "pairs_per_series": PAIRS,
        "measured_repetitions_per_mode": REPS,
        "warmups_per_mode": WARMUPS,
        "arms_completed": ARMS,
        "modes": list(MODES),
        "measured_samples_per_series_side_per_mode": 36,
        "measured_samples_per_series_side": 72,
        "server_metrics_scope": "one final snapshot covering both modes",
    }
    for key, expected in required.items():
        if key in ("schema_version", "pairs_per_series", "measured_repetitions_per_mode",
                   "warmups_per_mode", "arms_completed",
                   "measured_samples_per_series_side_per_mode",
                   "measured_samples_per_series_side"):
            require_int(record.get(key), "driver-complete." + key)
        require(record.get(key) == expected,
                "driver-complete.json has wrong/missing " + key)
    require(type(record["complete"]) is bool and record["complete"],
            "driver completion marker must be boolean true")


def validate_arm(root, recipe, series, pair, side, position):
    variant = VARIANT_FOR[(series, side)]
    base_relative = PurePosixPath("series-" + series, "pair-%02d" % pair,
                                  side + "-" + variant)
    base = root.joinpath(*base_relative.parts)
    metadata_path = Path(str(base) + ".execution.json")
    metadata = load_json(metadata_path)
    where = "arm %s pair %02d side %s" % (series, pair, side)
    require_int(metadata.get("schema_version"), where + ".schema_version")
    require(metadata["schema_version"] == SCHEMA_VERSION, where + " schema must be 2")
    require(metadata.get("series") == series and metadata.get("side") == side and
            metadata.get("variant") == variant,
            where + " has inconsistent series/side/variant")
    require_int(metadata.get("pair"), where + ".pair")
    require(metadata["pair"] == pair, where + " has wrong pair")
    require_int(metadata.get("position_in_pair"), where + ".position_in_pair")
    require(metadata["position_in_pair"] == position, where + " has wrong execution position")
    expected_side = "a" if (pair % 2 == 0) == (position == 0) else "b"
    require(side == expected_side, where + " violates alternating execution order")
    expected_sequence = (SERIES.index(series) * PAIRS + pair) * 2 + position
    require_int(metadata.get("sequence"), where + ".sequence")
    require(metadata["sequence"] == expected_sequence,
            where + " has wrong sequence; expected " + str(expected_sequence))
    raw_dir = "series-%s/pair-%02d/%s-%s.raw" % (series, pair, side, variant)
    runner_log = "series-%s/pair-%02d/%s-%s.runner.log" % (series, pair, side, variant)
    driver_hash = "series-%s/pair-%02d/%s-%s.driver-executable.sha256" % (
        series, pair, side, variant)
    require(metadata.get("raw_dir") == raw_dir and
            metadata.get("runner_log") == runner_log and
            metadata.get("driver_executable_sha256") == driver_hash,
            where + " raw/runner/hash paths do not match the frozen layout")
    raw_path = relative_file(root, raw_dir, where + ".raw_dir")
    require(raw_path.is_dir(), "missing per-arm raw directory: " + str(raw_path))
    runner_path = relative_file(root, runner_log, where + ".runner_log")

    source = recipe["sources"][variant]["path"]
    require(metadata.get("source") == source, where + " has wrong source side")
    expected_server = EXPECTED_HASHES[variant]["server_sha256"]
    require(metadata.get("expected_hashes") == {
        "client_sha256": EXPECTED_CLIENT, "server_sha256": expected_server
    }, where + " has wrong expected binary hashes")
    expect_wait = variant == "candidate"
    require(metadata.get("expected_server_append_wait") is expect_wait,
            where + " has wrong expected_server_append_wait")
    runner = metadata.get("runner")
    require(type(runner) is dict, where + " runner metadata is missing")
    require(runner.get("path") == recipe.get("runner"), where + " has wrong runner path")
    require_int(runner.get("exit_code"), where + ".runner.exit_code")
    require(runner.get("status") == "completed" and runner.get("exit_code") == 0 and
            runner.get("validation_error") == "",
            where + " runner is not cleanly completed: " +
            repr(runner.get("validation_error")))

    expected_port = (recipe["port_scheme"]["base"] + 2 * pair + position +
                     (recipe["port_scheme"]["placebo_offset"] if series == "placebo" else 0))
    require_int(metadata.get("port"), where + ".port")
    require(metadata["port"] == expected_port, where + " has wrong unique port")
    require(type(metadata.get("runtime")) is str and
            metadata["runtime"].startswith("/dev/shm/") and
            ".." not in PurePosixPath(metadata["runtime"]).parts,
            where + " has invalid fresh runtime identity")
    environment = runner.get("environment")
    require(type(environment) is dict, where + " runner environment is missing")
    expected_environment = {
        "VBAURFS_BENCH_SOURCE": source,
        "VBAURFS_BENCH_RUNTIME": metadata["runtime"],
        "VBAURFS_BENCH_MODES": "shared single",
        "VBAURFS_BENCH_REPS": "4",
        "VBAURFS_BENCH_PORT": str(expected_port),
        "VBAURFS_BENCH_EXPECT_APPEND_WAIT": "1" if expect_wait else "0",
    }
    for key, expected in expected_environment.items():
        require(environment.get(key) == expected,
                where + " runner environment " + key + " differs")
    out_environment = environment.get("VBAURFS_BENCH_OUT")
    expected_parts = PurePosixPath(raw_dir).parts
    require(type(out_environment) is str and
            PurePosixPath(out_environment).is_absolute() and
            PurePosixPath(out_environment).parts[-len(expected_parts):] == expected_parts,
            where + " runner output is not the declared per-arm raw directory")

    started = parse_utc(metadata.get("started_utc"), where + ".started_utc")
    ended = parse_utc(metadata.get("ended_utc"), where + ".ended_utc")
    require(started <= ended, where + " ends before it starts")
    client_host = recipe["client_host"]
    server_host = recipe["server_host"]
    loadavg = metadata.get("loadavg")
    require(type(loadavg) is dict, where + " loadavg metadata is missing")
    end_codes = loadavg.get("end_capture_exit_codes")
    require(type(end_codes) is dict and set(end_codes) == {"client", "server"},
            where + " end load capture status keys are missing")
    for host_kind in ("client", "server"):
        require_int(end_codes[host_kind], where + ".end_capture_exit_codes." + host_kind)
        require(end_codes[host_kind] == 0,
                where + " end " + host_kind + " load capture return code is nonzero")
    for phase in ("start", "end"):
        phase_record = loadavg.get(phase)
        require(type(phase_record) is dict, where + " missing " + phase + " load metadata")
        for host_kind, host in (("client", client_host), ("server", server_host)):
            expected_relative = ("%s.load-%s.%s.txt" % (str(base_relative), phase, host))
            require(phase_record.get(host) == expected_relative,
                    where + " has wrong " + phase + " " + host_kind + " load path")
            validate_loadavg(relative_file(root, expected_relative,
                                           where + "." + phase + " load receipt"),
                             host, phase)

    runner_lines = read_ascii(runner_path).splitlines()
    require(any(line.startswith("CONCURRENT_BASELINE_COMPLETE ") for line in runner_lines),
            where + " runner log lacks CONCURRENT_BASELINE_COMPLETE")
    for mode in MODES:
        require("PHASE_COMPLETE " + mode in runner_lines,
                where + " runner log lacks PHASE_COMPLETE " + mode)
    stop_lines = read_ascii(raw_path / "server-stop.log").splitlines()
    require(sum(line.startswith("OWNED_SERVER_STOPPED ") for line in stop_lines) == 1,
            where + " lacks unique OWNED_SERVER_STOPPED proof")

    frozen = raw_path / "frozen-binary.sha256"
    validate_sha_file(frozen, source, expected_server, "frozen-binary")
    driver_frozen = relative_file(root, driver_hash, where + ".driver_executable_sha256")
    require(read_ascii(driver_frozen) == read_ascii(frozen),
            where + " driver and runner binary identity receipts differ")
    lab_rows = []
    for line in read_ascii(raw_path / "lab-identities.txt").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if match:
            lab_rows.append((match.group(1), match.group(2)))
    remote_server_path = metadata["runtime"] + ".server/vbaurfs-server"
    remote_matches = [digest for digest, name in lab_rows if name == remote_server_path]
    require(remote_matches == [expected_server],
            where + " lab-identities lacks the correct remote per-side server hash")

    ip_lines = read_ascii(raw_path / "server-ip.txt").splitlines()
    require(len(ip_lines) == 1, where + " server-ip.txt must have one address")
    try:
        server_ip = ipaddress.ip_address(ip_lines[0])
    except ValueError:
        raise AnalysisError(where + " has invalid server IPv4")
    require(server_ip.version == 4, where + " server-ip is not IPv4")
    config = parse_ini(raw_path / "server-config.ini")
    require(config.get("workers") == "16", where + " server workers is not 16")
    require(config.get("listen") == str(server_ip) + ":" + str(expected_port) and
            not str(server_ip).startswith("0.0.0.0"),
            where + " listen does not match resolved server IPv4/port")

    modes = {}
    client_retries = {}
    for mode in MODES:
        trials = validate_result_file(raw_path / (mode + ".results.jsonl"), mode)
        warmup = validate_trial(load_json(raw_path / (mode + "-warmup.json")),
                                mode, str(raw_path / (mode + "-warmup.json")))
        for suffix in ("warm", "0", "1", "2", "3"):
            validate_backend_verify(
                raw_path / ("vbaurfs-probe-" + mode + "-" + suffix + ".backend-verify.txt"),
                mode, suffix)
        retry_sum = 0
        for client_side in ("a", "b"):
            metrics = parse_metrics(raw_path / (mode + "-client-" + client_side + ".log"))
            retry_sum += counter_value(metrics, CLIENT_BUSY_COUNTER)
        client_retries[mode] = retry_sum
        modes[mode] = {
            "trials": trials,
            "warmup": warmup,
            "median": median([trial["rate"] for trial in trials]),
        }
        require(len(warmup) > 0 and WARMUPS == 1, "internal warmup dimension error")
    parse_retry_totals(raw_path / "retry-totals.txt", client_retries)
    if not expect_wait:
        require(client_retries["shared"] > 0,
                where + " control shared client busy retries are not positive")

    negative_lines = read_ascii(raw_path / "negative-control.log").splitlines()
    require("NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch" in negative_lines and
            any("payload byte mismatch" in line for line in negative_lines),
            where + " lacks negative-control payload mismatch rejection proof")

    server_metrics = parse_metrics(raw_path / "server-metrics.csv")
    counters = {name: counter_value(server_metrics, name) for name in SERVER_COUNTERS}
    if expect_wait:
        require(counters["server.write.append_gate.waits"] > 0,
                where + " candidate append_gate.waits did not engage")
        validation_lines = read_ascii(raw_path / "server-wait-validation.txt").splitlines()
        require(validation_lines == [
            "APPEND_WAIT_ENGAGED waits=" + str(counters["server.write.append_gate.waits"])
        ], where + " lacks matching driver-generated server-wait-validation.txt")
    else:
        require(counters["server.write.append_gate.waits"] == 0,
                where + " control unexpectedly engaged append_gate.waits")

    return {
        "series": series,
        "pair": pair,
        "side": side,
        "position_in_pair": position,
        "sequence": expected_sequence,
        "variant": variant,
        "port": expected_port,
        "runtime": metadata["runtime"],
        "started_utc": metadata["started_utc"],
        "ended_utc": metadata["ended_utc"],
        "started_datetime": started,
        "ended_datetime": ended,
        "modes": modes,
        "client_retries": client_retries,
        "server_counters": counters,
    }


def pooled_median(arms, series, side, mode):
    rates = [trial["rate"] for arm in arms
             if arm["series"] == series and arm["side"] == side
             for trial in arm["modes"][mode]["trials"]]
    require(len(rates) == 36, "internal pooled sample count is not 36")
    return median(rates)


def arm_view(arm):
    modes = {}
    for mode in MODES:
        data = arm["modes"][mode]
        modes[mode] = {
            "writers": 2 if mode == "shared" else 1,
            "records_per_writer": 1024,
            "warmup": trial_view(data["warmup"], include_rep=False),
            "trials": [trial_view(trial) for trial in data["trials"]],
            "median_mib_per_second": exact_number(data["median"]),
        }
    return {
        "series": arm["series"],
        "pair": arm["pair"],
        "side": arm["side"],
        "position_in_pair": arm["position_in_pair"],
        "sequence": arm["sequence"],
        "variant": arm["variant"],
        "port": arm["port"],
        "runtime": arm["runtime"],
        "started_utc": arm["started_utc"],
        "ended_utc": arm["ended_utc"],
        "modes": modes,
        "client_retry_before_write": arm["client_retries"],
        "server_counters_both_modes": arm["server_counters"],
    }


def build_analysis(root):
    validate_driver_complete(root)
    recipe = validate_recipe(root)
    arms = []
    for series in SERIES:
        for pair in range(PAIRS):
            order = ("a", "b") if pair % 2 == 0 else ("b", "a")
            for position, side in enumerate(order):
                arms.append(validate_arm(root, recipe, series, pair, side, position))
    require(len(arms) == ARMS and len({arm["sequence"] for arm in arms}) == ARMS and
            {arm["sequence"] for arm in arms} == set(range(ARMS)),
            "sequence must contain 0..35 exactly once")
    require(len({arm["port"] for arm in arms}) == ARMS,
            "ports are not unique across all 36 arms")
    require(len({arm["runtime"] for arm in arms}) == ARMS,
            "runtimes are not unique across all 36 arms")
    for previous, current in zip(arms, arms[1:]):
        require(previous["ended_datetime"] <= current["started_datetime"],
                "arm timestamps do not prove sequential fresh execution at sequence " +
                str(current["sequence"]))
    expected_execution_files = {
        str(root / ("series-%s/pair-%02d/%s-%s.execution.json" %
                    (arm["series"], arm["pair"], arm["side"], arm["variant"])))
        for arm in arms
    }
    actual_execution_files = {str(path) for path in root.rglob("*.execution.json")}
    require(actual_execution_files == expected_execution_files,
            "unexpected or missing per-arm execution metadata files")

    pair_comparisons = []
    deltas = {(series, mode): [] for series in SERIES for mode in MODES}
    for series in SERIES:
        for pair in range(PAIRS):
            arm_a = next(arm for arm in arms if arm["series"] == series and
                         arm["pair"] == pair and arm["side"] == "a")
            arm_b = next(arm for arm in arms if arm["series"] == series and
                         arm["pair"] == pair and arm["side"] == "b")
            comparison = {"series": series, "pair": pair}
            for mode in MODES:
                a_median = arm_a["modes"][mode]["median"]
                b_median = arm_b["modes"][mode]["median"]
                delta = b_median - a_median
                deltas[(series, mode)].append(delta)
                comparison[mode] = {
                    "a_median_mib_per_second": exact_number(a_median),
                    "b_median_mib_per_second": exact_number(b_median),
                    "delta_b_minus_a_mib_per_second": exact_number(delta),
                    "delta_positive": delta > 0,
                }
            pair_comparisons.append(comparison)

    candidate_shared_a = pooled_median(arms, "candidate", "a", "shared")
    candidate_shared_b = pooled_median(arms, "candidate", "b", "shared")
    relative_gain = (candidate_shared_b / candidate_shared_a - 1) * 100
    candidate_shared_deltas = deltas[("candidate", "shared")]
    placebo_shared_deltas = deltas[("placebo", "shared")]
    candidate_shared_median_delta = median(candidate_shared_deltas)
    placebo_shared_max_absolute = max(abs(value) for value in placebo_shared_deltas)
    candidate_shared_wins = sum(value > 0 for value in candidate_shared_deltas)
    candidate_single_deltas = deltas[("candidate", "single")]
    placebo_single_deltas = deltas[("placebo", "single")]
    candidate_single_median_delta = median(candidate_single_deltas)
    placebo_single_max_absolute = max(abs(value) for value in placebo_single_deltas)
    single_lower_bound = -placebo_single_max_absolute

    control_busy = sum(arm["client_retries"]["shared"] for arm in arms
                       if arm["series"] == "candidate" and arm["side"] == "a")
    candidate_busy = sum(arm["client_retries"]["shared"] for arm in arms
                         if arm["series"] == "candidate" and arm["side"] == "b")
    require(control_busy > 0, "candidate-series control-A busy retry denominator is zero")
    busy_reduction = Fraction(control_busy - candidate_busy, control_busy) * 100

    candidate_arms = [arm for arm in arms if arm["variant"] == "candidate"]
    mechanism_engaged = (len(candidate_arms) == PAIRS and
                         all(arm["server_counters"]["server.write.append_gate.waits"] > 0
                             for arm in candidate_arms))
    gates = {
        "integrity_schema_payload_and_cleanup_proofs": True,
        "positive_wait_engagement_every_candidate_arm": mechanism_engaged,
        "shared_pooled_median_relative_gain_at_least_1_5_percent":
            relative_gain >= Fraction(3, 2),
        "shared_at_least_8_of_9_candidate_pair_deltas_positive":
            candidate_shared_wins >= 8,
        "shared_candidate_median_delta_strictly_exceeds_placebo_max_absolute_delta":
            candidate_shared_median_delta > placebo_shared_max_absolute,
        "shared_busy_retry_reduction_at_least_90_percent":
            busy_reduction >= 90,
        "single_median_delta_within_negative_placebo_max_absolute_bound":
            candidate_single_median_delta >= single_lower_bound,
    }
    adopt = all(gates.values())

    series_summaries = {}
    for series in SERIES:
        series_summaries[series] = {}
        for mode in MODES:
            series_summaries[series][mode] = {
                "pooled_a_median_mib_per_second": exact_number(
                    pooled_median(arms, series, "a", mode)),
                "pooled_b_median_mib_per_second": exact_number(
                    pooled_median(arms, series, "b", mode)),
                "pair_deltas_b_minus_a_mib_per_second": [
                    exact_number(value) for value in deltas[(series, mode)]
                ],
                "median_pair_delta_mib_per_second": exact_number(
                    median(deltas[(series, mode)])),
                "positive_pair_delta_count": sum(value > 0 for value in deltas[(series, mode)]),
                "max_absolute_pair_delta_mib_per_second": exact_number(
                    max(abs(value) for value in deltas[(series, mode)])),
            }

    ordered_arms = sorted(arms, key=lambda arm: (SERIES.index(arm["series"]),
                                                 arm["pair"], arm["side"]))
    report = {
        "schema_version": 1,
        "analysis": "append-wait-paired",
        "raw_root": str(root),
        "calculation": {
            "rate_formula": "writers * 1024 * 16384 / 1048576 * 1e9 / wall_ns",
            "rate_arithmetic": "exact fractions; helper mib_per_second is never used",
            "arm_median": "median of four trial rates (mean of middle two)",
            "pair_delta": "B-arm median minus A-arm median, using logical sides",
            "pooled_median_samples_per_side_mode": 36,
            "pair_delta_median_samples": 9,
        },
        "binary_identities": EXPECTED_HASHES,
        "integrity": {
            "driver_complete": True,
            "schema_version": SCHEMA_VERSION,
            "arms_completed": len(arms),
            "candidate_pairs": PAIRS,
            "placebo_pairs": PAIRS,
            "sequence_values": "0..35 exactly once",
            "unique_fresh_runtimes": len({arm["runtime"] for arm in arms}),
            "unique_ports": len({arm["port"] for arm in arms}),
            "all_runner_exit_codes_zero": True,
            "all_end_load_capture_exit_codes_zero": True,
            "all_payload_backend_verifications_present": True,
            "all_negative_controls_rejected": True,
            "all_owned_servers_stopped": True,
            "all_control_shared_retry_counts_positive": True,
            "loadavg_not_exclusive_host_proof": True,
        },
        "arms": [arm_view(arm) for arm in ordered_arms],
        "pair_comparisons": pair_comparisons,
        "series_summaries": series_summaries,
        "adoption_evaluation": {
            "shared_candidate_a_pooled_median_mib_per_second": exact_number(candidate_shared_a),
            "shared_candidate_b_pooled_median_mib_per_second": exact_number(candidate_shared_b),
            "shared_relative_gain_pct": exact_number(relative_gain),
            "shared_candidate_positive_pair_deltas": candidate_shared_wins,
            "shared_candidate_median_pair_delta_mib_per_second": exact_number(
                candidate_shared_median_delta),
            "shared_placebo_max_absolute_pair_delta_mib_per_second": exact_number(
                placebo_shared_max_absolute),
            "shared_client_busy_retries_control_a": control_busy,
            "shared_client_busy_retries_candidate_b": candidate_busy,
            "shared_client_busy_retry_reduction_pct": exact_number(busy_reduction),
            "single_candidate_median_pair_delta_mib_per_second": exact_number(
                candidate_single_median_delta),
            "single_placebo_max_absolute_pair_delta_mib_per_second": exact_number(
                placebo_single_max_absolute),
            "single_safety_lower_bound_mib_per_second": exact_number(single_lower_bound),
            "candidate_server_append_gate_waits_both_modes": [
                arm["server_counters"]["server.write.append_gate.waits"]
                for arm in ordered_arms if arm["variant"] == "candidate"
            ],
            "gates": gates,
            "adopt": adopt,
            "decision": "adopt" if adopt else "do_not_adopt",
        },
        "scope_limits": [
            "All paired arms enabled metrics; these are metrics-enabled paired results.",
            "Server counters are one final snapshot covering both modes and are not split by mode.",
            "Loadavg and unique runtime receipts are freshness evidence, not exclusive-host proof.",
            "Single safety is a smoking-gun bound and carries no statistical significance claim.",
            "No general, WAN, durable, O_SYNC, or single-client-launch claim follows.",
            "If adopted, production metrics-off A/B measurement remains required.",
        ],
    }
    return report, arms, deltas


def render_summary(report):
    evaluation = report["adoption_evaluation"]
    gates = evaluation["gates"]
    n = lambda value: value["decimal"]
    lines = [
        "# Append-wait paired analysis",
        "",
        "Overall decision: **" + ("ADOPT" if evaluation["adopt"] else "DO NOT ADOPT") + "**",
        "",
        "All rates below are recomputed from wall_ns with exact fractions. The helper rate is not used.",
        "",
        "## Pre-registered gates",
        "",
        "| Gate | Observed | Requirement | Pass |",
        "|---|---:|---:|:---:|",
        "| Corpus integrity and proofs | 36 arms, 9+9 pairs | complete | " +
            str(gates["integrity_schema_payload_and_cleanup_proofs"]).lower() + " |",
        "| Candidate wait engagement | every candidate arm positive | 9/9 arms | " +
            str(gates["positive_wait_engagement_every_candidate_arm"]).lower() + " |",
        "| Shared pooled relative gain | " + n(evaluation["shared_relative_gain_pct"]) + "% | >= 1.5% | " +
            str(gates["shared_pooled_median_relative_gain_at_least_1_5_percent"]).lower() + " |",
        "| Shared positive candidate pair deltas | " +
            str(evaluation["shared_candidate_positive_pair_deltas"]) + "/9 | >= 8/9 | " +
            str(gates["shared_at_least_8_of_9_candidate_pair_deltas_positive"]).lower() + " |",
        "| Shared median candidate delta vs placebo bound | " +
n(evaluation["shared_candidate_median_pair_delta_mib_per_second"]) + " vs " +
 n(evaluation["shared_placebo_max_absolute_pair_delta_mib_per_second"]) +
            " MiB/s | strict > | " +
            str(gates["shared_candidate_median_delta_strictly_exceeds_placebo_max_absolute_delta"]).lower() + " |",
        "| Shared client busy-retry reduction | " +
            n(evaluation["shared_client_busy_retry_reduction_pct"]) + "% (" +
            str(evaluation["shared_client_busy_retries_control_a"]) + " -> " +
            str(evaluation["shared_client_busy_retries_candidate_b"]) + ") | >= 90% | " +
            str(gates["shared_busy_retry_reduction_at_least_90_percent"]).lower() + " |",
        "| Single median delta safety | " +
            n(evaluation["single_candidate_median_pair_delta_mib_per_second"]) + " >= " +
            n(evaluation["single_safety_lower_bound_mib_per_second"]) + " MiB/s | >= negative placebo bound | " +
            str(gates["single_median_delta_within_negative_placebo_max_absolute_bound"]).lower() + " |",
        "",
        "Shared pooled medians: control A = " +
            n(evaluation["shared_candidate_a_pooled_median_mib_per_second"]) +
            " MiB/s; candidate B = " +
            n(evaluation["shared_candidate_b_pooled_median_mib_per_second"]) + " MiB/s.",
        "Single placebo maximum absolute pair delta = " +
            n(evaluation["single_placebo_max_absolute_pair_delta_mib_per_second"]) + " MiB/s.",
        "",
        "## Per-arm four-trial medians and counters",
        "",
        "Rates are MiB/s. Retries are shared client a+b. Server counters cover both modes.",
        "",
        "| Series | Pair | Side | Variant | Seq | Shared median | Single median | Shared retries | Waits | Timeouts |",
        "|---|---:|:---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in report["arms"]:
        counters = arm["server_counters_both_modes"]
        lines.append("| %s | %02d | %s | %s | %d | %s | %s | %d | %d | %d |" % (
            arm["series"], arm["pair"], arm["side"], arm["variant"], arm["sequence"],
            arm["modes"]["shared"]["median_mib_per_second"]["decimal"],
            arm["modes"]["single"]["median_mib_per_second"]["decimal"],
            arm["client_retry_before_write"]["shared"],
            counters["server.write.append_gate.waits"],
            counters["server.write.append_gate.timeouts"]))
    lines.extend([
        "",
        "## All pair deltas (logical B-arm median minus A-arm median)",
        "",
        "| Series | Pair | Shared delta MiB/s | Single delta MiB/s |",
        "|---|---:|---:|---:|",
    ])
    for pair in report["pair_comparisons"]:
        lines.append("| %s | %02d | %s | %s |" % (
            pair["series"], pair["pair"],
            pair["shared"]["delta_b_minus_a_mib_per_second"]["decimal"],
            pair["single"]["delta_b_minus_a_mib_per_second"]["decimal"]))
    lines.extend([
        "",
        "## Trial-level data",
        "",
        "The machine JSON contains every measured wall_ns and recomputed rate, every warmup, all per-arm medians, and all nine pair deltas for each series and mode.",
        "",
        "## Evidence boundaries",
        "",
    ])
    lines.extend("- " + item for item in report["scope_limits"])
    lines.append("")
    return "\n".join(lines)


def resolve_new_output(raw, output_name):
    require(type(output_name) is str and os.path.isabs(output_name),
            "output must be an absolute path")
    output = Path(output_name)
    require(not output.exists() and not output.is_symlink(),
            "refusing existing output directory: " + str(output))
    require(output.parent.is_dir(), "output parent directory does not exist: " + str(output.parent))
    resolved_output = output.resolve()
    require(resolved_output != raw and raw not in resolved_output.parents,
            "output must not be the raw directory or its descendant")
    return output


def write_output(report, output):
    machine = (json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True,
                          allow_nan=False) + "\n").encode("ascii")
    summary = render_summary(report).encode("ascii")
    output.mkdir()
    try:
        (output / "analysis.json").write_bytes(machine)
        (output / "summary.md").write_bytes(summary)
        manifest_lines = []
        for name in ("analysis.json", "summary.md"):
            digest = hashlib.sha256((output / name).read_bytes()).hexdigest()
            manifest_lines.append(digest + "  " + name)
        (output / "SHA256SUMS").write_text("\n".join(manifest_lines) + "\n", encoding="ascii")
    except Exception:
        # A write failure is never converted into a successful analysis.
        raise


def analyze(raw_name, output_name):
    require(type(raw_name) is str and os.path.isabs(raw_name),
            "raw input must be an absolute path")
    raw = Path(raw_name)
    require(raw.is_dir() and not raw.is_symlink(), "raw input is not a real directory: " + raw_name)
    root = raw.resolve()
    output = resolve_new_output(root, output_name)
    report, _, _ = build_analysis(root)
    write_output(report, output)
    return report


def selftest_trial(mode, wall_ns, mib=1.0):
    return {"mode": mode, "writers": 2 if mode == "shared" else 1,
            "records_per_writer": 1024, "wall_ns": wall_ns,
            "mib_per_second": mib}


def write_json(path, record):
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="ascii")


def build_selftest_raw(root):
    raw = root / "valid-raw"
    raw.mkdir()
    sources = {
        "baseline": {"path": "/source/baseline", **EXPECTED_HASHES["baseline"]},
        "candidate": {"path": "/source/candidate", **EXPECTED_HASHES["candidate"]},
    }
    recipe = {
        "schema_version": 2,
        "driver": "run-append-wait-paired.sh",
        "runner": "/selftest/run-baseline.sh",
        "runner_sha256": "1" * 64,
        "runner_environment": {"VBAURFS_BENCH_MODES": "shared single",
                               "VBAURFS_BENCH_REPS": 4},
        "pairs_per_series": 9,
        "measured_repetitions_per_mode": 4,
        "warmups_per_mode": 1,
        "pair_index_base": 0,
        "execution_order": {"even_pair": ["a", "b"], "odd_pair": ["b", "a"]},
        "port_scheme": {"base": 47540, "placebo_offset": 100,
                        "unique_port_per_arm": True},
        "series": {"candidate": {"a": "baseline", "b": "candidate"},
                   "placebo": {"a": "baseline", "b": "baseline"}},
        "sources": sources,
        "client_host": "iml310.nyp-lab.ms.com",
        "server_host": "iml39.nyp-lab.ms.com",
        "delta_convention": "B-arm median minus A-arm median",
        "promotion_criterion_fixed_before_results": {
            "candidate_median_relative_gain_pct_minimum": 1.5,
            "candidate_pair_wins_required": 8,
            "candidate_median_delta_strictly_greater_than_placebo_max_absolute_delta": True,
            "candidate_busy_retry_reduction_pct_minimum": 90.0,
            "single_mode_within_placebo_bound": True,
            "candidate_server_append_gate_wait_must_fire": True,
        },
    }
    write_json(raw / "recipe.json", recipe)
    complete = {
        "schema_version": 2, "complete": True, "series": ["candidate", "placebo"],
        "pairs_per_series": 9, "measured_repetitions_per_mode": 4,
        "warmups_per_mode": 1, "arms_completed": 36, "modes": ["shared", "single"],
        "measured_samples_per_series_side_per_mode": 36,
        "measured_samples_per_series_side": 72,
        "server_metrics_scope": "one final snapshot covering both modes",
    }
    write_json(raw / "driver-complete.json", complete)
    shared_a_walls = [2_000_000_000, 1_600_000_000, 1_250_000_000, 1_000_000_000]
    shared_b_walls = [1_000_000_000] * 4
    single_walls = [2_000_000_000, 1_600_000_000, 1_250_000_000, 1_000_000_000]
    base_time = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    for series_index, series in enumerate(SERIES):
        for pair in range(PAIRS):
            pair_dir = raw / ("series-" + series) / ("pair-%02d" % pair)
            pair_dir.mkdir(parents=True)
            order = ("a", "b") if pair % 2 == 0 else ("b", "a")
            for position, side in enumerate(order):
                variant = VARIANT_FOR[(series, side)]
                sequence = (series_index * PAIRS + pair) * 2 + position
                port = 47540 + 2 * pair + position + (100 if series == "placebo" else 0)
                runtime = "/dev/shm/selftest.series-%s.pair-%02d.%s" % (series, pair, side)
                source = sources[variant]["path"]
                expected_server = EXPECTED_HASHES[variant]["server_sha256"]
                base = pair_dir / (side + "-" + variant)
                raw_arm = Path(str(base) + ".raw")
                raw_arm.mkdir()
                started = base_time + dt.timedelta(seconds=sequence * 120)
                ended = started + dt.timedelta(seconds=60)
                stamp = lambda value: value.strftime("%Y-%m-%dT%H:%M:%SZ")
                expect_wait = variant == "candidate"
                base_relative = PurePosixPath("series-" + series, "pair-%02d" % pair,
                                              side + "-" + variant)
                raw_relative = str(base_relative) + ".raw"
                runner_relative = str(base_relative) + ".runner.log"
                driver_hash_relative = str(base_relative) + ".driver-executable.sha256"
                metadata = {
                    "schema_version": 2, "sequence": sequence, "series": series,
                    "pair": pair, "side": side, "position_in_pair": position,
                    "variant": variant, "started_utc": stamp(started), "ended_utc": stamp(ended),
                    "source": source, "runtime": runtime, "port": port,
                    "raw_dir": raw_relative, "runner_log": runner_relative,
                    "driver_executable_sha256": driver_hash_relative,
                    "expected_hashes": {"client_sha256": EXPECTED_CLIENT,
                                        "server_sha256": expected_server},
                    "expected_server_append_wait": expect_wait,
                    "runner": {
                        "path": recipe["runner"],
                        "environment": {
                            "VBAURFS_BENCH_SOURCE": source,
                            "VBAURFS_BENCH_RUNTIME": runtime,
                            "VBAURFS_BENCH_OUT": "/original/raw/" + raw_relative,
                            "VBAURFS_BENCH_MODES": "shared single",
                            "VBAURFS_BENCH_REPS": "4",
                            "VBAURFS_BENCH_PORT": str(port),
                            "VBAURFS_BENCH_EXPECT_APPEND_WAIT": "1" if expect_wait else "0",
                        },
                        "exit_code": 0, "status": "completed", "validation_error": "",
                    },
                    "loadavg": {
                        "start": {
                            recipe["client_host"]: str(base_relative) + ".load-start." + recipe["client_host"] + ".txt",
                            recipe["server_host"]: str(base_relative) + ".load-start." + recipe["server_host"] + ".txt",
                        },
                        "end": {
                            recipe["client_host"]: str(base_relative) + ".load-end." + recipe["client_host"] + ".txt",
                            recipe["server_host"]: str(base_relative) + ".load-end." + recipe["server_host"] + ".txt",
                        },
                        "end_capture_exit_codes": {"client": 0, "server": 0},
                    },
                }
                write_json(Path(str(base) + ".execution.json"), metadata)
                Path(str(base) + ".runner.log").write_text(
                    "PHASE_COMPLETE shared\nPHASE_COMPLETE single\n"
                    "CONCURRENT_BASELINE_COMPLETE root=/selftest\n", encoding="ascii")
                for phase in ("start", "end"):
                    for host in (recipe["client_host"], recipe["server_host"]):
                        Path(str(base) + ".load-" + phase + "." + host + ".txt").write_text(
                            "host=" + host + "\nphase=" + phase +
                            "\nloadavg=0.10 0.20 0.30 2/100 123\nLOADAVG_CAPTURE_COMPLETE\n",
                            encoding="ascii")
                frozen = (EXPECTED_CLIENT + "  " + source + "/build/vbaurfs-client\n" +
                          expected_server + "  " + source + "/build/vbaurfs-server\n")
                (raw_arm / "frozen-binary.sha256").write_text(frozen, encoding="ascii")
                Path(str(base) + ".driver-executable.sha256").write_text(frozen, encoding="ascii")
                (raw_arm / "lab-identities.txt").write_text(
                    "3" * 64 + "  " + runtime + ".server/append-probe\n" +
                    expected_server + "  " + runtime + ".server/vbaurfs-server\n" +
                    "0.10 0.20 0.30 2/100 123\n", encoding="ascii")
                (raw_arm / "server-stop.log").write_text(
                    "OWNED_SERVER_STOPPED pid=1234 port=" + str(port) + "\n", encoding="ascii")
                (raw_arm / "negative-control.log").write_text(
                    "PROBE_ERROR payload byte mismatch at record 1\n"
                    "NEGATIVE_CONTROL_REJECTED expected payload-byte mismatch\n", encoding="ascii")
                (raw_arm / "server-ip.txt").write_text("127.0.0.1\n", encoding="ascii")
                (raw_arm / "server-config.ini").write_text(
                    'export="' + runtime + '.server/export"\nlisten="127.0.0.1:' + str(port) +
                    '"\nworkers=16\n', encoding="ascii")
                waits = 7 + pair if expect_wait else 0
                retries = 50 if expect_wait else 1000
                counters = {
                    "server.write.append_gate.waits": waits,
                    "server.write.append_gate.timeouts": 2 if expect_wait else 0,
                    "server.write.retry_before_write": retries,
                    "server.frontend.inline_requests": 10000,
                }
                metric_text = ["# vbaurfs metrics snapshot unix_ns=1", METRIC_HEADER]
                for name in SERVER_COUNTERS:
                    value = counters[name]
                    if value or expect_wait:
                        metric_text.append("counter,%s,1,%d,%d,%d" % (name, value, value, value))
                (raw_arm / "server-metrics.csv").write_text("\n".join(metric_text) + "\n",
                                                             encoding="ascii")
                if expect_wait:
                    (raw_arm / "server-wait-validation.txt").write_text(
                        "APPEND_WAIT_ENGAGED waits=" + str(waits) + "\n", encoding="ascii")
                for mode in MODES:
                    if mode == "shared":
                        walls = shared_b_walls if expect_wait else shared_a_walls
                        if series == "placebo" and side == "b":
                            walls = shared_a_walls
                    else:
                        walls = single_walls[:]
                        if series == "placebo" and side == "b":
                            walls = [value + 1_000_000 for value in walls]
                    write_json(raw_arm / (mode + "-warmup.json"), selftest_trial(mode, walls[0]))
                    result_lines = []
                    for rep, wall in enumerate(walls):
                        wrapper = {"phase": mode, "rep": rep,
                                   "trial": selftest_trial(mode, wall)}
                        result_lines.append(json.dumps(wrapper, sort_keys=True))
                    (raw_arm / (mode + ".results.jsonl")).write_text(
                        "\n".join(result_lines) + "\n", encoding="ascii")
                    for suffix in ("warm", "0", "1", "2", "3"):
                        (raw_arm / ("vbaurfs-probe-" + mode + "-" + suffix +
                                    ".backend-verify.txt")).write_text(
                            "VERIFY_OK " + runtime + ".server/export/vbaurfs-probe-" +
                            mode + "-" + suffix + "\n", encoding="ascii")
                    shared_retry = retries
                    for client_side in ("a", "b"):
                        value = (shared_retry * 3 // 5 if client_side == "a" else
                                 shared_retry - shared_retry * 3 // 5)
                        if mode == "single":
                            value = 0
                        lines = ["# vbaurfs metrics snapshot unix_ns=1", METRIC_HEADER]
                        if value:
                            lines.append("counter,%s,1,%d,%d,%d" %
                                         (CLIENT_BUSY_COUNTER, value, value, value))
                        (raw_arm / (mode + "-client-" + client_side + ".log")).write_text(
                            "\n".join(lines) + "\n", encoding="ascii")
                (raw_arm / "retry-totals.txt").write_text(
                    "RETRY_TOTALS mode=shared retries=" + str(retries) + "\n"
                    "RETRY_TOTALS mode=single retries=0\n", encoding="ascii")
                (raw_arm / "retry-counters.txt").write_text("", encoding="ascii")
                (raw_arm / "harness-environment.txt").write_text(
                    "VBAURFS_BENCH_MODES=shared single\nVBAURFS_BENCH_REPS=4\n",
                    encoding="ascii")
    return raw


def raw_fingerprint(root):
    return [(str(path.relative_to(root)), hashlib.sha256(path.read_bytes()).hexdigest())
            for path in sorted(root.rglob("*")) if path.is_file()]


def run_self_test():
    tmpdir = os.environ.get("TMPDIR")
    require(tmpdir and os.path.isabs(tmpdir) and Path(tmpdir).is_dir(),
            "--self-test requires an existing absolute TMPDIR")
    scratch = Path(tempfile.mkdtemp(prefix="analyze-append-wait-selftest.", dir=tmpdir))
    passed = 0
    try:
        raw = build_selftest_raw(scratch)
        before = raw_fingerprint(raw)
        output = scratch / "valid-output"
        report = analyze(str(raw), str(output))
        evaluation = report["adoption_evaluation"]
        require(evaluation["adopt"] is True, "selftest positive corpus did not adopt")
        first = report["arms"][0]
        require(first["series"] == "candidate" and first["pair"] == 0 and
                first["side"] == "a", "selftest arm ordering is wrong")
        rep0 = first["modes"]["shared"]["trials"][0]
        require(rep0["wall_ns"] == 2_000_000_000 and
                rep0["recomputed_mib_per_second"]["fraction"] == "16",
                "known wall_ns did not produce exactly 16 MiB/s")
        require(first["modes"]["shared"]["median_mib_per_second"]["fraction"] == "114/5",
                "known four-trial median is not exactly 114/5 MiB/s")
        require(evaluation["shared_candidate_positive_pair_deltas"] == 9 and
                evaluation["shared_client_busy_retries_control_a"] == 9000 and
                evaluation["shared_client_busy_retries_candidate_b"] == 450,
                "selftest positive comparison values differ")
        require(raw_fingerprint(raw) == before, "analyzer modified raw input")
        manifest = (output / "SHA256SUMS").read_text(encoding="ascii").splitlines()
        expected_manifest = [hashlib.sha256((output / name).read_bytes()).hexdigest() +
                             "  " + name for name in ("analysis.json", "summary.md")]
        require(manifest == expected_manifest, "selftest output manifest mismatch")
        summary = (output / "summary.md").read_text(encoding="ascii")
        require("Overall decision: **ADOPT**" in summary and "22.8" in summary,
                "selftest summary lacks computed adoption evidence")
        print("SELF_TEST_PASS exact_computation wall_ns=2000000000 rate=16 median=114/5 adopt=true")
        passed += 1
        try:
            analyze(str(raw), str(output))
        except AnalysisError as error:
            require("refusing existing output" in str(error),
                    "existing output rejection had wrong reason")
        else:
            raise AssertionError("existing output directory was accepted")
        print("SELF_TEST_PASS reject_existing_output")
        passed += 1

        def reject_case(name, relative, mutate, expected):
            nonlocal passed
            path = raw / relative
            original = path.read_bytes()
            try:
                mutate(path)
                try:
                    analyze(str(raw), str(scratch / (name + "-output")))
                except AnalysisError as error:
                    require(expected in str(error),
                            name + " rejection lacked " + repr(expected) + ": " + str(error))
                    require(not (scratch / (name + "-output")).exists(),
                            name + " wrote output after rejection")
                    print("SELF_TEST_PASS " + name + " reason=" + expected)
                    passed += 1
                else:
                    raise AssertionError(name + " malformed corpus was accepted")
            finally:
                path.write_bytes(original)

        def remove_completion(path):
            lines = path.read_text(encoding="ascii").splitlines()
            path.write_text("\n".join(line for line in lines
                                      if not line.startswith("CONCURRENT_BASELINE_COMPLETE")) + "\n",
                            encoding="ascii")

        reject_case("reject_missing_completion",
                    "series-candidate/pair-00/a-baseline.runner.log",
                    remove_completion, "CONCURRENT_BASELINE_COMPLETE")

        def wrong_server_hash(path):
            text = path.read_text(encoding="ascii")
            path.write_text(text.replace(EXPECTED_HASHES["candidate"]["server_sha256"],
                                         EXPECTED_HASHES["baseline"]["server_sha256"]),
                            encoding="ascii")

        reject_case("reject_wrong_side_server_hash",
                    "series-candidate/pair-00/b-candidate.raw/frozen-binary.sha256",
                    wrong_server_hash, "frozen-binary")

        def missing_payload_proof(path):
            path.write_text("", encoding="ascii")

        reject_case("reject_missing_payload_proof",
                    "series-candidate/pair-00/b-candidate.raw/vbaurfs-probe-shared-2.backend-verify.txt",
                    missing_payload_proof, "VERIFY_OK")

        def missing_negative_proof(path):
            path.write_text("PROBE_ERROR payload byte mismatch at record 1\n", encoding="ascii")

        reject_case("reject_missing_negative_control",
                    "series-candidate/pair-00/b-candidate.raw/negative-control.log",
                    missing_negative_proof, "negative-control")

        def no_wait_engagement(path):
            lines = path.read_text(encoding="ascii").splitlines()
            changed = []
            for line in lines:
                if line.startswith("counter,server.write.append_gate.waits,"):
                    line = "counter,server.write.append_gate.waits,1,0,0,0"
                changed.append(line)
            path.write_text("\n".join(changed) + "\n", encoding="ascii")

        reject_case("reject_absent_wait_engagement",
                    "series-candidate/pair-00/b-candidate.raw/server-metrics.csv",
                    no_wait_engagement, "append_gate.waits did not engage")

        def duplicate_metric(path):
            text = path.read_text(encoding="ascii")
            path.write_text(text + "counter,server.frontend.inline_requests,1,1,1,1\n",
                            encoding="ascii")

        reject_case("reject_duplicate_metric",
                    "series-candidate/pair-00/b-candidate.raw/server-metrics.csv",
                    duplicate_metric, "duplicate metric")

        # Change only measured walls; deliberately stale helper rates prove they are ignored.
        changed_results = {}
        try:
            for pair in range(PAIRS):
                control_path = raw / ("series-candidate/pair-%02d/a-baseline.raw/shared.results.jsonl" % pair)
                candidate_path = raw / ("series-candidate/pair-%02d/b-candidate.raw/shared.results.jsonl" % pair)
                changed_results[candidate_path] = candidate_path.read_bytes()
                control_walls = [json.loads(line)["trial"]["wall_ns"]
                                 for line in control_path.read_text(encoding="ascii").splitlines()]
                lines = []
                for line, wall in zip(candidate_path.read_text(encoding="ascii").splitlines(),
                                      control_walls):
                    record = json.loads(line)
                    record["trial"]["wall_ns"] = wall
                    record["trial"]["mib_per_second"] = 999999.0
                    lines.append(json.dumps(record, sort_keys=True))
                candidate_path.write_text("\n".join(lines) + "\n", encoding="ascii")
            failed_output = scratch / "failed-adoption-output"
            failed_report = analyze(str(raw), str(failed_output))
            failed_gates = failed_report["adoption_evaluation"]["gates"]
            require(failed_report["adoption_evaluation"]["adopt"] is False and
                    failed_gates["shared_pooled_median_relative_gain_at_least_1_5_percent"] is False and
                    failed_gates["shared_at_least_8_of_9_candidate_pair_deltas_positive"] is False,
                    "failed performance gates falsely adopted")
            print("SELF_TEST_PASS failed_adoption_gates adopt=false helper_rate_ignored=true")
            passed += 1
        finally:
            for path, content in changed_results.items():
                path.write_bytes(content)
        require(raw_fingerprint(raw) == before, "self-test mutation restoration differs")
    finally:
        shutil.rmtree(scratch)
    print("SELF_TEST_OK cases=" + str(passed) + " scratch_removed=" + str(scratch))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", nargs="?", help="absolute finalized paired raw directory")
    parser.add_argument("--output", help="new absolute output directory")
    parser.add_argument("--self-test", action="store_true",
                        help="run synthetic positive and adversarial tests inside TMPDIR")
    args = parser.parse_args(argv)
    if args.self_test:
        if args.raw or args.output:
            parser.error("--self-test takes no raw directory or --output")
        run_self_test()
        return 0
    if not args.raw or not args.output:
        parser.error("RAW_ABSOLUTE_DIR and --output NEW_ABSOLUTE_OUTPUT_DIR are required")
    try:
        report = analyze(args.raw, args.output)
    except AnalysisError as error:
        print("ANALYSIS_REJECTED: " + str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print("ANALYSIS_REJECTED: output or filesystem failure: " + str(error), file=sys.stderr)
        return 1
    print("ANALYSIS_COMPLETE output=" + args.output +
          " adopt=" + str(report["adoption_evaluation"]["adopt"]).lower())
    return 0


if __name__ == "__main__":
    sys.exit(main())
