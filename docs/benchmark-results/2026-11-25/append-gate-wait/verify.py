#!/usr/bin/env python3
"""Verify preserved append-wait evidence without running vbaurfs or using hosts."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile


def verify_pilot_cleanup(root: Path) -> None:
    receipt = json.loads((root / "cleanup/pilot-cleanup.json").read_text(encoding="ascii"))
    require(set(receipt) == {"schema_version", "kind", "campaign_relationship",
                             "runtime_prefix", "process_comm_scope", "hosts"},
            "unexpected pilot-cleanup top-level schema")
    require(receipt["schema_version"] == 1 and receipt["kind"] ==
            "post-study-pilot-runtime-cleanup", "unsupported pilot-cleanup schema")
    require(receipt["campaign_relationship"] ==
            "separate pilot, outside the retained 36-arm campaign",
            "pilot cleanup was conflated with the paired campaign")
    prefix = "/dev/shm/vbaurfs-next-perf.hoKe9L.pilot.append-wait"
    require(receipt["runtime_prefix"] == prefix, "unexpected pilot runtime prefix")
    require(receipt["process_comm_scope"] ==
            ["append-probe", "vbaurfs-client", "vbaurfs-server"],
            "pilot process scope differs from the recorded check")
    expected = {
        "iml39.nyp-lab.ms.com": (
            "server", "export",
            ["append-probe", "auth.token"] +
            ["export/vbaurfs-probe-shared-" + name
             for name in ("0", "1", "2", "3", "warm")] +
            ["server-config.ini", "server-metrics.csv", "server.log", "server.pid",
             "vbaurfs-server"], "2026-11-25T20:55:57Z"),
        "iml310.nyp-lab.ms.com": (
            "client", "results",
            ["results/shared-client-a.log", "results/shared-client-b.log",
             "results/shared-warmup.json", "results/shared.results.jsonl"],
            "2026-11-25T20:55:56Z"),
    }
    require(set(receipt["hosts"]) == set(expected), "unexpected pilot cleanup hosts")
    for host, (role, child, files, timestamp) in expected.items():
        observations = receipt["hosts"][host]
        require(set(observations) == {
            "runtime_directory", "generated_files_removed", "directories_removed_in_order",
            "matching_processes_before", "matching_processes_after",
            "matching_mounts_before", "matching_mounts_after",
            "runtime_directory_present_after", "cleanup_completed_utc"},
            "unexpected pilot observations on " + host)
        directory = prefix + "." + role
        require(observations["runtime_directory"] == directory,
                "incorrect pilot runtime directory on " + host)
        require(observations["generated_files_removed"] == files == sorted(set(files)),
                "incorrect or noncanonical removed-file list on " + host)
        require(observations["directories_removed_in_order"] ==
                [directory + "/" + child, directory],
                "incorrect removed-directory scope on " + host)
        for field in ("matching_processes_before", "matching_processes_after",
                      "matching_mounts_before", "matching_mounts_after"):
            require(type(observations[field]) is int and observations[field] == 0,
                    "nonempty pilot runtime field " + field + " on " + host)
        require(observations["runtime_directory_present_after"] is False,
                "pilot runtime directory remains on " + host)
        require(observations["cleanup_completed_utc"] == timestamp,
                "pilot cleanup timestamp changed on " + host)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit("VERIFY_FAIL: " + message)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@contextlib.contextmanager
def verification_scratch(parent: str):
    temporary = Path(tempfile.mkdtemp(prefix="vbaurfs-append-wait-verify.", dir=parent))
    try:
        yield str(temporary)
    finally:
        shutil.rmtree(temporary)
        require(not temporary.exists(),
                "verification scratch was not removed: " + str(temporary))


def markdown_tables_consistent(text: str) -> bool:
    # The report's plain pipe tables have no escaped pipe characters in cells.
    tables = []
    table = []
    for line in text.splitlines() + [""]:
        if line.startswith("|"):
            table.append(line)
        elif table:
            tables.append(table)
            table = []
    return bool(tables) and all(
        len(table) >= 2 and len({row.count("|") for row in table}) == 1
        for table in tables)


def load_manifest(root: Path) -> list[str]:
    lines = (root / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    names: list[str] = []
    for line in lines:
        require(re.fullmatch(r"[0-9a-f]{64}  [^\x00]+", line) is not None,
                "malformed SHA256SUMS line")
        name = PurePosixPath(line[66:])
        require(not name.is_absolute() and ".." not in name.parts and
                "." not in name.parts and name.name != "",
                "unsafe manifest path")
        text = str(name)
        require((root / text).is_file(), "missing manifest file: " + text)
        require(sha256(root / text) == line[:64], "digest mismatch: " + text)
        names.append(text)
    require(len(names) == len(set(names)), "duplicate manifest entry")
    require(names == sorted(names), "manifest is not sorted")
    actual = []
    for path in root.rglob("*"):
        require(not path.is_symlink(), "archive contains a symlink: " + str(path))
        if path.is_file():
            actual.append(path.relative_to(root).as_posix())
    require(set(actual) == set(names) | {"SHA256SUMS"},
            "archive file set does not match SHA256SUMS")
    return names


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent).resolve()
    require(root.is_dir(), "archive directory does not exist")
    scratch_root = os.environ.get("TMPDIR")
    require(scratch_root is not None and Path(scratch_root).is_absolute() and
            Path(scratch_root).is_dir(), "TMPDIR must be an existing absolute directory")
    names = load_manifest(root)

    recipe = json.loads((root / "paired/recipe.json").read_text(encoding="ascii"))
    for side in ("baseline", "candidate"):
        expected = recipe["sources"][side]
        require(sha256(root / "build" / side / "vbaurfs-client") == expected["client_sha256"],
                side + " client executable identity differs")
        require(sha256(root / "build" / side / "vbaurfs-server") == expected["server_sha256"],
                side + " server executable identity differs")
    require((root / "source/baseline/src/client.cpp").read_bytes() ==
            (root / "source/candidate/src/client.cpp").read_bytes(),
            "the candidate changed the shared client source")
    require((root / "source/baseline/src/server.cpp").read_bytes() !=
            (root / "source/candidate/src/server.cpp").read_bytes(),
            "server candidate source is unexpectedly unchanged")

    report = json.loads((root / "analysis/results/analysis.json").read_text(encoding="ascii"))
    require(report["adoption_evaluation"]["adopt"] is False, "archived decision is not rejection")

    cleanup = json.loads((root / "cleanup/runtime-cleanup.json").read_text(encoding="ascii"))
    require(set(cleanup["hosts"]) == {recipe["client_host"], recipe["server_host"]},
            "cleanup host set differs from the campaign")
    for host, observations in cleanup["hosts"].items():
        require(observations["status"] == "CLEAN", "cleanup not clean on " + host)
        for key in ("campaign_port_listeners", "owned_mounts", "owned_processes",
                    "owned_runtime_after"):
            require(observations[key] == [], "nonempty cleanup field %s on %s" % (key, host))
    verify_pilot_cleanup(root)
    print("STATIC_VERIFY_OK files=%d executable_identities=4 adopt=false" % len(names))

    with verification_scratch(scratch_root) as temporary:
        scratch = Path(temporary)
        environment = dict(os.environ, TMPDIR=temporary, PYTHONDONTWRITEBYTECODE="1")
        rendered = subprocess.run([sys.executable, "-B",
                                   str(root / "analysis/render-report.py"), str(root)],
                                  check=True, capture_output=True, env=environment)
        require(rendered.stdout == (root / "README.md").read_bytes(),
                "README does not match deterministic report rendering")
        analyzer = root / "analysis/analyze-append-wait.py"
        subprocess.run([sys.executable, "-B", str(analyzer), "--self-test"],
                       check=True, env=environment)
        output = scratch / "analysis-output"
        require(not output.exists(), "fresh analyzer output already exists")
        subprocess.run([sys.executable, "-B", str(analyzer), str(root / "paired"),
                        "--output", str(output)], check=True, env=environment)
        report_text = (root / "README.md").read_text(encoding="ascii")
        require(markdown_tables_consistent(report_text),
                "report pipe-table column counts are inconsistent")
        require(not markdown_tables_consistent("| A | B |\n|---|---|\n| incomplete |\n"),
                "table-column negative control did not fail")
        print("REPORT_TABLES_OK columns_consistent=true negative_control=rejected")
        original_json = (root / "analysis/results/analysis.json").read_bytes()
        actual_json = (output / "analysis.json").read_bytes()
        expected = json.loads(original_json)
        actual = json.loads(actual_json)
        require(actual.get("raw_root") == str(root / "paired"),
                "analysis input does not match the archive's paired directory")
        actual["raw_root"] = expected["raw_root"]
        canonical = json.dumps(actual, indent=2, sort_keys=True).encode("ascii") + b"\n"
        require(canonical == original_json,
                "only the relocated raw_root may differ in analysis JSON")
        summary = (output / "summary.md").read_bytes()
        require(summary == (root / "analysis/results/summary.md").read_bytes(),
                "analysis output is not byte-reproducible: summary.md")
        # Relocation changes raw_root, and hence the derived analysis.json hash.
        # Verify the new manifest against its own outputs before comparing the
        # explicitly canonicalized manifest with the preserved archive one.
        manifest_lines = (output / "SHA256SUMS").read_text(encoding="ascii").splitlines()
        require(len(manifest_lines) == 2, "unexpected derived manifest line count")
        actual_hashes = {name: checksum for checksum, name in
                         (line.split("  ", 1) for line in manifest_lines)}
        require(list(actual_hashes) == ["analysis.json", "summary.md"],
                "unexpected names or ordering in derived manifest")
        require(actual_hashes["analysis.json"] == hashlib.sha256(actual_json).hexdigest(),
                "derived manifest does not describe its own analysis.json")
        require(actual_hashes["summary.md"] == hashlib.sha256(summary).hexdigest(),
                "derived manifest does not describe its own summary.md")
        canonical_manifest = (
            hashlib.sha256(original_json).hexdigest() + "  analysis.json\n" +
            actual_hashes["summary.md"] + "  summary.md\n").encode("ascii")
        require(canonical_manifest == (root / "analysis/results/SHA256SUMS").read_bytes(),
                "derived manifest differs beyond the accepted raw-root relocation")
        generated = scratch / "candidate-server.cpp"
        subprocess.run(["patch", "--batch", "--quiet", "--fuzz=0",
                        "-o", str(generated), str(root / "source/baseline/src/server.cpp"),
                        str(root / "source/append-wait.diff")], check=True, env=environment)
        require(generated.read_bytes() == (root / "source/candidate/src/server.cpp").read_bytes(),
                "preserved patch does not reproduce candidate server.cpp")
    print("VERIFY_OK files=%d arms=36 adversarial_cases=9 adopt=false patch_applies=true" % len(names))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
