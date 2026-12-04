# Immediate-first append retry: adopted candidate

Date: 2026-11-24.

## Result and adopted change

`src/client.cpp` now retries immediately after an append RPC's first
`append_retry_before_write = 0` busy response. That response is the server's
explicit certification that the attempt wrote no bytes. Every subsequent busy
response in the same retry loop incurs 50 us before the next attempt, replacing
the former unconditional 1 ms delay.

The retry bound and timeout handling are unchanged. A retry without the
pre-write certification is still rejected, and a transport failure does not
unlock the append transaction or make an ambiguous payload replayable. The
successful RPC still waits for the server result; this is not an early-response,
write-buffering, or ordered-pipeline change. The protocol and wire format are
unchanged.

The accepted two-dimensional change, combined with the coalesced non-append
pump, removes avoidable append latency without removing any existing
same-file ordering gate.

## Paired result

The candidate series has A = production baseline with a 1 ms busy delay and
B = the immediate-first/50 us candidate. The placebo series uses the baseline
binary for both sides. Alternating pairs reverse the execution order on odd
pairs. All rates below are independently recomputed from accepted byte counts
and `wall_ns`; the helper's displayed `mib_per_second` value is not used as the
source statistic.

| Series/arm | Median rate (MiB/s) | Range (MiB/s) | Measured samples |
|---|---:|---:|---:|
| Candidate A: 1 ms baseline | 127.011369102 | 98.082573052 to 157.186526226 | 36 |
| Candidate B: immediate first, then 50 us | 159.612684242 | 137.822490954 to 167.299661492 | 36 |
| Placebo A: 1 ms baseline | 123.407941295 | 90.416105059 to 154.425846945 | 36 |
| Placebo B: same 1 ms baseline | 119.078623337 | 107.836676635 to 146.214542728 | 36 |

### Fixed promotion criteria versus observations

| Predeclared criterion | Observation | Decision |
|---|---:|---|
| Candidate median B/A gain >= 20% | 25.668029067% | MET |
| Candidate B faster in all nine pairs | 9/9 | MET |
| Candidate median pair delta > placebo maximum absolute pair delta | +31.816398662 MiB/s > 19.649103962 MiB/s | MET |

Candidate pair deltas were +32.293213410, +17.167934654, +29.934542712,
+41.364531131, +29.503612676, +30.436272802, +37.621452622, +36.194074790,
and +31.816398662 MiB/s. The placebo median pair delta was -6.775428405
MiB/s, and its B arm was faster in 3/9 pairs.

The decision is `qualifying gain demonstrated for this paired run`, not a
statistical significance test. The ranges are observed minima and maxima, not
confidence intervals. The analyzer retains all per-pair values and the exact
promotion formulas.

## Workload and controls

Each arm runs an isolated two-writer run on a private warm-tmpfs export:
two threads append 1,024 records of 16,384 bytes each into one shared file,
for 32 MiB total once both writers finish. This reports the shared append
phase, not physical-storage durability.

- The client and server ran on `iml310.nyp-lab.ms.com` and
  `iml39.nyp-lab.ms.com`, respectively. Each arm used a fresh isolated runtime
  and a unique server port, so it did not share a production mount or export.
- Each series has 18 execution arms (two per pair), with four measured
  repetitions per arm. Each side therefore has 36 measured samples; each
  paired series has 72 measured executions, and the two series together have
  144.
- Across all 36 execution arms, 144 measured `shared.results.jsonl` phase
  results and 36 separate `shared-warmup.json` records are retained, for 180
  total phase-result records. Each of the four measured JSONL records per arm
  aggregates that phase's two writers, with 1,024 records per writer.
- The shared mode exercises actual cross-client contention. Retry counters and
  timing records establish that the retry path was reached. Backend-readback
  checks reconcile each run's record count, contents, and final extent.

Payload verification reconciled every measured and warm-up phase's records.
Each raw arm also preserves a deliberately corrupted payload and its
`NEGATIVE_CONTROL_REJECTED` line; all 36 such controls were rejected. This
checks the integrity checker as well as ordinary successful results.

The [older fixed-50 us study](../append-retry-boundary/README.md) and the
rejected ordered-pipeline prototype are not mixed into this result. Their
execution blocks and binaries are excluded. The analyzer retains its inherited
short label `candidate 50 us`; in this package that name includes the important
immediate first retry. No older fixed-delay number is used as a baseline here.
Fresh baseline, candidate, and placebo binaries in this paired study share one
build configuration, so their rates must not be compared with those older
numbers to infer a serial-delta improvement.

## Source and executable binding

| Component | SHA-256 |
|---|---|
| Baseline client executable | `6e8910dfea95197053e9f7988885a92fa983b3300987c34077e566803bafe0d2` |
| Candidate and working-tree client executable | `2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d` |
| Both measured server executables | `f8d955bb80225d6bccdde664dcab989b4730bb9bb1b0f33441957642ebf0de7d` |
| Candidate and working-tree `src/client.cpp` | `525cf83814bcd31974d2a7fdabf90665e2658e807e7c2cdf229e687024a5520f` |

