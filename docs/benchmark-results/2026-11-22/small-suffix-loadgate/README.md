# Small-suffix transport load gate: measurements and evidence

## Result

A narrowly scoped client-transport change improves the measured 64 MiB append
microprobe, but it does **not** establish a general write-speed improvement.
The broader cached/uncached matrix is favorable to vbaurfs under its exact
fixture, while the same matrix does not demonstrate a general improvement over
its own vbaurfs baseline.

These are independent observations. Do not combine the paired ratios, the
broader medians, or earlier source/build snapshots into one score.

### Focused paired workloads

| Workload | Meaning of speedup | Median pair ratio | Observed pair range | Candidate faster / slower / equal |
|---|---|---:|---:|---:|
| Random 4 KiB write, QD1 | Baseline-completion time / candidate-completion time | 0.9885x | 0.8851x-1.1102x | 4 / 5 / 0 of 9 |
| 64 MiB append microprobe | Baseline-completion time / candidate-completion time | 1.1325x | 1.0375x-1.2431x | 9 / 0 / 0 of 9 |
| Random 4 KiB write, QD32 | Candidate throughput / baseline throughput | 0.9505x | 0.8887x-1.2538x | 2 / 3 / 0 of 5 |

For the append case, eight of nine pair log-ratios exceeded the maximum
absolute same-binary placebo log-ratio. The descriptive placebo ranges were
0.9518x-1.0573x for append, 0.8662x-1.1938x for QD1, and 0.8445x-1.0781x for
QD32. The QD1 and QD32 candidate medians lie inside their noisy placebo ranges.
These are observations, not significance tests or confidence intervals.

The original ungated candidate is not the delivered candidate. Its earlier
measurements (0.9301x QD1, 1.0869x append, and 0.9488x QD32) remain preserved
as a rejected experiment, not silently substituted for the load-gated results.

### Broader matrix

The independently regenerated [full-matrix comparison](full-matrix-comparison/comparison.md)
validates 205 FIO files, 370 FIO job rows, 40 metadata files, 103 metrics, and
five repetitions **per leg**. FIO transfer units are MiB/s of per-trial sums of
FIO-internal per-job bandwidth, not complete-trial throughput. Metadata units
are operations/s. Success is an integrity condition, not a verdict that vbaurfs
is faster.

The separate [complete-trial derivation](complete-trial-comparison/comparison.md)
uses the same preserved runs, but divides aggregate direction-specific
`io_bytes` by each FIO process wrapper's start-to-end interval. It retains the
same original baseline-leg SSHFS reference selections and also considers the
strongest external cached median across both legs. This is a reanalysis, not a
new measurement campaign or a replacement for the original records.

Under complete-trial MiB/s, all three cached-SSHFS comparisons favor vbaurfs in
16 of the 17 primary metrics: seven of eight FIO workloads and all nine cached
metadata operations. This applies to the baseline against its original
reference selections, the candidate against those same selections, and the
candidate against the strongest external cached median across both legs. The
exception is `multi-write-1m-x4`, where the candidate's ratios are 0.812475
against its original reference and 0.795466 against the cross-leg selection.

The following table retains the original internal-bandwidth comparison for
continuity; its metadata outcomes use operations/s.

| Original internal-bandwidth/metadata comparison | Result |
|---|---|
| vbaurfs baseline vs cached SSHFS reference selected per metric in the baseline leg | Baseline higher in 17/17 |
| Candidate vs the same per-metric reference selection | Candidate higher in 17/17 |
| Candidate vs the stronger cached-SSHFS median for each variant across both legs | Candidate higher in 17/17 |
| Candidate uncached vbaurfs vs baseline-leg uncached SSHFS 3.7.7 | Candidate higher in 9/9 |
| Candidate vs its own vbaurfs baseline, over the 17 primary metrics | Candidate higher in 1 and lower in 16 median comparisons |

Cached SSHFS 3.7.3, 3.7.7, and four-connection 3.7.7 variants are kept visible
in the full table; the selected reference does not discard the other arms. A
separate uncached SSHFS 3.7.7 metadata control is also retained. The candidate
has the selected-reference advantage in this dataset even though one of its 17
candidate/baseline medians is higher. Both vbaurfs legs were favorable to the
SSHFS references before attributing any focused transport improvement.

The matrix write workloads are sequential 1 MiB buffered writes, sequential
1 MiB fsync writes, and four-job 1 MiB writes. Its 4 KiB QD1 and QD32 random
workloads are reads. **There is no random-write FIO phase in this matrix.** The
original 17/17 and derived complete-trial 16/17 cached comparisons, as well as
the 9/9 uncached metadata comparison, neither retest nor supersede the separate
random-write QD1/QD32 deficits.

