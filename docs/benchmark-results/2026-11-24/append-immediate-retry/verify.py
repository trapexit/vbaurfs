#!/usr/bin/env python3
"""Verify this append-retry bundle offline; do not modify its sealed inputs."""

import argparse
import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent


class VerifyError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise VerifyError(message)


def read_json(path):
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, UnicodeError, ValueError) as error:
        raise VerifyError("cannot read JSON %s: %s" % (path, error)) from error


def read_bytes(path):
    try:
        return path.read_bytes()
    except OSError as error:
        raise VerifyError("cannot read %s: %s" % (path, error)) from error


def read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise VerifyError("cannot read %s: %s" % (path, error)) from error


def sha256(path):
    return hashlib.sha256(read_bytes(path)).hexdigest()


def load_analyzer():
    name = "append_immediate_retry_analysis"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "harness/analyze-paired-results.py")
    if spec is None or spec.loader is None:
        raise VerifyError("cannot load pinned paired analyzer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def artifact_files():
    paths = []
    for path in ROOT.rglob("*"):
        require(not path.is_symlink(), "symlink is not allowed: %s" % path)
        if path.is_file() and path.name != "SHA256SUMS":
            paths.append(path)
    return sorted(paths, key=lambda item: item.relative_to(ROOT).as_posix())


def parse_manifest(path):
    records = {}
    for lineno, line in enumerate(read_text(path).splitlines(), 1):
        fields = line.split("  ")
        require(len(fields) == 2 and len(fields[0]) == 64,
                "malformed manifest line %d" % lineno)
        digest, relative = fields
        require(all(character in "0123456789abcdef" for character in digest),
                "invalid digest on manifest line %d" % lineno)
        require(relative and not relative.startswith("/") and
                ".." not in Path(relative).parts,
                "unsafe manifest path on line %d" % lineno)
        require(relative not in records,
                "duplicate manifest path: %s" % relative)
        records[relative] = digest
    return records


def verify_manifest(write=False):
    files = artifact_files()
    if write:
        text = "".join("%s  %s\n" % (sha256(path),
                                     path.relative_to(ROOT).as_posix())
                       for path in files)
        text.encode("ascii")
        with (ROOT / "SHA256SUMS").open("w", encoding="ascii", newline="\n") as stream:
            stream.write(text)
    manifest = parse_manifest(ROOT / "SHA256SUMS")
    actual = {path.relative_to(ROOT).as_posix(): path for path in files}
    require(set(manifest) == set(actual),
            "manifest inventory mismatch: missing=%s unlisted=%s" %
            (sorted(set(actual) - set(manifest)),
             sorted(set(manifest) - set(actual))))
    for relative, path in actual.items():
        require(sha256(path) == manifest[relative],
                "digest mismatch: %s" % relative)
    return len(files)


def verify_analysis():
    analyzer = load_analyzer()
    try:
        result = analyzer.build_analysis(ROOT / "paired")
        regenerated = (json.dumps(result, indent=2, sort_keys=True,
                                  ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")
        summary = analyzer.render_summary(result).encode("ascii")
    except Exception as error:
        raise VerifyError("raw analysis failed: %s" % error) from error
    require(regenerated == read_bytes(ROOT / "analysis/paired-analysis.json"),
            "regenerated JSON differs from the sealed analysis")
    require(summary == read_bytes(ROOT / "analysis/analysis-summary.txt"),
            "regenerated summary differs from the sealed analysis")
    promotion = result["promotion"]
    require(promotion["decision"] == "qualifying gain demonstrated for this paired run",
            "promotion decision is not the accepted paired-result decision")
    require(all(promotion["criteria"].values()),
            "a predeclared promotion criterion is not met")
    for path in ("README.md", "verify.py", "harness/analyze-paired-results.py",
                 "analysis/analysis-summary.txt", "cleanup/listeners.txt"):
        read_bytes(ROOT / path).decode("ascii")
    for relative in ("analysis/paired-analysis.json", "analysis/analysis-summary.txt"):
        for line in read_text(ROOT / "analysis/paired-analysis.sha256").splitlines():
            if line.endswith("  " + relative.rsplit("/", 1)[-1]):
                require(line.startswith(sha256(ROOT / relative)),
                        "analysis receipt differs: %s" % relative)
                break
        else:
            raise VerifyError("analysis receipt is missing: %s" % relative)
    return analyzer, result


def verify_sources_and_cleanup(result):
    recipe = read_json(ROOT / "paired/recipe.json")
    expected = recipe["sources"]
    narrative = read_text(ROOT / "README.md")
    for group in ("baseline", "candidate"):
        require(expected[group]["client_sha256"] in narrative,
                "README omits or misstates the %s client hash" % group)
        require(expected[group]["server_sha256"] in narrative,
                "README omits or misstates the %s server hash" % group)
    client_files = {
        "baseline": ROOT / "baseline/build/vbaurfs-client",
        "candidate": ROOT / "source/baseline-source/build/vbaurfs-client",
    }
    for group, path in client_files.items():
        require(sha256(path) == expected[group]["client_sha256"],
                "%s client executable identity differs" % group)
    for group, path in (("baseline", ROOT / "baseline/build/vbaurfs-server"),
                        ("candidate", ROOT / "source/baseline-source/build/vbaurfs-server")):
        require(sha256(path) == expected[group]["server_sha256"],
                "%s server executable identity differs" % group)
    require(sha256(ROOT / "source/baseline-source/src/client.cpp") ==
            "525cf83814bcd31974d2a7fdabf90665e2658e807e7c2cdf229e687024a5520f",
            "candidate client source differs from the adopted source")
    require(sha256(ROOT / "harness/run-baseline.sh") == recipe["runner_sha256"],
            "runner hash differs from the paired recipe")
    receipt = read_text(ROOT / "source/worktree-client.sha256")
    for digest in (expected["candidate"]["client_sha256"],
                   "525cf83814bcd31974d2a7fdabf90665e2658e807e7c2cdf229e687024a5520f"):
        require(digest in receipt, "working-tree source/binary binding is incomplete")
    for path in ("build-logs/deferred-test.log", "build-logs/worktree-deferred-test.log"):
        text = read_text(ROOT / path)
        require(text.count("PASS:") == 12 and "TEARDOWN:" in text,
                "focused functional test is incomplete: %s" % path)
    cleanup = read_text(ROOT / "cleanup/lab.log")
    for host in ("iml310.nyp-lab.ms.com", "iml39.nyp-lab.ms.com"):
        require("RUNTIME_CLEANUP_COMPLETE host=%s runtimes_checked=36 directories_removed=36" % host
                in cleanup, "scoped cleanup receipt is missing %s" % host)
    listeners = read_text(ROOT / "cleanup/listeners.txt")
    require(listeners.count("State Recv-Q") == 2 and "LISTEN" not in listeners,
            "experiment listener-range receipt is not empty")
    driver = read_text(ROOT / "cleanup/paired-driver.log")
    require("PAIRED_CONFIRMATION_COMPLETE" in driver,
            "paired driver did not record completion")
    observed = result["promotion"]["observed"]
    require(observed["candidate_pair_wins"] == 9 and
            result["series"]["placebo"]["b_faster_pair_count"] == 3,
            "pair outcomes differ from the sealed narrative")


def verify_negative_controls():
    measured_files = list((ROOT / "paired").rglob("shared.results.jsonl"))
    warmup_files = list((ROOT / "paired").rglob("shared-warmup.json"))
    require(len(measured_files) == 36 and len(warmup_files) == 36,
            "expected 36 measured result files and 36 warm-up records")
    for path in measured_files:
        rows = [json.loads(line) for line in read_text(path).splitlines()]
        require(len(rows) == 4, "expected four measured phases: %s" % path)
        for expected_rep, row in enumerate(rows):
            require(row.get("rep") == expected_rep,
                    "measured repetition sequence differs: %s" % path)
            trial = row.get("trial", {})
            require(trial.get("writers") == 2 and
                    trial.get("records_per_writer") == 1024 and
                    type(trial.get("wall_ns")) is int and trial["wall_ns"] > 0,
                    "invalid measured phase data: %s" % path)
    negative = list((ROOT / "paired").rglob("negative-control.log"))
    require(len(negative) == 36, "expected 36 payload-negative-control logs")
    for path in negative:
        require("NEGATIVE_CONTROL_REJECTED" in read_text(path),
                "payload negative control did not reject corruption: %s" % path)


def copy_analyzer_inputs(destination):
    """Copy only the inputs whose external source paths are metadata strings."""
    destination.mkdir()
    shutil.copytree(ROOT / "paired", destination / "paired")
    (destination / "harness").mkdir()
    shutil.copy2(ROOT / "harness/analyze-paired-results.py",
                 destination / "harness/analyze-paired-results.py")


def self_tests():
    with tempfile.TemporaryDirectory(prefix="vbaurfs-append-immediate-check.") as name:
        temporary = Path(name) / "bundle"
        copy_analyzer_inputs(temporary)
        executions = sorted((temporary / "paired").rglob("*.execution.json"))
        require(executions, "cannot locate execution records for self-test")
        executions[0].unlink()
        try:
            load_analyzer_for(temporary).build_analysis(temporary / "paired")
        except Exception:
            pass
        else:
            raise VerifyError("self-test: missing execution was accepted")
        shutil.rmtree(temporary)
        copy_analyzer_inputs(temporary)
        found = False
        for path in sorted((temporary / "paired").rglob("shared.results.jsonl")):
            records = [json.loads(line) for line in read_text(path).splitlines()]
            for index, record in enumerate(records):
                trial = record.get("trial", {})
                if type(trial.get("wall_ns")) is int and trial["wall_ns"] > 0:
                    records[index]["trial"]["wall_ns"] *= 2
                    path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n"
                                for record in records), encoding="utf-8")
                    found = True
                    break
            if found:
                break
        require(found, "self-test: no measured wall-clock record found")
        changed = load_analyzer_for(temporary).build_analysis(temporary / "paired")
        sealed = load_analyzer_for(ROOT).build_analysis(ROOT / "paired")
        require(changed != sealed, "self-test: timing mutation was not observable")


def load_analyzer_for(root):
    spec = importlib.util.spec_from_file_location(
        "append_immediate_retry_analysis_%s" % hashlib.md5(str(root).encode()).hexdigest(),
        root / "harness/analyze-paired-results.py")
    if spec is None or spec.loader is None:
        raise VerifyError("self-test analyzer cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-manifest", action="store_true",
                        help="regenerate SHA256SUMS after all other bundle files are closed")
    parser.add_argument("--self-test", action="store_true",
                        help="prove that missing and changed raw observations are detected")
    args = parser.parse_args()
    try:
        analyzer, result = verify_analysis()
        verify_sources_and_cleanup(result)
        verify_negative_controls()
        if args.self_test:
            self_tests()
        if args.write_manifest:
            verify_manifest(write=True)
        count = verify_manifest()
    except VerifyError as error:
        print("VERIFY_FAIL: %s" % error, file=sys.stderr)
        return 1
    print("VERIFY_PASS analysis=byte-identical source-bindings=checked functional-legs=12+12")
    print("VERIFY_PASS raw-negative-controls=36 scoped-cleanup=36-runtimes-per-host")
    print("VERIFY_PASS manifest-files=%d" % count)
    if args.self_test:
        print("VERIFY_SELF_TEST_PASS missing-execution-rejected wall-clock-mutation-observed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
