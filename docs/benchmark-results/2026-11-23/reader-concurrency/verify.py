#!/usr/bin/env python3
"""Offline validation of the frozen reader-concurrency study archive.

This validates retained receipts; it does not rerun benchmarks or contact hosts.
"""
import hashlib
import importlib.util
import json
import pathlib
import statistics
import sys
import tarfile
import tempfile

CASES = {
    "pair8-aa-direct": ("direct", 8, 8, 2),
    "pair8-ab-threads": ("direct", 8, 16, 2),
    "pair8-aa-buffered": ("buffered", 8, 8, 2),
    "pair8-ab-prefetch": ("buffered", 8, 8, 4),
    "pair8-gauge-threads": ("direct", 8, 16, 2),
    "followup1-reader32": ("direct", 16, 32, 2),
    "followup1-gauge-reader32": ("direct", 16, 32, 2),
    "pair8-gauge-prefetch": ("buffered", 8, 8, 4),
}
PEAKS = {
    "pair8-gauge-threads": (8, 16),
    "pair8-gauge-prefetch": (2, 2),
    "followup1-gauge-reader32": (16, 32),
}
GAUGE_SHA = "22e4c3e62e6ce9ec30fde3f2b5a365cd1ea229bb7ba12267517d301e3a0db345"
CLIENT_SHA = "3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749"
SERVER_PATH = "provenance/binaries/vbaurfs-server"
SERVER_SHA = "ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979"
ROOT = "reader-tuning"


class CheckError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise CheckError(message)


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def extract(archive, destination):
    names = set()
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            path = pathlib.PurePosixPath(member.name)
            require(not path.is_absolute() and ".." not in path.parts, "unsafe archive member")
            require(path.parts and path.parts[0] == ROOT, "unexpected archive root")
            require(member.isfile() or member.isdir(), "special archive member")
            require(member.name not in names, "duplicate archive member")
            names.add(member.name)
            if member.isfile():
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                stream = source.extractfile(member)
                require(stream is not None, "unreadable archive member")
                with stream, target.open("wb") as output:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
    case_dirs = {path.name for path in (destination / ROOT / "cases").iterdir() if path.is_dir()}
    require(case_dirs == set(CASES), "case set differs from the eight expected cases")


def expected_settings(threads, prefetch, buffered):
    direct = "false" if buffered else "true"
    return {"direct-read": direct, "fuse-read-threads": str(threads),
            "read-prefetch-depth": str(prefetch)}