The full legs are chronological blocks, not adjacent per-trial A/B pairs. The
retained harness defines the cache settings, exported data, mount options,
compiler/build receipts, and execution order. Nevertheless,
host load and protocol/server experiences elsewhere in those blocks can differ;
small candidate/baseline deltas cannot be attributed solely to this source
change. This is not a universal ranking, a shared-NFS result, a physical-disk
benchmark, a WAN benchmark, or proof of local-filesystem-equivalent latency.
Local tmpfs is a control, not another network protocol. Samba and NFS are not
measured on this private fixture.

## What changed

The client has an existing direct small-suffix path that avoids copying a
frame's suffix into an owned outbound buffer. The motivating risk is ordering:
that path must not let a later payload bypass earlier bytes queued on the same
connection. The load-gated revision therefore refuses that direct path for a
nonzero suffix whenever another RPC is outstanding on that connection. For a
nonzero suffix, it requires all of the following:

- no send in progress and an empty output buffer;
- the payload suffix is no larger than 64 KiB; and
- exactly one outstanding RPC on that connection, which is the current request.

Zero-payload and rejected cases are covered by the fake-peer unit checks. The
partial-frame path copies the still-unsent prefix and/or suffix into owned
storage when need be. Header bytes remain in the outbound buffer for that case;
there is no claim that every direct frame becomes zero-copy end to end.

There is no new protocol opcode, wire flag, or relaxed synchronization rule.
The [preserved two-revision diff](functional/source-vs-first-candidate.diff)
and reviewed [transport patch](functional/loadgate-client-transport.patch)
show the actual boundary. The change is private client send scheduling, not a
server feature negotiated over the wire.

## Source and binary identity

The hashes here are SHA-256 prefixes for readability; the complete 64-character
values and source-layout bindings are in the raw validation reports. They are
file/binary identities, not inferred Git commits.

| Item | SHA-256 prefix |
|---|---|
| Baseline client executable | `6ae3b817a7725509` |
| Candidate client executable | `d08c2b3682d47c89` |
| Frozen server executable used by the candidate experiments | `a6c76d127a30764c` |
| Baseline `src/connection_pool.cpp` | `f5ccb4c51bbc7dfe` |
| Candidate `src/connection_pool.cpp` | `7e573ec0c2119897` |
| Common `src/client.cpp` in the paired arms | `f0710bd7691e6971` |
| Unchanged `src/metrics.cpp` used by the paired arms | `9724d7be6c3055e0` |

The baseline and candidate paired clients were built from different source
archives, not by swapping captions on one executable. The paired driver hashes
the supplied client executables and server before starting and requires the
role-specific SHA-256 pins. It rehashes those inputs at completion to catch
mid-run replacement; there is no client `--binary-pin` option. The candidate
full-matrix wrapper pins its server selection to the frozen
`snapshot/build/vbaurfs-server` copy.
The full comparator independently checks both runtime server manifests and the
corresponding source/binary/identity manifests against
`a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0`.

The server binary used for local functional tests has a separately reported
hash and is **not** represented as the frozen A/B server binary.

## Paired methodology and interpretation bounds

- Each workload has independent source/data directories. Every measured pair
  compares two real processes with explicit labels and executable pins.
- Baseline-vs-baseline placebo comparisons show ordinary serial-run variation.
  Each group starts with a warmup that is not scored.
- The QD1 and append phases each contribute 36 measured executions: 18 baseline,
  9 candidate and 9 placebo. QD32 contributes 20: 10 baseline, 5 candidate and
  5 placebo, because it has no candidate-vs-placebo pairs. The 92 measured
  executions plus nine warmups yield the validated total of 101 execution
  records.
- Only 46 are candidate-vs-baseline or placebo-vs-baseline pairs; a placebo pair
  is not counted as a redundant candidate comparison.
- Payload agreement is separately checked in 49 content-comparison rows. The
  first ungated warmups use one combined three-arm row per workload, not three
  fabricated warmup-pair rows.
- Random-write FIO durations are millisecond integers, not an independent
  high-resolution per-call latency distribution. The median and all individual
  paired outcomes are therefore retained.
- The metrics parser rederives every JSON delta as after-minus-before. Missing
  ordinary counters are not converted to zero. Aggregate counters have
  count/total/min/max units, not percentile meanings.
- Fake-peer unit probes, not an interpretive grep of one aggregate counter,
  qualify the routing predicate. The shipped performance runs do not add a new
  per-operation payload-kind counter that would perturb the timed paths.
- Full-matrix performance runs use `metrics=0`. Their separately preserved
  metrics are fresh-process aggregate snapshots and are
  not latency percentiles.

The targeted append improvement supports the gate for a small-response or
append-like suffix. It must not be extrapolated to QD1/QD32 random writes,
metadata latency, or every filesystem operation.

## Functional checks

| Check | Result |
|---|---|
| Revised-candidate source, ordinary unit run | 189 passed, 0 failed |
| Revised-candidate source, explicit `VBAURFS_METRICS=1` unit run | 189 passed, 0 failed |
| Focused deferred-write-error suite | 12 PASS lines, exit 0 |
| Old-ungated-source negative control, explicit `VBAURFS_METRICS=1` | 188 passed, 1 failed |
| Old-ungated-source negative control, ordinary unit run | 189 passed, 0 failed |

