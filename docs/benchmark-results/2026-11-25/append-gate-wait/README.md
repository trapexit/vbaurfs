# Bounded server waits for contended O_APPEND

Measured on 2026-11-25. The frozen adoption decision is **DO NOT ADOPT**.
The candidate source was not promoted into the working tree, no protocol or
default changed, and no commit was created for this study.

## Question and result

The existing client already retries its first certified pre-write busy append
immediately, then uses 50 us follow-up delays under sustained contention. This
study tested whether a new server-side append transaction could instead wait
up to 250 us for the current gate owner to finish. A timeout retained the normal
`retry_before_write` response, whose contract still certifies that the append
RPC wrote no data before the response.

The wait was observable and suppressed all measured shared-phase client busy
retries. It did not demonstrate a sufficiently robust application-level gain
against same-machine placebo variability under the predeclared adoption gates.
The historical client-only gain is not additive with this result: this campaign
uses a new pinned baseline and candidate, with an identical client on both
sides.

| Gate | Observed | Requirement | Pass |
|---|---:|---:|:---:|
| Corpus integrity and proofs | 36 arms, 9+9 pairs | complete | true |
| Candidate wait engagement | every candidate arm positive | 9/9 arms | true |
| Shared pooled relative gain | 1.805197277349% | >= 1.5% | true |
| Shared positive candidate pair deltas | 6/9 | >= 8/9 | false |
| Shared median candidate delta vs placebo bound | 1.105440424296 vs 24.778558355216 MiB/s | strict > | false |
| Shared client busy-retry reduction | 100% (506 -> 0) | >= 90% | true |
| Single median delta safety | 4.263601223133 >= -39.366390334468 MiB/s | >= negative placebo bound | true |

Shared pooled medians: control A = 179.868472772463 MiB/s; candidate B = 183.115453545761 MiB/s.
Single placebo maximum absolute pair delta = 39.366390334468 MiB/s.

All samples and all placebo arms remain included, including the 24.778558 MiB/s
placebo movement. No outlier was removed, no threshold was relaxed, and the
pooled gain is not presented as a default-changing result. The complete arm
medians and pair deltas are in [the validated analysis](analysis/results/summary.md).
Its machine-readable counterpart is [analysis.json](analysis/results/analysis.json).

## Controlled setup

- Server host `iml39.nyp-lab.ms.com`; client host `iml310.nyp-lab.ms.com`.
- Each arm used a newly launched server, 16 server workers, fresh client mounts,
  and a fresh host-local temporary-filesystem export. The exported storage is
  deliberately not a disk-durability fixture.
- Each arm ran a shared mode with two writers appending to one file through two
  mounts, and a single-writer mode. Every writer issued 1,024 16 KiB appends.
  Shared and single trials therefore contain 32 MiB and 16 MiB of logical payload,
  respectively. Each mode had one excluded warmup and four measured repetitions.
- Every measured file and every warmup file was checked byte-for-byte through
  the backend and across all writers. One deliberately corrupted payload had to
  be rejected by the verifier. These are content-integrity controls, not claims
  of correctness for every append or cancellation interleaving.
- A candidate pair alternated A/B execution order by pair. The logical side, not
  execution order, determines every B-minus-A delta. Nine placebo pairs used the
  baseline server on both sides. Ports were unique per arm and were selected
  after an unused-range check on both hosts.
- Rates were recomputed from accepted `wall_ns` values using exact fractions:
  the logical payload in MiB times 1e9, divided by `wall_ns`. Helper-reported
  rate values were not used for the statistics. An arm rate is the median of
  its four trials; the shared relative comparison uses medians of the pooled
  candidate-side and control-side trials. Pair deltas use equal-weight per-arm
  medians.
- Every paired arm enabled metrics. Server metric snapshots are a single final
  snapshot covering both modes, not mode-attributed server counters. Reasons
  for resonance differences therefore cannot be inferred from that snapshot.
- Both builds used the same client C++ source and byte-identical client
  executable. The candidate delta is confined to `src/server.cpp`; the full
  source snapshots, patch, compiler records, and executable hashes are retained.

| Side | Executable | SHA-256 |
|---|---|---|
| baseline | vbaurfs-client | `2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d` |
| baseline | vbaurfs-server | `596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1` |
| candidate | vbaurfs-client | `2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d` |
| candidate | vbaurfs-server | `737bb35ea940b7bf1d9cfe89038a4430941bd6736e6b6ffba1fd563ef05de06c` |

The full execution recipe is [paired/recipe.json](paired/recipe.json), with the
completion declaration in [paired/driver-complete.json](paired/driver-complete.json).
The per-arm records retain source and binary identities, actual ports, runtime
prefixes, runner exits, load samples and all raw trials and payloads checks.
They bound the measurement context; load samples and fresh per-arm runtimes
are not claims of exclusive host use.

