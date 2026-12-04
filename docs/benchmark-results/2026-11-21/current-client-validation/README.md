# Current-client seven-workload validation: 2026-11-21

This bundle accompanies [Network Filesystems: Performance and Linux Filesystem
Semantics](../../../network-filesystem-comparison.md). It is a later, separate
three-repetition run of the seven-workload protocol-closeout probe using the
rebuilt client containing the pending-write overlap correction. It supplements,
rather than replaces or merges with, the original comparison and the independent
17-metric direct-response validation.

## Result at the measured medians

The reference for each row is the **largest of the four SSHFS three-trial
medians**, not the fastest individual trial. The SSHFS candidates are `ssh373`,
`ssh377`, `ssh377x4`, and `ssh377-uncached`. The primary vbaurfs arm is `vb`, the
default cached configuration. `vb-uncached` and the client-local tmpfs arm remain
in the raw data but are not substituted for the primary vbaurfs arm.

Values are MiB/s (1 MiB = 1,048,576 bytes). Brackets show the observed minimum
and maximum across the three trials; they are not confidence intervals. `v/ssh`
is the ratio of the two stated medians.

| Workload | Current vbaurfs median [min, max] | Strongest SSHFS median [min, max] (arm) | v/ssh | Outcome at these medians |
|---|---:|---:|---:|---|
| append | 79.620 [79.311, 85.365] | 358.645 [337.283, 369.261] (`ssh377-uncached`) | 0.222 | SSHFS higher |
| append-reopen | 29.893 [29.294, 29.978] | 19.420 [17.065, 20.147] (`ssh373`) | 1.539 | vbaurfs higher |
| mmap-read | 9118.976 [9108.978, 9269.746] | 8288.342 [8019.996, 8743.051] (`ssh373`) | 1.100 | vbaurfs higher |
| randwrite-4k-qd1 | 29.173 [28.492, 29.683] | 121.312 [38.110, 132.415] (`ssh377`) | 0.240 | SSHFS higher |
| randwrite-4k-qd32 | 27.921 [27.500, 28.151] | 443.763 [7.434, 477.116] (`ssh373`) | 0.063 | SSHFS higher |
| sync-write | 49.341 [49.105, 52.559] | 30.251 [29.480, 30.383] (`ssh377`) | 1.631 | vbaurfs higher |
| warm-reread | 4564.087 [4340.132, 4624.875] | 4279.344 [3907.618, 4294.541] (`ssh377`) | 1.067 | vbaurfs higher |

In this run, SSHFS has the higher median for three workloads and vbaurfs for
four. This is not an overall three-versus-four filesystem score, a claim about
every repetition, or a universal performance ranking. In particular, the
selected QD32 SSHFS arm spans a very wide observed range. Selecting each row's
strongest reference median is not a paired trial-by-trial comparison.

The four vbaurfs advantages are append-reopen, cached mmap read, synchronous
write, and cached warm reread. Append-reopen has a distinct open/close lifecycle,
synchronous write has distinct completion semantics, and the two read results
have different cache semantics; these must not be described as one common
network-transfer benefit. The append and two random
4 KiB direct-write comparisons remain important negative results; QD32's
variability means its magnitude is especially unsuitable for extrapolation.

**Analysis-text correction (2026-11-21):** the prose outcome count is now
aligned with the raw table above. The prior prose incorrectly omitted
append-reopen from the vbaurfs advantages and included synchronous write as an
SSHFS advantage. No raw measurements or medians were changed.

## Comparison boundaries

- The exported storage is memory-backed. Large cached rereads and mmap reads
  can run at memory-copy speed; they are not physical-disk throughput or IOPS
  measurements and must not be extrapolated to WAN or saturated-disk workloads.
- QD1 is one synchronous, depth-one FIO job issuing 10,000 direct random
  writes. QD32 is one external-libaio job at depth 32 for a five-second,
  time-based run, not 32 independent jobs. Each ends with file cleanup, not a
  final-fsync durability claim.
- All 42 QD1/QD32 receipts across seven arms and three repetitions were
  checked for one successful job, direct I/O, the requested queue depth, and
  nonzero completed write bytes. Every QD1 receipt records 10,000 completed
  writes. QD32 receipts name the external `fio-libaio.so` engine and five-second
  runtime. The preserved, byte-identical workload script contains the explicit
  `--time_based --runtime="$runtime_s"` invocation.
- There are 189 recorded trials: 147 measured matrix trials, 21 warm-ups, and
  21 capability checks. Warm-ups and capability checks are excluded from the
  medians. The captured discovery configuration requests three repetitions and
  a five-second runtime; the runtime configuration has metrics disabled and no
  extra primary-client flags.
