# Paired read-cache and multi-write allocation studies

## Decisions

This bundle contains two separate, controlled experiments against the same
source/binary pin. It documents candidate adjudication, not a claim of a new
production optimization.

1. **Read-cache mode:** do not change the default. Nine buffered-mode/direct-mode
   pairs gave a 2.245% median paired improvement, with 5 favorable and 4
   unfavorable pairs. The median is inside the measured same-binary placebo
   range. The protocol verdict is `NO_DEMONSTRATED_GAIN`.
2. **Four-job sequential writes:** preallocation is the principal measured
   setup cost in this fixture. Explicit FIO `--fallocate=none` improved all
   five vbaurfs pairs and removed the complete-trial deficit against
   four-connection SSHFS. This is application/workload guidance, not permission
   for the filesystem to ignore required allocation reservations.

No product source change was applied from these experiments. The read-mode
comparison was made with configuration-only roles on byte-identical clients;
the allocation study changed a controlled FIO input, not vbaurfs. This is a
measurement pin, not a claim that the experiment snapshot is the repository
HEAD or that it contains unrelated pending work.

## Source and runtime identities

| Input | SHA-256 |
|---|---|
| Source archive | `485c813e4f9ba55197e36bbe8500130cc3c15d3e2e8a92ccbb9a3359300047ad` |
| `src/client.cpp` | `f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999` |
| `src/connection_pool.cpp` | `7e573ec0c21198970870548c3a946beaa72275173d9cdbb0985b630c286e7754` |
| Control, candidate, and placebo read clients | `d08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a` |
| Shared server | `a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0` |

The studies used separate client and server hosts, private exports and
mountpoints, repeated temporaries, and pinned tools. FIO is 3.35 and the
four-connection SSHFS arm is 3.7.7. The preserved source archive and the
accepted client/server binary receipts are under `fallocate-pair/provenance`;
the read study's input hash set is in `read-pair/provenance/sha256.json`.
The exact config for each read role is preserved under `read-pair/configs`.

These are not hermetic third-party tool bundles or portable binary releases.
The preserved probe provenance records the real plugin/library locations.
Launch helpers preserve the original lab paths; re-execution elsewhere requires
explicit host/path changes and fresh binary hash gates. Do not silently reuse
an unpaired local build.

## Read-cache experiment

The control/placebo effective configuration has `direct-read=1` (enabled), and
the candidate has `direct-read=false`. The client source and executable hashes
are identical in all three roles; the driver separately mounted each role,
checked its effective config, and froze the remaining settings, server,
workload, and input. Metrics were enabled.

Each repetition had two measured baseline/candidate executions and two
baseline/placebo executions, with order alternated. Nine repetitions therefore
produced 36 measured FIO executions. There were also three warmup executions,
one per role. The raw `*.fio.json` file count is 39. This is not 18 independent
baseline repetitions: each baseline is shared by the two comparisons for its
repetition, as the paired-comparison records make explicit.

The primary metric is 1 GiB divided by the complete FIO-process wrapper
interval. FIO-internal read bandwidth is retained separately; it is not
substituted for complete-trial rate.

| Comparison | Median paired speedup | Favorable / unfavorable pairs | Minimum / maximum pair | Placebo log-noise bound |
|---|---:|---:|---:|---:|
| Complete wrapper interval | 1.022456x | 5 / 4 of 9 | 0.870886x / 1.074181x | -0.046042 to +0.046042 |
| FIO-internal read rate | 1.020179x | 5 / 4 of 9 | 0.854915x / 1.081906x | -0.050883 to +0.050883 |

The placebo complete-interval range is 0.955002x to 1.047050x. The candidate
median is inside that range. The recorded promotion rule required all pairs to
favor candidate and a median log-speedup greater than the largest absolute
placebo log change. It failed, so the small positive median is not an
improvement claim. The bounds and all favorable-pair counts are descriptive,
not a significance test or a proof of equivalence.

### Read payload evidence and boundary

The accepted executions checked full-file mounted reads against the complete
server-side template and compared the resulting hashes. They also checked
read-path engagement, input/config identity, and successful operation counts;
post-execution immutability and cleanup records are retained in `read-pair/`.
Source-template and final-template hashes are separate input checks, not
checksums hard-coded in this report.

The read template repeats a 1 MiB block containing all 256 byte values. The
full-file equality checks are meaningful for that fixed payload and the exact
1 MiB-offset workload, but the repeated content is not independent,
position-varying proof for every possible read. This study does not claim
universal output identity across all platforms, workloads, or future source
versions. Raw metrics are fresh-process cumulative `count,total,min,max`
records, not percentiles.

## Four-job sequential-write allocation experiment

Each trial wrote 2 GiB in four distinct files using FIO `ioengine=sync`, 1 MiB
write blocks, `size=512m`, `direct=0`, `end_fsync=0`, and `unlink=1`, on one
mount. `keep` means the default FIO invocation with no explicit `fallocate`
option; `none` explicitly adds `--fallocate=none`. Both arms used the same
variants. Metrics were enabled throughout this A/B.

Five repetitions per target ran `keep/none` for odd repetitions and
`none/keep` for even repetitions, yielding 20 trials and 80 completed
file-writing jobs. The receipt validation checks the exact alternating
identities, four jobs per receipt, zero FIO errors, exact per-job byte count,
and the actual recorded `fallocate=none` option for the `none` variants.

| Target and setup | Complete-trial median (MiB/s) | FIO-internal aggregate median (MiB/s) | Median residual (s) |
|---|---:|---:|---:|
| vbaurfs keep | 924.001 | 2839.077 | 1.463 |
| vbaurfs none | 1227.313 | 2796.303 | 0.925 |
| SSHFS 3.7.7, four connections, keep | 1156.549 | 2564.011 | 0.901 |
| SSHFS 3.7.7, four connections, none | 1217.898 | 2552.046 | 0.852 |

