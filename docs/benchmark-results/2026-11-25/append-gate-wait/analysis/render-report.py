#!/usr/bin/env python3
"""Render the rejected append-wait report from validated retained evidence."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="ascii"))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace_once(text: str, marker: str, value: str) -> str:
    require(text.count(marker) == 1, "report template marker count differs: " + marker)
    return text.replace(marker, value)


def render(root_argument: Path) -> str:
    root = root_argument.resolve()
    recipe = read_json(root / "paired/recipe.json")
    complete = read_json(root / "paired/driver-complete.json")
    analysis = read_json(root / "analysis/results/analysis.json")
    require(complete["complete"] is True and complete["arms_completed"] == 36,
            "the retained campaign is incomplete")
    require(analysis["adoption_evaluation"]["adopt"] is False,
            "this rejected-study template received an adopted analysis")

    summary = (root / "analysis/results/summary.md").read_text(encoding="ascii")
    gates = summary.split("## Pre-registered gates", 1)[1].split(
        "## Per-arm four-trial medians and counters", 1)[0].strip()
    require("1.805197277349%" in gates and "6/9" in gates and
            "24.778558355216" in gates and "506 -> 0" in gates,
            "the observed gate values are not present in the validated summary")
    largest = [line for line in gates.splitlines()
               if line.startswith("| Shared median candidate delta vs placebo bound |")]
    require(len(largest) == 1, "missing shared placebo bound")
    comparison = largest[0].split("|")[2].strip().split(" vs ")
    require(len(comparison) == 2, "invalid delta versus placebo comparison")
    largest_value = float(comparison[1].strip().split()[0])

    executions = [read_json(path) for path in
                  sorted((root / "paired").glob("series-*/pair-*/*.execution.json"))]
    require(len(executions) == 36, "per-arm execution count differs from 36")
    measurement_date = min(meta["started_utc"] for meta in executions)[:10]
    wait_source = (root / "source/candidate/src/server.cpp").read_bytes()
    wait = [value.decode("ascii") for value in
            re.findall(rb"wait_budget\{([0-9]+)\}", wait_source)]
    require(len(wait) == 1, "candidate wait budget is not unique")

    binary_rows = []
    for side in ("baseline", "candidate"):
        expected = recipe["sources"][side]
        for binary, field in (("vbaurfs-client", "client_sha256"),
                              ("vbaurfs-server", "server_sha256")):
            actual = digest(root / "build" / side / binary)
            require(actual == expected[field], side + " " + binary + " identity differs")
            binary_rows.append("| %s | %s | `%s` |" % (side, binary, actual))
    require((root / "build/baseline/vbaurfs-client").read_bytes() ==
            (root / "build/candidate/vbaurfs-client").read_bytes(),
            "the two client executables differ")
    binary_table = ("| Side | Executable | SHA-256 |\n|---|---|---|\n" +
                    "\n".join(binary_rows))

    cleanup = read_json(root / "cleanup/runtime-cleanup.json")
    require(set(cleanup["hosts"]) == {recipe["client_host"], recipe["server_host"]},
            "cleanup hosts differ from the campaign")
    for observations in cleanup["hosts"].values():
        require(observations["status"] == "CLEAN", "cleanup is incomplete")
        require(all(observations[field] == [] for field in
                    ("owned_processes", "owned_mounts", "campaign_port_listeners",
                     "owned_runtime_after")), "cleanup has nonempty observations")
    selftest_log = (root / "build-logs/parent-analysis-selftest.log").read_text(encoding="ascii")
    cases = re.findall(r"SELF_TEST_OK cases=([0-9]+)", selftest_log)
    require(len(cases) == 1, "missing analyzer self-test case count")

    required = ("protocol.json", "source/append-wait.diff",
                "source/baseline/src/server.cpp", "source/candidate/src/server.cpp",
                "analysis/results/summary.md", "analysis/results/analysis.json",
                "build-logs/parent-analysis-selftest.log", "verify.py",
                "paired", "build", "harness")
    for name in required:
        require((root / name).exists(), "required report input is absent: " + name)

    text = (root / "analysis/report.template.md").read_text(encoding="ascii")
    for marker, value in (("{{MEASUREMENT_DATE}}", measurement_date),
                          ("{{WAIT_US}}", wait[0]),
                          ("{{GATE_SECTION}}", gates),
                          ("{{LARGEST_SHARED_PLACEBO_ABS}}", "%.6f" % largest_value),
                          ("{{SELFTEST_CASES}}", cases[0]),
                          ("{{BINARY_IDENTITIES}}", binary_table)):
        if marker == "{{WAIT_US}}":
            require(text.count(marker) == 2,
                    "wait budget must occur in both the method and mechanics sections")
            text = text.replace(marker, value)
        else:
            text = replace_once(text, marker, value)
    require("{{" not in text and "}}" not in text, "unresolved report template marker")
    require(text.isascii(), "report contains non-ASCII text")
    return text


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: render-report.py ARCHIVE_DIRECTORY")
    try:
        sys.stdout.write(render(Path(sys.argv[1])))
    except (OSError, ValueError, KeyError, IndexError) as error:
        raise SystemExit("RENDER_FAIL: " + str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
