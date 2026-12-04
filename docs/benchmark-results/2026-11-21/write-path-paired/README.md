# Paired write-path validation (2026-11-21)

## Scope

This is a controlled, source-bound comparison of a frozen vbaurfs client, the
uncommitted candidate client now in the working tree, and a byte-identical
placebo copy of the frozen client. It is not a universal network-filesystem
ranking and does not merge results with earlier comparison studies.

The measured client binary and `src/client.cpp` match the integrated final-build
and test receipts. No commit was created for this work.

| Identity | SHA-256 |
|---|---|
| Frozen baseline client `provenance/binaries/baseline-client` | `5cf5f4f107894d36377d7dd724de857e33b21ac4c5e0d3ea1274f58bea342bd4` |
| Candidate client `provenance/binaries/candidate-client` | `6ae3b817a772550970778b1e1840365e35ad3fedb8849182cfd68753f3585f2d` |
| Shared server `provenance/binaries/server` | `a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0` |
| Candidate `src/client.cpp` at the integrated final gate | `f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999` |

The baseline and candidate source inputs are in `provenance/source/`. The build
flags and outputs are in `gates/build.log`; the exact binaries make the measured
code independent of a later local rebuild. The placebo binary has the same hash
as the baseline client under a different execution label. Source history and
working-tree inputs remain separately identified in the provenance records.

The server on iml39 and client on iml310 use the two private LAN endpoints.
Backings are private tmpfs fixtures, not physical disks. These measurements
therefore do not establish disk-write throughput, WAN performance, or durable
power-loss behavior.

## Measured workloads

### QD1 random write

One FIO `sync`-engine job performs 10,000 direct 4 KiB random writes with queue
depth one, a 1 GiB file extent, deterministic per-repetition seeds, and
repeatable random sequences, with `norandommap=1` and a `0x5a` data pattern.
Each execution completes 40,960,000 write bytes. The final-fsync flag is zero.
Throughput here is completed write bytes divided by FIO's write runtime.

| Client role | Median MiB/s |
|---|---:|
| Frozen baseline | 28.492 |
| Candidate | 138.520 |
| Placebo copy of baseline | 27.982 |

| Comparison | Median of nine per-repetition ratios | Observed ratio range | Faster / slower repetitions |
|---|---:|---:|---:|
| Candidate / frozen baseline | 4.965 | 4.564 to 5.741 | 9 / 0 |
| Placebo / frozen baseline | 1.001 | 0.919 to 1.073 | 5 / 4 |

The candidate's maximum observed write-in-flight depth is 16, versus one for
both baseline and placebo. The independent verifier also checks the complete
measured WriteFH payload and call counts, the reset boundaries for opt-in
metrics, and the selected RPC mean fields; it does not derive percentiles from
cumulative counters. The detailed per-role counters and observation coverage
are in `offline-verification.txt` each time the verifier is run.

For this non-append workload, the source delta changes write-window admission
and batching. It does not authorize returning before required visibility on an
append, an overlapping write, a synchronous write, or a sync/close operation.

### 64 MiB append, terminal sync, and close

The append microbenchmark opens one file with `O_APPEND`, issues 4096 writes of
16 KiB each, performs the terminal file sync, and closes the file. The timed
quantity is the complete operation. Its timing therefore has a different
completion/durability contract from the QD1 workload with no final fsync.

| Client role | Median complete-operation time (ms) |
|---|---:|
| Frozen baseline | 812.582 |
| Candidate | 825.075 |

| Comparison | Median of nine per-repetition ratios | Observed ratio range | Faster / slower repetitions |
|---|---:|---:|---:|
| Candidate / frozen baseline | 1.003 | 0.887 to 1.084 | 5 / 4 |
| Placebo / frozen baseline | 0.987 | 0.913 to 1.147 | 3 / 6 |

The per-repetition ratios are baseline time divided by the other role's time;
larger means faster. They need not equal the ratio of the separately rounded
median completion times above. The candidate has no demonstrated append win:
its observations fall inside the descriptive placebo band and split five for,
four against. The label "candidate" alone is not treated as a performance
improvement.

The append change preserves the existing append-drain and visibility path.
This append microbenchmark was not measured against SSHFS in this particular
study. Earlier SSHFS append timings in the main comparison remain separate
results and must not be combined with these baseline/candidate pairs.

## Repetition and metric controls

Nine adjacent, alternating per-repetition pairs were retained for each of
candidate/baseline and placebo/baseline, after warm-up and control executions.
The 36 measured pairs are surrounded by 78 preserved trial executions in total:
39 raw records for each workload, including warm-ups and non-scored controls.
The offline validator checks execution status, exact FIO options and I/O counts,
append returning status, payload sizes and digests, metric snapshot presence
and reset boundaries, measured-pair coverage, binary hashes, and cleanup.

| Verification | Result |
|---|---|
| Raw executions and measured pairs | 78 and 36, all accounted for |
| QD1 candidate relative to frozen baseline | 4.965x median pair ratio; faster in all nine |
| QD1 placebo relative to frozen baseline | 1.001x median ratio; observed range 0.919 to 1.073 |
| Append candidate relative to frozen baseline | 1.003x median ratio; five faster, four slower |
| Cleanup record | Complete, zero errors, zero remaining mounts/clients, no owned server remaining |
| Exact-source unit tests | 186 passed, zero failed |
| POSIX compatibility suite | 21 OK, two explicitly confirmed gaps, zero unverified |
| Deferred-write error and ordering gate | Deferred errors, overlap, disjoint writes, `O_SYNC`, and `O_DSYNC` checks passed |

The placebo ranges are observed noise descriptions, not confidence intervals or
hypothesis tests. A median difference inside a range is not presented as a
statistically resolved improvement. The QD1 candidate/baseline separation is
much larger than the observed placebo band, but this does not establish a
universal speedup outside these fixtures.

The two confirmed POSIX gaps and all other existing platform limits remain
explicit. No claim of complete POSIX compatibility follows from this focused
write-path gate.

## Reproduction and retained evidence

Run these checks from this directory:

```sh
sha256sum --quiet -c SHA256SUMS
python3 verify-paired-results.py . > "$TMPDIR/write-path-paired-verification.txt"
```

`TMPDIR` must name an existing, owned scratch directory outside this bundle.
Do not redirect verification output back into this directory after sealing its
manifest; the retained `offline-verification.txt` is the pre-seal closure log.
The verifier reads the retained trial records and independently recomputes its
summary and mechanism output.

`provenance/driver.py`, the build inputs, FIO and append microbenchmark inputs,
and every per-trial argument record are retained. Replaying a live measurement
requires fresh private mounts with the recorded binaries, options, mount cache
settings, and host roles. The archive does not include a live mount, an auth
token, a hermetic operating-system image, or permission to use arbitrary hosts
or paths. The original scratch-only procedures are not represented as safe
production-mount commands.

The companion [matched SSHFS QD1 study](../write-path-reference/README.md) uses
the same final candidate hash but is a different experiment. Do not multiply
speedups across the two studies: their reference arms, repetitions, and timing
windows differ.

The broader feature and workload report remains
[Network Filesystems: Performance and Linux Filesystem Semantics](../../../network-filesystem-comparison.md).