The baseline executable is in `baseline/build/vbaurfs-client`. The candidate
client and server are in `source/baseline-source/build/`. Its modified source
is `source/baseline-source/src/client.cpp`, with the focused change also in
`source/candidate-client.diff`. `source/control-client.cpp` retains the exact
control source.

Before measurement, the non-document build inputs in the working tree were
compared with the retained source tree, after substituting the control client.
They agreed without the accepted two-hunk change. The source tree also pins the
complete set of source dependencies used by the candidate build. Both sides
were rebuilt with the same compiler and flags; `build-logs/` retains the build
receipts.

The local compiler is
`/ms/dist/mstk/PROJ/rhdevtoolset/14.0-rhel9-1/bin/g++`. Its
`-print-file-name=libatomic.a` result supplies the static atomic library. The
source and vendored library must use the same compiler. The complete
`-B` rebuild ensures the vendored archive is also rebuilt with that compiler.
`build-logs/worktree-rebuild.log` records its successful commands;
`source/worktree-client.sha256` records the verified source and binary
identities. The working-tree client was then byte-compared with the tested
candidate and is therefore not a fresh, unmeasured optimization variant.

This does not attribute improvements in prior frozen builds to a compiler
change. The promotion result is strictly the present fresh same-configuration
paired comparison.

## Behavioral verification

The workload verifies shared mutual exclusion through exact decoded record
contents, record counts, and final file extent, rather than inference from
faster timings alone.

The matching candidate and working-tree builds passed all 12 focused checks in
`tools/test-deferred-write-error.sh`. These cover reader visibility, EFBIG
latches at close/later-write/fsync, overlap ordering, disjoint asynchronous
completion, and generic O_SYNC/O_DSYNC waiting and payload correctness:
`build-logs/deferred-test.log` and `build-logs/worktree-deferred-test.log`.

Those 12 checks are not O_APPEND-specific fault injection, and a memory-backed
export is not a stable-storage crash/failure test. No claim is made here that
append-specific transport faults have become replayable, that the initial
one-ms default was globally harmful, or that this result predicts uncontended
append, WAN, disk-backed, or a single-client throughput. The preserved
append-specific POSIX suite agreements remain contracts to retain, not new
coverage added by this probe.

There is no production-wide speedup claim and no reclassification of the NFS,
Samba, SSHFS, or distributed-filesystem comparisons. This was an isolated,
two-mount, same-file, immediate-first retry experiment on the stated lab pair.

## Bundle and offline verification

- `paired/` is the complete raw A/B/placebo record, including outputs,
  metadata, counter samples, backend checks, negative controls, and build
  identities. It includes the separate nine-pair placebo series.
- `analysis/` contains the deterministic JSON, text rendering, and hashes of
  the derived analysis. `harness/analyze-paired-results.py` reproduces it from
  the raw records.
- `harness/` contains the paired driver, mounting/runner scripts, and exact
  probe source. Each arm also records the probe source it compiled. The
  runner compares that probe source on every arm, rather than accepting a
  silently different test program.
- `baseline/` and `source/` preserve the actual binaries, candidate source,
  focused diff, and control client source. Their hashes are checked by the
  raw-analysis identities and the offline checker.
- `build-logs/` contains the fresh-arm rebuilds, working-tree rebuild, and two
  deferred-error test logs. `cleanup/` retains completion and scoped ownership
  cleanup evidence.

Run these checks from this directory without network access, recompilation,
or mutation of the bundle:

```sh
python3 -B verify.py
python3 -B verify.py --self-test
```

The verifier uses the same analyzer module for a byte-for-byte comparison with
the packaged JSON and text analysis. `--self-test` copies only the raw `paired/`
input and the analyzer module into a temporary directory. It removes a copied
execution record and must get a rejection, and changes a copied measured
`trial.wall_ns` and must get a different derived result. It never edits the
sealed inputs and does not unnecessarily copy the binaries or build tree.

The driver helper `run-paired-confirmation.sh` expects the original paired
layout and is retained for reproducibility; do not point its cleanup logic at
an unrelated working tree. Its captured `script_sha256` and raw metadata pins
identify the exact scripts used. `cleanup-runtimes.py` is the completed
experiment's scoped cleanup receipt, with the corrected nested runner status
check; it is not an invitation to remove arbitrary runtimes.

To regenerate only the sealed file manifest after viewing or copying the
bundle:

```sh
python3 -B verify.py --write-manifest
```

`SHA256SUMS` excludes itself, is closed after all included files are written,
and contains no live log. The verifier checks that every non-manifest file is
listed exactly once, that no file is unlisted, and that every listed file has
its expected bytes. No network or old absolute source path is needed by the
offline verifier.