def main():
    if len(sys.argv) not in (2, 3):
        raise SystemExit("usage: verify.py archive.tar.gz [analysis.json]")
    archive = pathlib.Path(sys.argv[1]).resolve()
    scratch_base = __import__("os").environ.get("TMPDIR")
    with tempfile.TemporaryDirectory(prefix="vbaurfs-reader-offline.", dir=scratch_base) as temporary:
        root = pathlib.Path(temporary) / ROOT
        extract(archive, pathlib.Path(temporary))
        generator = load("fixture_generator", root / "harness/make-profile-sources.py")
        validator = load("retained_validator", root / "harness/validate-paired-case.py")
        call_count = 0

        def saved_config(case, arm, argv, ini_name):
            nonlocal call_count
            require(isinstance(argv, list) and "--dump-config" in argv and
                    not any("auth-token" in arg for arg in argv), "unsafe config request")
            require(not any("token" in arg.lower() for arg in argv), "secret-bearing masked argv")
            ini = case / ini_name
            log = case / (ini_name + ".log")
            require(ini.is_file() and log.is_file(), "missing captured resolved configuration")
            call_count += 1
            return ini, log

        def no_process(*args, **kwargs):
            raise CheckError("offline validation attempted to execute a process")

        validator.remote_dump = saved_config
        validator.subprocess.run = no_process
        fixtures = {}
        for index in range(1, 6):
            name = "profile-read-b-r%d.bin" % index
            fixtures[name] = generator.expected_digest(name)
        fixtures["profile-read-a.bin"] = generator.expected_digest("profile-read-a.bin")
        require(len(fixtures) == 6, "fixture set is incomplete")
        summary = {"cases": {}, "fixtures": fixtures}
        timed_count = warmup_count = 0
        for label, (kind, threads_a, threads_b, prefetch) in CASES.items():
            case = root / "cases" / label
            frozen = json.loads((case / "validation.json").read_text(encoding="utf-8"))
            settings_a = expected_settings(threads_a, 2, kind == "buffered")
            settings_b = expected_settings(threads_b, prefetch, kind == "buffered")
            def settings_text(settings):
                return " ".join(key + "=" + value for key, value in sorted(settings.items()))
            replay = validator.validate_case(
                case, kind,
                frozen["executables"]["vb"]["path"], frozen["executables"]["vb-b"]["path"],
                settings_text(settings_a), settings_text(settings_b))
            require(replay["status"] == "PASS" and replay["label"] == label, label + ": replay failure")
            require(replay["resolved_configs"]["vb"]["required_settings"] ==
                    expected_settings(threads_a, 2, kind == "buffered"), label + ": baseline flags")
            require(replay["resolved_configs"]["vb-b"]["required_settings"] ==
                    expected_settings(threads_b, prefetch, kind == "buffered"), label + ": candidate flags")
            require(frozen == replay, label + ": replay differs from retained validation")
            require({item["basename"]: item["sha256"] for item in replay["source_fixtures"]["files"]} == fixtures,
                    label + ": source-fixture identity mismatch")
            require(len(replay["executables"]["server_hashes"]) == 1 and
                    replay["executables"]["server_hashes"][0]["sha256"] == SERVER_SHA ==
                    digest(root / SERVER_PATH), label + ": server identity")
            expected_client = GAUGE_SHA if label in PEAKS else CLIENT_SHA
            client_name = "vbaurfs-gauge-client" if label in PEAKS else "vbaurfs-client"
            require(all(replay["executables"][arm]["sha256"] == expected_client for arm in ("vb", "vb-b")) and
                    expected_client == digest(root / "provenance/binaries" / client_name), label + ": client identity")
            if label in PEAKS:
                for arm, peak in zip(("vb", "vb-b"), PEAKS[label]):
                    require(replay["client_metrics"]["present"], label + ": missing counter evidence")
                    require(replay["client_metrics"]["clients"][arm]["max_active_callbacks"] == peak,
                            label + ": unexpected active-callback peak")
            require("SSHFS version 3.7.7" in (case / "raw/runtime/ssh377-version.txt").read_text(),
                    "SSHFS version differs")
            medians = {}
            for trial in replay["trials"]:
                require(trial["readback_sha256"] == fixtures[pathlib.PurePosixPath(trial["source"]).name],
                        label + ": application readback differs from fixture")
                if trial["phase"] == "warmup":
                    warmup_count += 1
                    continue
                timed_count += 1
                medians.setdefault(trial["workload"], {}).setdefault(trial["arm"], []).append(
                    trial["derived_bandwidth_bytes_per_second"])
            workloads = {}
            for workload, arms in medians.items():
                counts = {arm: len(values) for arm, values in arms.items()}
                require(sorted(counts.values()) == [5, 5, 5, 5], label + ": incomplete timed repetitions")
                series = {arm: statistics.median(values) for arm, values in arms.items()}
                baselines = {}
                candidates = {}
                for row in replay["trials"]:
                    if row["phase"] != "timed" or row["workload"] != workload or row["arm"] not in ("vb", "vb-b"):
                        continue
                    values = baselines if row["arm"] == "vb" else candidates
                    require(row["repetition"] not in values, label + ": duplicate repetition")
                    values[row["repetition"]] = row["derived_bandwidth_bytes_per_second"]
                require(len(baselines) == 5 and len(candidates) == 5 and
                        set(baselines) == set(candidates), label + ": incomplete A/B repetitions")
                ratios = [candidates[repetition] / baselines[repetition]
                          for repetition in sorted(baselines)]
                series["vb_b_over_vb_median_paired_ratio"] = statistics.median(ratios)
                workloads[workload] = series
            summary["cases"][label] = {
                "kind": kind,
                "client_sha256": expected_client,
                "required_settings": {
                    arm: replay["resolved_configs"][arm]["required_settings"] for arm in ("vb", "vb-b")
                },
                "callback_peaks": None if label not in PEAKS else {
                    arm: replay["client_metrics"]["clients"][arm]["max_active_callbacks"] for arm in ("vb", "vb-b")
                },
                "workloads": workloads,
            }
            print("REPLAY PASS:", label)
        require((timed_count, warmup_count) == (360, 32), "unexpected trial count")
        require(call_count == 2 * len(CASES), "incomplete resolved-configuration replay")

        def require_rejection(description, kind):
            try:
                validator.validate_case(root / "cases/pair8-ab-threads", kind, None, None, None, None)
            except validator.ValidationError:
                print("NEGATIVE CONTROL PASS:", description)
            else:
                raise CheckError("negative control was accepted: " + description)

        require_rejection("incorrect profile kind", "buffered")
        proof = root / "cases/pair8-ab-threads/cleanup.txt"
        held = proof.with_name("cleanup.txt.control-held")
        proof.rename(held)
        try:
            require_rejection("missing cleanup record", "direct")
        finally:
            held.rename(proof)
        summary["receipts"] = {"cases": len(CASES), "timed_trials": timed_count,
                               "warmup_trials": warmup_count}
        summary["bandwidth_unit"] = "bytes_per_second"
        summary["bandwidth_basis"] = "FIO read.io_bytes divided by FIO read.runtime"
    if len(sys.argv) == 3 and sys.argv[2] != "--json":
        expected = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
        require(expected == summary, "analysis.json does not match independently replayed receipts")
        print("ANALYSIS PASS: retained summary matches all replayed cases")
    print("PASS: 8 cases, 360 timed trials, 32 warmups, six fixture identities; no processes launched")
    return summary


if __name__ == "__main__":
    try:
        import contextlib
        emit_json = sys.argv[2:] == ["--json"]
        with contextlib.redirect_stdout(sys.stderr if emit_json else sys.stdout):
            report = main()
        if emit_json:
            json.dump(report, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
            sys.stdout.write("\n")
    except CheckError as error:
        print("VERIFY FAIL: " + str(error), file=sys.stderr)
        raise SystemExit(1)
