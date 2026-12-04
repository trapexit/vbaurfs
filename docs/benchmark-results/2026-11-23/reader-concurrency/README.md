# FUSE reader-concurrency study (2026-11-23)

## Decision

The existing client `--fuse-read-threads` option gave a substantial result **only in the tested deep-read profile**. With direct reads and all other named controls held fixed:

- 8 to 16 readers increased the median paired 4 KiB QD32 result by **67.308%**, faster in 5/5 pairs.
- 16 to 32 readers increased it by **26.316%**, also in 5/5 pairs.
- 16 to 32 readers reduced the median paired QD1 result by **4.743%**, faster in only 1/5 pairs.
- The sequential-read comparison does not show a corresponding general gain.

Therefore **32 readers is a supported opt-in for a known concurrent-read workload, not a demonstrated universal improvement or a promoted new default**. No production source, production default, or existing user edit was changed. The 32-reader experiment and its instrumented check compare 16 with 32, not 8 with 32.

For that specific workload and environment, an existing client invocation can add:

```sh
--direct-read --fuse-read-threads 32
```

Evaluate it against the actual workload rather than assuming the same result on another storage backend, network, or read-depth distribution. Low-depth and sequential behavior is part of the measured result below.

## Measured results

Each case ran with newly prepared private mounts on the client host. The two vbaurfs arms used the same server and, unless a counter probe is explicitly named, the same client executable. The two SSHFS columns are independent per-arm medians over the same source files and repetitions; they are not statistical controls for the vbaurfs pair.

**Bandwidth is FIO I/O-region bandwidth: `read.io_bytes` divided by FIO's `read.runtime`, expressed in MiB/s.** It does not include process startup/teardown or the separate full-file read-back check. Warmups are excluded from these tables. The baseline and candidate rate columns are independently calculated medians.

The change column is **the median of the five per-repetition candidate/baseline ratios, minus one**. It is not a ratio of the two displayed medians. A favorable pair has a candidate/baseline ratio greater than one with no ties; the same repetition supplies both sides.

| Control | Workload | Baseline MiB/s | Candidate MiB/s | Median paired change | Favorable pairs | SSHFS 3.7.7 MiB/s | SSHFS 3.7.7 x4 MiB/s |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| A/A direct, 8 -> 8 readers | 4 KiB random QD1 | 31.125 | 33.894 | +2.626% | 4/5 | 17.227 | 17.170 |
| A/A direct, 8 -> 8 readers | 4 KiB random QD32 | 228.436 | 239.647 | +3.614% | 3/5 | 156.878 | 158.791 |
| A/A direct, 8 -> 8 readers | 128 KiB direct sequential | 800.000 | 810.127 | +3.797% | 4/5 | 188.791 | 186.589 |
| Direct I/O, 8 -> 16 readers | 4 KiB random QD1 | 31.630 | 31.250 | -2.600% | 2/5 | 17.208 | 17.361 |
| Direct I/O, 8 -> 16 readers | 4 KiB random QD32 | 225.795 | 375.601 | +67.308% | 5/5 | 153.186 | 159.439 |
| Direct I/O, 8 -> 16 readers | 128 KiB direct sequential | 752.941 | 771.084 | +1.205% | 3/5 | 186.047 | 184.438 |
| Direct I/O, 16 -> 32 readers | 4 KiB random QD1 | 32.417 | 31.002 | -4.743% | 1/5 | 17.227 | 17.208 |
| Direct I/O, 16 -> 32 readers | 4 KiB random QD32 | 411.184 | 520.833 | +26.316% | 5/5 | 155.627 | 153.186 |
| Direct I/O, 16 -> 32 readers | 128 KiB direct sequential | 790.123 | 790.123 | -1.149% | 2/5 | 194.529 | 181.303 |
| A/A buffered, 8 -> 8 readers | 128 KiB buffered sequential | 703.297 | 727.273 | +1.099% | 3/5 | 418.301 | 421.053 |
| Buffered, prefetch depth 2 -> 4 | 128 KiB buffered sequential | 752.941 | 761.905 | +1.190% | 4/5 | 412.903 | 412.903 |

The explicit 8-reader study baseline is not a claim that every automatic/default configuration uses eight readers. The two SSHFS variants are the exact retained 3.7.7 single-connection and four-connection arms; this table does not merge older SSHFS versions or earlier benchmark bundles.

The buffered-prefetch request resolved as expected (2 versus 4), but its small timing difference is not promoted. The same-binary buffered A/A comparison varies by a few percent, and the dedicated counter's observed peak remained two in either configuration. Those observations do not justify a broad prefetch recommendation.

## Callback-concurrency proof

Three additional cases enabled metrics and a small counter patch. They remain separate from the main performance comparisons; their own complete timing results are preserved rather than mixed into the main medians.

| Counter case | Baseline peak | Candidate peak | Scope |
|---|---:|---:|---|
| Direct, 8 versus 16 readers | 8 | 16 | Concurrent entries in the client's FUSE read callback |
| Buffered prefetch 2 versus 4 | 2 | 2 | Same counter in the buffered case |
| Direct, 16 versus 32 readers | 16 | 32 | Counter result specifically matches the requested 32-reader setting |

The patch places an RAII counter at `fuse_read_cb`, with an atomic active count and a maximum reported through the nested metrics facility when metrics are enabled. Both arms of a counter case used the identical patched executable; non-counter cases retained the ordinary client. The target option's callback work was unchanged. In particular, the last row shows that **32 is a measured achievable callback occupancy in this fixture**, not merely an inferred option max.

