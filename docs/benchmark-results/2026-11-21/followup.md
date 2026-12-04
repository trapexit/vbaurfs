# Source-bound private follow-up: performance and allocation attribution

**Measurement period:** 2026-11-20 through 2026-11-21  
**Scope:** the same `iml39` server / `iml310` client laboratory used by the
original network-filesystem comparison.

This follow-up does not rewrite the original Class A tables in
[`../../network-filesystem-comparison.md`](../../network-filesystem-comparison.md).
It separates (1) a later source-bound comparison from (2) a diagnostic
counterfactual that changes allocation behavior. The counterfactual is not a
production optimization or a substitute for real filesystem semantics.

## Result in brief

The later comparison completed five repetitions of each of 17 workloads. Against
the strongest SSHFS arm for each workload, vbaurfs had the higher observed
median in **14 of 17** workloads. Three medians remained lower:
`multi-write-1m-x4`, `rename`, and `unlink`.

**The target of exceeding the strongest SSHFS arm on all 17 workloads has not
been achieved.** These are measured medians on a noisy shared test host, not
confidence intervals, a universal protocol ranking, or a claim of
local-filesystem-equivalent performance.

The full comparison used the source-bound binaries recorded below. Its saved
medians use MiB/s for sequential and parallel transfers, reads/s for random
reads, and complete operation sequences/s for metadata.

| Workload | Unit | vbaurfs median | Best SSHFS arm | Best SSHFS median | vbaurfs / SSHFS | Observed result |
|---|---|---:|---|---:|---:|---|
| `write-buffered-1m` | MiB/s | 807.264 | 3.7.7 x4 | 575.855 | 1.4019 | above |
| `read-buffered-1m` | MiB/s | 648.790 | 3.7.3 | 572.604 | 1.1331 | above |
| `read-direct-1m` | MiB/s | 968.082 | 3.7.3 | 406.932 | 2.3790 | above |
| `write-fsync-1m` | MiB/s | 607.892 | 3.7.7 x4 | 469.046 | 1.2960 | above |
| `multi-read-1m-x4` | MiB/s | 1339.781 | 3.7.3 | 860.015 | 1.5579 | above |
| `multi-write-1m-x4` | MiB/s | 934.752 | 3.7.7 x4 | 1184.959 | **0.7888** | below |
| `randread-4k-qd1` | reads/s | 4508.297 | 3.7.3 | 3307.422 | 1.3631 | above |
| `randread-4k-qd32` | reads/s | 10002.590 | 3.7.3 | 9390.235 | 1.0652 | above |
| `mkdir` | operations/s | 1551.419 | 3.7.7 | 1241.755 | 1.2494 | above |
| `create_write_close` | operations/s | 1356.708 | 3.7.7 | 884.575 | 1.5337 | above |
| `stat` | operations/s | 5825.009 | 3.7.3 | 4678.872 | 1.2450 | above |
| `open_read_close` | operations/s | 3485.938 | 3.7.7 | 2091.396 | 1.6668 | above |
| `chmod` | operations/s | 4809.749 | 3.7.3 | 2362.296 | 2.0360 | above |
| `rename` | operations/s | 1385.107 | 3.7.7 x4 | 1402.440 | **0.9876** | below |
| `readdir` | operations/s | 1880.568 | 3.7.3 | 644.514 | 2.9178 | above |
| `unlink` | operations/s | 1946.951 | 3.7.3 | 2098.613 | **0.9277** | below |
| `rmdir` | operations/s | 2723.221 | 3.7.3 | 2310.537 | 1.1786 | above |

Values above were computed from
[`analysis/summary.json`](followup/analysis/summary.json); the complete ranges
and per-repetition data are in
[`analysis/tables.md`](followup/analysis/tables.md) and
[`analysis/trial-results.csv`](followup/analysis/trial-results.csv).
The matrix’s raw FIO, metadata, and runtime records are in
[`comparison-raw`](followup/comparison-raw/).

## Source and binary provenance

The comparison and the allocation control use the same pinned client/server
pair:

- Source archive: [`source/source.tar`](followup/source/source.tar), SHA-256
  `ae55b2b5b78c59bbc0e15d26c255462b7d8f2f8befdc31a06cba3a60667bab83`.
- `vbaurfs-client` SHA-256:
  `375151327c37c05f0b8e2f0877d742468c59a3f38eb38e496cf286714143bfd7`.
- `vbaurfs-server` SHA-256:
  `1f3b4c0d165a4ff5b3703d5868bc13fbb2d184e3079b14d8eeb956497206501b`.

The copied [build and source manifests](followup/comparison-input/) and the
actual [runtime hashes](followup/multiwrite-fallocate-symmetric-01/raw/runtime/)
bind those binary hashes to the work performed. The checksum manifest is
[`SHA256SUMS`](followup/SHA256SUMS). It covers every file in the evidence bundle
except itself. Per-run authentication token files are intentionally absent.
This remains a private laboratory evidence pack, not a production release or a
claim that the dirty worktree was converted into a release commit. The exact
`/dev/shm/vbaurfs-perf.dGC8pEjy` staging root was checked for related mounts
and processes, then removed on the local host, iml310, and iml39; the resulting
receipts are in [`cleanup-lab.txt`](followup/cleanup-lab.txt). This is a scoped
resource-ownership check, not a claim about unrelated listeners or services.

## Symmetric FAllocate counterfactual

This bounded control was designed after write-phase counters and callback
counts identified `FAllocate` as a candidate contributor. Earlier trace timing
was excluded from the verdict: its callback instrumentation changes timing.
The values below come only from the completed **non-trace** control.