## What the candidate does and does not establish

The candidate added a per-inode condition variable, waiter registrations,
notification when a gate was released, and the bounded 250 us wait. Idle-gate
reclamation checks the waiter count, so a gate cannot be erased while a
registered waiter still holds its reference. A waiter that finds no suitable
release by the deadline returns the existing certified pre-write busy result.
There is no new payload replay, early successful append response, wire-format
change, or client-side ordered execution assumption.

The mechanism counters show positive wait engagement and suppressed shared
busy retries. That is a positive mechanism observation, not an authorization to
promote the change or a universal performance improvement. The candidate did
not meet the favorable-pair or paired placebo bounds.

This campaign does not measure WAN behavior, disk-backed latency, durability,
`O_SYNC`/`O_DSYNC`, large random writes, ordinary positioned writes, or general
filesystem rankings. No additional sequential-write speedup is claimed. The
single-writer placebo comparison is a broad safety check, not a statistical
significance test or a production single-client throughput measurement.
Metrics-off production A/B testing would have been required before promotion,
but was not run because these predeclared gates rejected the candidate.
No expanded production-tree regression battery is claimed for the rejected
candidate.

## Artifacts and verification

- [Frozen protocol](protocol.json): workload, controls, counters, statistics,
  and adoption conditions fixed before the paired run.
- [Server-only patch](source/append-wait.diff), [baseline source](source/baseline/),
  and [candidate source](source/candidate/): private working-tree captures, not
  a claim of a particular git commit.
- [Frozen build records](build-logs/) and [binaries](build/): exact binary pins
  and compiler inputs, rather than an assertion of reproducibility on a new host.
- [Paired raw evidence](paired/): all 36 arms, including warmups, exact payload
  verification, negative controls, metrics, metadata, and runner logs.
- [Analyzer and retained analysis](analysis/): the executed validator and its
  byte-reproducible results.
- [Runtime cleanup](cleanup/runtime-cleanup.json): on both lab hosts the exact
  campaign prefix had no owned client/server processes, mounts, campaign-port
  listeners, or residual runtime directories after the final probe.
- [Separate pilot cleanup](cleanup/pilot-cleanup.json): later removal of generated
  files under the explicitly scoped `vbaurfs-next-perf.hoKe9L.pilot.append-wait`
  client/server directories. This is separate from the retained 36-arm proof.
  Matching server, client, and append-probe processes and mounts numbered zero
  before and after deleting only the enumerated files and then their directories;
  both final runtime directories were absent.
- [Offline verifier](verify.py): checks all archive hashes and file coverage,
  binary identities, patch application, retained decision, and cleanup schemas.
  It also re-runs the analyzer's 9 adversarial self-tests and the full raw
  analysis, requiring identical results after normalizing only the relocated
  `raw_root` field; the summary and manifest must reproduce byte-for-byte.

To verify offline, run from this archive directory with an absolute `TMPDIR` on
a local filesystem. On this NFS-backed host, use a private tmpfs directory:

```sh
SCRATCH=$(mktemp -d /dev/shm/vbaurfs-append-wait.XXXXXX)
TMPDIR="$SCRATCH" python3 -B verify.py .
rmdir "$SCRATCH"
```

The recipe places all verifier-created temporary files under local tmpfs, not
NFS-backed scratch. The verifier reads the archive and creates a new scratch
hierarchy under `TMPDIR`; it does not launch clients or servers, open mounts,
or contact lab hosts, and its successful exit requires scratch cleanup. Its
self-tests cover a known exact computation, a positive comparison, and rejection
for missing completion, a wrong server hash, missing payload proof, a missing
negative control, absent wait engagement, a duplicate metric, an existing output
path, and insufficient performance. Scratch and analyzer output are temporary;
preserved results remain untouched. Capture verification stdout outside the
archive directory, not into its hashed files.

The campaign harness is retained **as executed**. Its source assignments and
private paths are deliberately bound to the original experiment, as are its
expected binary hashes. To re-measure, create a new owned private staging root
with the retained baseline and candidate sources and exact binaries, point
those two assignments to that staging root, and select a fresh range unused
on both hosts. Do not assume the original ports are available. The as-executed
invocation, after those pinned roots existed, was:

```sh
VBAURFS_PAIR_PORT_BASE=40120 \
  bash run-append-wait-paired.sh /absolute/new/paired-confirmation-raw
```

The run used candidate ports 40120-40137 and placebo ports 40220-40237. The
output root must be new and its final name must begin `paired-confirmation`.
A new invocation must go through the same mount, content, negative-control,
metrics and cleanup checks; matching historical numbers under different hosts
or load is not expected. No new measurements were launched by this archive's
verification.