The negative control is intentional: it fails the queued-header direct-response
case, proving that the test discriminates the revised predicate rather than
being an always-green echo. [Independent review](functional/independent-review.md)
evaluated the exact candidate source and recommended the strongest available
controls rather than assuming that a successful benchmark was semantic proof.

The deferred-write-error checks cover close/later-write/fsync EFBIG reporting,
overlap ordering, disjoint asynchronous completion, O_SYNC/O_DSYNC blocking,
and payload preservation. They do not certify every concurrent timing
interleaving, all filesystem operations, or all possible partial sends.

## Offline validation and packaging

Both paired datasets have raw receipts, execution configs, metrics_deltas,
source manifests, and validator scripts. The accepted pair validator was run
offline against the preserved data and recompute its reported summaries rather
than trusting a hand-edited JSON file. Its report is
[loadgate-paired-verification.json](loadgate-paired-verification.json).

The rejected ungated experiment has an independently valid original report:
[rejected-ungated-paired-verification.json](rejected-ungated-paired-verification.json).
Running the **new** load-gated verifier against that old tree intentionally
exits 1 with `incompatible identity: candidate`; see the
[stale-candidate-rejection log](functional/stale-candidate-rejection.log).
The two source/binary identities are not interchangeable.

The full-matrix validator checks exact five-repetition coverage, FIO job counts
and errors, metadata counts and payloads, trial order, source/binary identity,
the shared server pin, `metrics=0`, and cleanup. Its workspace and bundled
copies are byte-identical. It rederives 17 primary and nine uncached
comparisons from the raw files. The final [validation log](full-matrix-comparison/validation.log)
uses the baseline and candidate roots retained in this same bundle.

Baseline native capture has a preserved initial adapter status of 1 paired
with an original harness status of 0 and an explicit zero-workload-rerun
recovery record. The candidate native capture returned 0 normally. The
validator's original, incorrect assumption that every native layout required
that failed-adapter receipt was corrected without relaxing the baseline
recovery checks. The bundle retains evidence for the original-recovery baseline
and normal-zero candidate outcomes. No additional synthetic native-status
controls have retained fixtures or case-level outputs here, so the package does
not claim a replayable unrelated-recovery, ambiguous-status or falsified-rerun
control battery.

The candidate's outer `exit-status.txt` was omitted by the invoking shell even
though its observed outer tool return was 0. Its zero status is now explicitly
recorded from that observed return, with the inner-harness-zero and
`COMPARISON_COMPLETE` checks documented in
[controller-status-receipt.txt](full-matrix/provenance/controller-status-receipt.txt).
No benchmark was rerun and no measured data was changed to supply this receipt.
The original scratch capture was not rewritten to manufacture it.

The [final cleanup receipt](cleanup.txt) records removal of only the unique
private campaign roots after exact mount/process checks. Shared toolroots and
other vbaurfs resources were not targeted for deletion.

Finally, FIO success and verified request/response traffic are not
byte-for-byte equivalence proofs for every large transfer. Metadata helper
payloads and the explicitly content-compared workloads are kept distinct from
that limitation. `SHA256SUMS` binds the retained evidence; its own hash is
excluded to avoid recursive manifest definition.

## Reproduction notes

The retained harnesses and source archives are source-bounded evidence, not a
platform-independent installer. They preserve absolute lab paths for audit;
recreating the fixture on other hosts requires staging matching toolroots and
replacing session-specific paths, not merely rerunning a stale root name.

From this bundle, the offline comparisons can be rerun on a checkout where
this directory exists:

```sh
work=$(mktemp -d "${TMPDIR:?set TMPDIR}/vbaurfs-recheck.XXXXXX")
python3 -B tools/verify-paired-loadgate.py loadgate-paired \
  --report "$work/paired-verification.json"
python3 -B tools/compare-loadgate-controlled.py \
  --baseline-root baseline-full --baseline-label baseline-full \
  --candidate-root full-matrix --candidate-label loadgate-controlled-full \
  --output "$work/internal-bandwidth"
python3 -B tools/compare-complete-trial.py \
  --baseline-root baseline-full --baseline-label baseline-full \
  --candidate-root full-matrix --candidate-label loadgate-controlled-full \
  --output "$work/complete-trial"
```

All reports go below the newly created `$work` directory. The comparison tools
refuse pre-existing output directories rather than silently reusing stale
success artifacts. The [complete-trial validation log](complete-trial-comparison/validation.log)
retains the successful command line and observed receipt-count markers. This
derivation revalidates the same input identities and five-repetition coverage,
and computes 400 external FIO trial values; its favor counts are not validation
success conditions.

The controller scripts retained in `tools/` are the exact experiment source,
and `sources/` preserves the corresponding complete source archives. Exact
live-host fixture roots are disclosed in the captured runtime configs. This
does not claim that a deleted scratch directory or a different host will
produce the same numbers.