- The exact client, server, tools, and workload controls used here are retained.
  The original and rerun workload scripts are byte-identical (SHA-256
  `bac842aed22ab5481473178e916f40c9d13ba4bca29da658911c4793674225df`),
  and the staged comparison found 39 common replay-input files byte-identical.
- Nevertheless, this is an observational before/after rerun at a different time,
  not a tightly interleaved pristine-client versus fixed-client A/B. It does
    not isolate a performance effect of the ordering correction. The large
  SSHFS QD32 differences between the two batches are evidence against making
  that causal attribution, not evidence of either a cure or a regression.

For the earlier batch's independent measurements, see the retained
[protocol closeout](../protocol-closeout/README.md). Its original raw results
and historical tables are not overwritten by this later experiment.

## Evidence and identities

- [`discovery-current-summary.json`](discovery-current-summary.json) contains
  every primary/reference trial value, all four SSHFS medians per workload, the
  uncached-vbaurfs arm, range calculations, source and binary identities, and
  the comparison rule used for this report.
- [`discovery-current-results.tar.gz`](discovery-current-results.tar.gz), 311
  archive entries, preserves the raw receipts and runtime metadata: completed
  FIO JSON, microprobe results, trial order, configuration, captured tool/logs,
  and workload input hashes. Per-test endpoints and errors are not reduced to a
  single hand-written aggregate.
- [`discovery-current-replay-inputs.tar.gz`](discovery-current-replay-inputs.tar.gz),
  84 archive entries, preserves the captured replay staging tree including the
  source-side client build, harness, and private toolroot. This is a lab replay
  fixture, not a portable binary release; use its captured configuration and
  harness to recreate the private export/mount lifecycle.
- [`summarize_discovery.py`](summarize_discovery.py) is the executed analyzer.
  It requires exactly 189 distinct expected trials, rejects missing or failed
  discovery results, validates actual microprobe modes and byte counts, checks
  FIO job errors and nonzero completed I/O, and verifies the QD1/QD32 engine,
  depth, runtime, and job-count rules before rendering a summary.
- [`vbaurfs-client`](vbaurfs-client) is the captured fixed-current client,
  SHA-256
  `a214bc6aec1cfc376d47af614f321f9ea6a0a12de83d1d247323609ff189b3dd`.
- [`vbaurfs-server`](vbaurfs-server) is the hash-matching server from the
  original evidence bundle, SHA-256
  `8c25c8c4b168210b729e4712a3499f4a4adff8dcd37cb3805303df4d5fc1ec38`.
  Its bytes match both that original server and this run's recorded runtime
  server identity.
- [`closeout-source.tar`](closeout-source.tar) is the exact preserved source
  snapshot: 193 archive entries, including the working-tree changes present at
  capture. The source archive SHA-256 is in the JSON summary and the manifest.
  A Git commit alone would not identify this dirty source snapshot.

No authentication token or live private mount/export is included. Absolute
paths and hostnames in receipts identify the original lab run; they are not
promised to exist on another machine. Do not treat the evidence binaries as
portable builds for a different OS, architecture, or dependency set.

## Recompute and verify the published summary

Run these commands from this directory. They require only Python 3 and standard
archive/checksum tools, not a mounted filesystem or another benchmark run:

```sh
sha256sum --check SHA256SUMS
out="$(mktemp -d "${TMPDIR:?Set TMPDIR}/vbaurfs-current-validation.XXXXXX")"
mkdir "$out/results"
tar -xzf discovery-current-results.tar.gz -C "$out/results"
python3 summarize_discovery.py \
  --results "$out/results" \
  --previous-summary ../protocol-closeout/discovery-v3-summary.json \
  --source-archive closeout-source.tar \
  --client vbaurfs-client \
  --output "$out/summary.json"
cmp "$out/summary.json" discovery-current-summary.json
```

The final `cmp` proves that reanalysis of the retained raw trials reproduces the
published JSON byte-for-byte. [verification.txt](verification.txt) records the
executed reproduction, its explicit `CMP_OK`, checksum comparison, archive and
link checks, and the seven-row document-to-summary consistency check.

The raw-results archive contains only regular files and directories with safe
relative names. The replay archive has 16 relative symlinks, whose resolved
targets were checked for containment. One `usr/lib/.build-id` symlink points to
the intentionally excluded private `fusermount3`; that debug-ID symlink is
therefore dangling but is not a runtime replay input. Use the stock system FUSE
helper, not a private non-elevating helper. The source archive has no symlinks.

`SHA256SUMS` covers every regular file in this bundle except itself. No commit
was created for this follow-up.
