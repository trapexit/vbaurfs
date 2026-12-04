# Five-pair QD32 comparison

## Result

The bounded server-wakeup candidate is **not supported as a performance improvement** in this experiment. See [the complete paired table](comparison.md) and [validated machine-readable result](comparison.json). The table includes every pair and its median ratios; it is not selected from a broader set of favorable cases.

## Controls

- Five chronological pairs of baseline and candidate server binaries, alternating which server runs first within each pair.
- Ten completed trials total, with exactly 10,000 direct 4 KiB reads per trial.
- FIO external `libaio` engine, `iodepth=32`, 64 MiB source, and fixed random seed.
- Same actual client executable for every case: `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`.
- Server-only swap: baseline `7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff`; candidate `ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979`.
- Metrics disabled during all paired timing. The separate single candidate metrics run is not included in the speed comparison.

Both members of every pair are validated from their raw FIO JSON. The analyzer checks the job options, zero job error, total read bytes and operations, absence of short/dropped I/O, absence of writes, and one completion-latency sample per operation. It also verifies the execution configuration, both binary hashes and the per-run cleanup receipt.

## Timing and statistics

Use `clat_ns` (completion latency), not the optionally present `lat_ns`, for every arm. The comparison does not infer latency from wall-clock elapsed time. Five pairs have one local repetition per variant; they do not replace the broader baseline's five repetitions of each of 48 workload/arm groups.

The comparison shows candidate/baseline ratios, not an SSHFS comparison. Lower latency ratios and higher IOPS ratios favor the candidate. Small variations and the alternating sign of some individual pairs preclude strong equivalence claims. The measured conclusion is absence of a demonstrated benefit in this specific fixture, not a global instruction to revert someone else's uncommitted code.

## Runner limitations

The retained custom `run_fio` wrapper relies on `set -e` for nonzero exits and has no independent per-FIO process deadline or persistent failed-trial `failures.jsonl` path. A failed or hung FIO process therefore aborts or delays the study rather than producing a complete failed-trial receipt. No failed trial is included as a successful measurement, and this is not a fault-injection evidence harness. Future fault and long-running studies should use a failure-preserving, timed runner rather than treating this completed-comparison wrapper as a soak framework.

## Files

- `pair-N-base/` and `pair-N-cand/`: raw receipt, binary arguments, hashes, validation, and cleanup receipt for each case.
- `order.jsonl`: preserved execution order, including the first baseline case recovered from the harness after a local archive-path mistake. No timed result was discarded or reclassified during that repair.
- `candidate-metrics/`: separate schema/byte-count validation and observer samples. `wake_workers` is a computed notification-loop bound per observed submission batch, not an actual-wakeup counter; `active_workers` counts outstanding session requests, not active threads. The [parent mechanism check](../README.md) explains both limits.
- `analyze-wake-pairs.py`: the exact source used for the final comparison. This was copied after the successful raw-data analysis.
- `mount-and-bench.sh`: focused harness, including the explicit QD32 case.
- `harness.sha256`: hashes for the harness and paired driver.

The user-owned private lab root was addressed through SSH for every archive transfer. Earlier calls that ran the low-level FIO helper before mounting or attempted to read the private lab tmpfs locally produced no accepted measurements. The final comparison comes only from completed, independently validated cases.

The [parent report](../README.md) records the overall decision, correctness checks, source provenance, and remaining limitations.