Each FIO command ran four writers, each writing a separate 512-MiB file, for 2
GiB per trial. The options were `ioengine=sync`, `direct=0`, `end_fsync=0`, and
`unlink=1`. Five repetitions alternated the default and `none` variants within
each pair, reversing the order on even repetitions. Both vbaurfs and the
SSHFS 3.7.7 x4 comparison arm used the same test server export. There was no
production configuration flag that disabled allocation.

The arm named `keep` in the receipts means **the unflagged FIO default
allocation flavor** (`fallocate: null` in that build's per-job JSON). It does
not mean `--fallocate=keep_size`. The other arm explicitly supplied
`--fallocate=none` and recorded `fallocate: "none"`.

Timing is the complete command wall time from `start_epoch_ns` to
`end_epoch_ns` in `trial-order.jsonl`, not FIO's shorter write-only runtime.
Reported percentages compare the medians of the two groups; they are not
median-of-paired-differences values.

| Protocol arm | Default median (s) | None median (s) | Difference of medians (s) | Reduction vs default | Default / None per-repetition differences (s) |
|---|---:|---:|---:|---:|---|
| vbaurfs | 2.143075 | 1.618485 | 0.524589 | 24.5% | 0.695648, 0.537402, 0.495263, 0.470327, 0.681272 |
| SSHFS 3.7.7 x4 | 1.733765 | 1.704356 | 0.029409 | 1.7% | 1.989420, 0.100873, 0.056316, -0.073138, 0.056909 |

All five vbaurfs paired differences were positive. The separate, earlier
vbaurfs-only ten-trial control was also positive in every pair: differences
were 0.521884, 0.697019, 0.831234, 0.680942, and 0.646833 seconds, with a
0.680942-second difference between the two group medians.

For the symmetric run's vbaurfs arm, cumulative `client.rpc.FAllocate.requests`
and `server.dispatch.FAllocate.requests` both ended at 20, and the server
`server.request.FAllocate.worker_ns` summary has 20 observations. These are
vbaurfs counters only: no SSHFS operation count is inferred from them. Raw
worker timing is preserved, but the wall-clock control, rather than a sum of
parallel worker durations, determines the counterfactual delta.

### What the control does and does not establish

It establishes that, for this particular vbaurfs workload and backend,
removing FIO's default preallocation phase materially reduces complete command
wall time. The much smaller SSHFS median difference and the negative and small
paired values outside its first outlier require caution: they are not a clean
constant-cost estimate for SSHFS. No fixed number of seconds per protocol is
claimed.

The control therefore supports FAllocate as a substantial contributor
to this vbaurfs write envelope. It does **not** establish that dropping
allocation is a valid filesystem fix. The current server handler calls native
`fallocate(2)` and propagates errors. Preallocation has allocation and
error-reporting semantics; skipping it changes behavior and can defer failures
until later writes or close. The control says nothing universal about other
backends, other FIO flavors, or production applications.

The measured source also does not justify attributing the entire saved worker
duration to one backend syscall alone or claiming a safe optimization from
`--fallocate=none`. No product call was disabled, no fallback was introduced,
and no score in the 17-metric comparison was obtained with the counterfactual
flag.

## Validation and reproducibility

The [validator](followup/harness/validate-fallocate-control.py) used only the
JSON receipts listed in `trial-order.jsonl`. For the symmetric run it checked:

- 20 trials and 80 FIO jobs, with 2 GiB written per trial;
- exact intended arm, repetition, target directory, and allocation flavor;
- alternating default/none order and monotonic timestamps per protocol;
- zero `job.error`, `write.short_ios`, and `write.drop_ios`;
- exactly 512 one-MiB writes and 512 MiB in each job;
- no unexpected JSON and no leftover `.tmp` outputs; and
- 20 cumulative VB requests and 20 worker-summary observations.

The [validation log](followup/multiwrite-fallocate-symmetric-01/validation.log)
and [computed summary](followup/multiwrite-fallocate-symmetric-01/analysis.json)
are preserved. A deliberately added `.tmp` file in a disposable hard-linked
copy was rejected before any summary was emitted. The smaller ten-trial control
also passed validation. Both actual control runs returned
[`driver.status = 0`](followup/multiwrite-fallocate-symmetric-01/driver.status);
the symmetric run additionally returned
[`artifact.status = 0`](followup/multiwrite-fallocate-symmetric-01/artifact.status).
The older control's original launcher collected only its driver logs; its raw
completed-run directory was recovered afterward as described in
[`artifact-recovery.txt`](followup/artifact-recovery.txt).

The current [launcher](followup/harness/launch-measured-case.sh) recovers the
complete artifact directory after a successful run. Invalid
`CASE_FALLOCATE_AB=2` was independently rejected by the launcher before its
benchmark invocation; see
[`invalid-fallocate-flag.log`](followup/harness/invalid-fallocate-flag.log).

## Remaining work and explicit limits

- The 14-above/3-below score is not the requested 17-above outcome.
- The rename and unlink differences are small enough that these five-repetition
  medians should not be dressed up as a complete statistical ranking; the
  parallel-write deficit is materially larger and remains unresolved.
- The FAllocate result is a mechanism attribution and counterfactual, not a
  semantic-preserving fix. It does not make all backend or write-window costs
  disappear.
- No failure was suppressed, no fair-comparison arm was weakened, no temporary
  trace timing was promoted to a production performance result, and no new
  release or commit is claimed.
