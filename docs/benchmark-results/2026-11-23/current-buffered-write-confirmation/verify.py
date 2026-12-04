#!/usr/bin/env python3
"""Verify the fresh-current observations without mounts or network access."""
import copy
import importlib.util
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent / "big-write-isolation"
# Keep imported-helper bytecode out of the sealed parent evidence bundle.
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("vbaurfs_base_write_validation", BASE / "validate.py")
BASE_VALIDATOR = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BASE_VALIDATOR
SPEC.loader.exec_module(BASE_VALIDATOR)
ValidationError = BASE_VALIDATOR.ValidationError
require = BASE_VALIDATOR.require


def status(case, name):
    return int((case / name).read_text().strip())


def verify_case(case, full):
    body = json.loads((case / "fio.json").read_text())
    require(len(body["jobs"]) == 1, f"one FIO job: {case}")
    job = body["jobs"][0]
    if full:
        # Reuse the exact option/byte-count checks of the source-isolation study.
        BASE_VALIDATOR.validate_fio(job, status(case, "fio.exit-status"), case.name)
    else:
        require(job["error"] == 0, f"warmup FIO error: {case}")
        require(status(case, "fio.exit-status") == 0, f"warmup FIO exit: {case}")
        options = job["job options"]
        expected = {"rw": "write", "bs": "1m", "size": "64m", "ioengine": "sync",
                    "direct": "0", "end_fsync": "0", "unlink": "1"}
        for key, value in expected.items():
            require(str(options.get(key)) == value, f"warmup option {key}: {case}")
        require(job["write"]["io_bytes"] == 64 * 1024 ** 2, f"warmup write bytes: {case}")
        require(job["read"]["io_bytes"] == 0, f"warmup must not verify: {case}")
    require(status(case, "client.exit-status") == 0, f"client exit: {case}")
    require(job["write"]["runtime"] > 0, f"nonzero write duration: {case}")
    return job


def count(metrics, name):
    return metrics.get(name, {}).get("total", 0)


def verify_cache_flags(metrics, cached):
    if cached:
        require(count(metrics, "client.fuse.direct_write_handles") == 0, "no direct-write handles")
        require(count(metrics, "client.fuse.writeback_cache_requested") == 1, "actual writeback request")
        require(count(metrics, "client.fuse.writeback_cache_disabled_by_direct_write") == 0,
                "cache is not auto-disabled")
    else:
        require(count(metrics, "client.fuse.direct_write_handles") >= 1, "default direct-write handle")
        require(count(metrics, "client.fuse.writeback_cache_disabled_by_direct_write") == 1,
                "default cache auto-disable")


def verify_vbaurfs(case, phase):
    metrics = BASE_VALIDATOR.read_metrics(case / "client-metrics.csv")
    server = BASE_VALIDATOR.read_metrics(case / "server-metrics.csv")
    is_full = not case.name.startswith("warmup-")
    total = 2 * 1024 ** 3 if is_full else 64 * 1024 ** 2
    callbacks = metrics["client.fuse.write.accepted_bytes"]
    require(callbacks["total"] == total, f"FUSE accepted bytes: {case}")
    require(metrics["client.write.async_bytes"]["total"] == total, f"logical accepted bytes: {case}")
    require(count(metrics, "client.fuse.big_writes_requested") == 1, f"big writes requested: {case}")
    require(count(metrics, "client.fuse.max_pages_unsupported") == 0, f"max pages supported: {case}")
    require(count(server, "server.write.retry_before_write") == 0, f"server write rejections: {case}")
    # These are actual requests at both ends. async_flushes/sync_flushes count
    # caller branches, not a complete ledger of logical or attempted WriteFH.
    require(count(metrics, "client.rpc.WriteFH.requests") ==
            count(server, "server.dispatch.WriteFH.requests"),
            f"client/server WriteFH attempt count: {case}")
    verify_cache_flags(metrics, case.name.endswith("-candidate"))
    require(callbacks["min"] >= 4096 and callbacks["max"] <= 2 * 1024 ** 2,
            f"callback size bounds: {case}")
    if is_full and phase == "current-vs-sshfs":
        require(callbacks["count"] == 2048 and callbacks["min"] == callbacks["max"] == 1048576,
                f"matched 1 MiB FUSE geometry: {case}")
    return metrics


def main():
    full = 0
    warmups = 0
    vbaurfs_cases = 0
    summaries = {}
    sample = None
    for phase, prefix in (("current-vs-sshfs", "reference"), ("direct-vs-kernel-cached", "cache")):
        cases = sorted((ROOT / "observations" / phase).glob(prefix + "-[123]-*"))
        require(len(cases) == 6, f"six full cases per phase: {phase}")
        warm_cases = sorted((ROOT / "observations" / phase).glob("warmup-0-*"))
        require(len(warm_cases) == 2, f"two warmups per phase: {phase}")
        for case, is_full in [(c, True) for c in cases] + [(c, False) for c in warm_cases]:
            job = verify_case(case, is_full)
            full += is_full
            warmups += not is_full
            if case.name.endswith("-ssh"):
                client = "sshfs"
            else:
                verify_vbaurfs(case, phase)
                vbaurfs_cases += 1
                if case.name.endswith("-control"):
                    client = "current-direct"
                elif case.name.endswith("-candidate"):
                    client = "current-kernel-cache"
                    if sample is None:
                        sample = case
                else:
                    raise ValidationError(f"unrecognized client role: {case}")
            if is_full:
                summaries.setdefault((phase, client), []).append(job["write"]["bw_bytes"] / 1048576)
    # Negative controls must fail, rather than merely testing helper invocation.
    first = sorted((ROOT / "observations/current-vs-sshfs").glob("reference-1-*"))[0]
    invalid = json.loads((first / "fio.json").read_text())["jobs"][0]
    invalid["read"]["io_bytes"] = 0
    try:
        BASE_VALIDATOR.validate_fio(invalid, 0, "injected incomplete read")
    except ValidationError:
        pass
    else:
        raise ValidationError("incomplete verification read was accepted")
    metrics = BASE_VALIDATOR.read_metrics(sample / "client-metrics.csv")
    invalid_metrics = copy.deepcopy(metrics)
    invalid_metrics["client.fuse.writeback_cache_requested"]["total"] = 0
    try:
        verify_cache_flags(invalid_metrics, True)
    except ValidationError:
        pass
    else:
        raise ValidationError("missing writeback request was accepted")
    require(full == 12 and warmups == 4 and vbaurfs_cases == 12,
            "complete retained role/case coverage")
    for (phase, name), rates in sorted(summaries.items()):
        require(len(rates) == 3, f"three full executions: {phase}/{name}")
        print("RATE %s/%s median_MiB_per_s=%.6f" % (phase, name, statistics.median(rates)))
    print("PASS: 12 full 2 GiB write + CRC-readback cases, 4 warmups, and 12 vbaurfs metric snapshots")
    print("PASS: FIO options, byte counts, process exits, callback bounds and direct/cache role controls")
    print("PASS: injected incomplete-read and missing-writeback checks rejected")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValidationError, KeyError, ValueError, TypeError, IndexError, OSError) as error:
        print("FAIL: %s" % error, file=sys.stderr)
        raise SystemExit(1)