The derived `fallocate-pair/.../receipts/fallocate-analysis.json` preserves
every repetition and raw receipt hash. "Residual" means the FIO process
wrapper interval minus the longest reported job runtime. It is not a proven
contiguous teardown interval, and the whole-job records do not establish exact
per-file start alignment or connection ownership.

| vbaurfs pair (repetition) | none/keep complete rate | Reduction in residual (s) |
|---:|---:|---:|
| 1 | 1.3843x | 0.666 |
| 2 | 1.2812x | 0.467 |
| 3 | 1.2830x | 0.515 |
| 4 | 1.3798x | 0.629 |
| 5 | 1.1401x | 0.272 |

Every vbaurfs pair improved. The FIO-internal medians remained near 2.8 GiB/s
while the complete-trial medians reversed the default-mode deficit. This is a
mechanism attribution for this setup, not evidence that all filesystem writes
benefit from bypassing reservations. The SSHFS-specific outlier and all of its
raw outcomes are retained; no repetition was discarded.

The separate baseline's local-tmpfs default trials (metrics off, a different
fixture interval rather than a metrics-on comparison) had medians of
1802.042 MiB/s complete rate, 1.017 s residual, and 19098.366 MiB/s summed FIO
internal write bandwidth. Those five trials are preserved for context in
`baseline-local-context/`; they do not show that residual is uniquely caused by
networking, and they must not be mixed into the metrics-on paired statistics.

### Lifecycle counters

The captured aggregate vbaurfs client metrics for this allocation run are:

| Counter | Count | Total (ns) | Mean (ns) |
|---|---:|---:|---:|
| `client.fuse.create.latency_ns` | 40 | 8034325 | 200858.125 |
| `client.fuse.fallocate.latency_ns` | 20 | 2755469650 | 137773482.5 |
| `client.fuse.flush.latency_ns` | 80 | 723631 | 9045 |
| `client.fuse.release.latency_ns` | 80 | 1306636 | 16333 |
| `client.fuse.unlink.latency_ns` | 40 | 47500333 | 1187508 |

Flush plus release totals about 2.03 ms across the captured interval; they do
not explain a roughly 0.7 s per-trial write-specific residual. Fallocate is
material at aggregate level. These totals are not a per-variant or per-file
breakdown: the twenty recorded fallocate callbacks must not be silently
interpreted as one call per file/job, and the number of create callbacks differs
from the number of fallocate callbacks.

The experiment verifies acknowledged I/O sizes, operation counts, zero FIO
errors and lifecycle setup behavior. It did not retain and byte-verify the
unlinked write payloads; it must not be described as full write-content
identity verification. The accepted read experiment has its own separate
full-file read-equality checks.

### Practical interpretation and rejected shortcut

Use explicit disabled preallocation only when the application and deployment
do not require space reservation, the command's behavior has been verified,
and the actual workload benefits. The result suggests a useful FIO tuning
experiment, not a universal recommendation.

**Do not implement fallocate as a silent sparse-file/ftruncate replacement, a
background success-before-reservation operation, or an unconditional no-op.**
Such shortcuts could make the benchmark faster while changing allocation
failure and file-size semantics. vbaurfs must retain the required allocation
contract. No such change was made.

The initial attempt produced ten default-named trials and `fallocate-ab=0`.
Those records are kept under `diagnostics/` for provenance, not counted in the
A/B above. The accepted run's effective config and 20 receipts establish its
actual `metrics=1` and `fallocate-ab=1` control. However, its live log does not
contain the adapter's post-helper acceptance marker; this report does not claim
that marker executed during the original launch. The receiver-path-corrected
guard was independently replayed read-only over a temporary archive-layout
copy; `post-capture-validation.json` records its zero return code and the exact
20-trial validation result. The offline verifier also checks those identities
itself. An auxiliary server-side metrics CSV was not retrieved successfully;
the lifecycle counters above are the actually captured client metrics, not a
claim of a complete server-side phase profile.

## Evidence layout and offline verification

- `read-pair/`: 39 raw FIO executions, paired records, effective configs,
  source/helper hashes, content comparisons, and cleanup records.
- `fallocate-pair/`: 20 raw FIO trials, wrapper timing, source archive,
  compiled-binary receipts, runtime configs, lifecycle metrics, setup analysis,
  outer status, captured cleanup, and the guarded launch harness.
- `baseline-local-context/`: five selected local-tmpfs default receipts with
  the original trial-order records.
- `diagnostics/`: the incorrect pre-fix allocation attempt, explicitly excluded
  from the treated A/B.
- `tools/`: launch and analysis helpers; absolute host/path inputs are preserved
  deliberately as historical execution provenance.

From this directory:

```bash
TMPDIR=/dev/shm python3 tools/verify-evidence.py .
```

The verifier reads only the selected raw records plus a temporary analysis
receipt tree. It checks all manifest entries and the exact package file set,
rejects symlinks/special files, checks the source/archive and role bindings,
recomputes the selected local and write-side results, and independently replays
the allocation analyzer into a temporary directory. It does not rerun network
measurements, regenerate deleted temporary payloads, or certify current-tree
source or all-supported-target correctness. Successful verification is
artifact consistency, not universal performance or a release claim.

These results modify no prior full-matrix ranking. They are private-LAN/tmpfs
measurements with particular clients, cache choices, and preallocation flags,
not WAN, physical-disk, Samba, NFS, shared-NFS, or general-local-filesystem
rankings.