This is a bounded measurement of client-side callback concurrency. It is not a server-worker peak, a simultaneous-instruction count, a per-RPC CPU price, or proof that every workload can reach these peaks. Raw callback/request counts, counter-sample positions, and the sampling-boundary qualifications are in the case receipts.

## Method and scope

- **Fixture:** a private two-host LAN study using the established 25 GbE fixture, a memory-backed server export, and warm server-side inputs. No physical-disk, WAN, durability, or write-performance result is provided.
- **Digital inputs:** six deterministic 64 MiB files (`profile-read-a.bin` plus five per-repetition `profile-read-b-rN.bin` files). Their generator, definitions, and SHA-256 identities were independently checked. Bulk random files are not redundantly retained; the archived generator fully defines their bytes.
- **I/O profiles:** 4 KiB random reads at QD1 and QD32, 128 KiB direct sequential reads, and a separate 128 KiB buffered sequential-read case. The direct cases had `direct-read=true`, the buffered cases `direct-read=false`, and the common reader prefetch depth was 2 except for the explicit buffered-prefetch candidate.
- **Repetitions:** five timed repetitions per arm and workload, plus retained warmups. The full corpus is 360 timed FIO records and 32 warmup records across eight cases. A/A pairs exercise the same binary and same reader count; they are variability controls, not additional optimization candidates.
- **Validation:** every timed and warmup job returned FIO success. Every trial reread the complete 64 MiB source through its mount and matched the expected SHA-256. Source paths, job options, I/O byte counts, lifecycle proofs, and effective named settings are retained.
- **Isolation:** each case used its own fresh private root, mountpoints, token, endpoint, controller, and receipts. Per-case cleanup completed. The final inspection found no owned client/server processes or mounts under the study root on either host before deleting that root.
- **Not a universal filesystem ranking:** this is one read-oriented fixture. It executes the same file workloads with each protocol's own transport/cache settings. It does not combine these measurements with other dates' filesystem rankings or infer an NFS/Samba or general-local-filesystem result.
- **Not a complete rebuild kit:** the retained binaries and source snapshots pin the measured executables. They do not assert identity with a later working tree. The bundled scripts preserve the laboratory harness and commands; a later rebuild must not silently replace the recorded executables.

The table intentionally retains negative and noise-control results. Instrumented cases are not omitted measurements; their timing and I/O records are present in the machine-readable summary and archive, but they are not used to claim uninstrumented performance.

This study used **five pairs per arm and workload, not nine**. In the retained direct A/A, the vb/vb-b execution order alternates by repetition, as the order indices and start timestamps show. The fixed mount roles and small sample cannot separate every mount-slot and order effect; the A/A is a variability observation, not a complete removal of these biases. Few-percent QD1, sequential, and buffered differences are therefore descriptive rather than evidence for a new default. The larger QD32 differences are reported only as bounded observations in this fixture, not universal causation or a performance optimum.

## Executable and source bindings

| Subject | SHA-256 |
|---|---|
| Ordinary client (all non-counter vbaurfs arms) | `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749` |
| Counter-probe client (both arms in each counter case) | `22e4c3e62e6ce9ec30fde3f2b5a365cd1ea229bb7ba12267517d301e3a0db345` |
| Shared server | `ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979` |

The server `ec44bd24...` is also the **after/candidate** executable in the [bounded server-wakeup study](../latency-optimization/README.md), and the ordinary client `3b1d1f9b...` is that study's control client. That earlier trial's proposed server-wakeup change did not win its QD32 comparison. This reader study holds that same `ec44bd24...` server binary fixed while varying the **client** `--fuse-read-threads` setting. It does not attribute this result to the earlier server candidate, or override that candidate's separate negative A/B result. The counter-probe executable differs only where explicitly marked.

The archive includes these three executables, the ordinary and counter-probe client source snapshots, the 49-line counter-only diff, the protocol fixture generator, and the controller/mount/benchmark harness. The exported executables were copied from the measured staging identities, not opportunistically rebuilt after the measurements.

## Evidence and offline validation

- [`reader-tuning.tar.gz`](reader-tuning.tar.gz): eight complete case directories, raw FIO JSON/stdout, execution records, effective client dumps, source hashes, CPU/process phase observations (not CPU prices), metric CSVs where enabled, executable IDs and snapshots, and harness files. Shared-secret token files are not included.
- [`analysis.json`](analysis.json): medians, true per-repetition paired ratios, captured named settings, callback peaks, and fixture identities. It also contains the instrumented cases' timing medians.
- [`verification.log`](verification.log): the successful full offline replay and two negative controls.
- [`lab-cleanup.log`](lab-cleanup.log): final removal proof for the two private laboratory roots.
- [`verify.py`](verify.py): standard-library-only offline checker.
- [`SHA256SUMS`](SHA256SUMS): checksums for every other file in this directory.

Run from this directory:

```sh
# Replay the frozen validation and print its checks.
python3 verify.py reader-tuning.tar.gz

# Compare the independently regenerated summary byte-for-value with analysis.json.
python3 verify.py reader-tuning.tar.gz analysis.json
```

The checker validates the eight cases against the archived raw receipts, source identities, executable identities, named controls, application read-back hashes, trial counts, and callback peaks. Its paired ratios are calculated separately for each repetition before taking the median. Wrong-profile-kind and removed-cleanup-receipt negative controls must cause rejection. The remote-configuration function is supplied with the retained `--dump-config` output, and any attempt to launch a subprocess fails the verification. It does **not** rerun or promote a benchmark.

The source files are deterministic 64 MiB definitions rather than retained random blobs; their expected SHA-256 identities and full-file application read-back hashes provide the content check. Read the [general network-filesystem comparison](../../../network-filesystem-comparison.md) for protocol semantics and the separate earlier workload studies.
