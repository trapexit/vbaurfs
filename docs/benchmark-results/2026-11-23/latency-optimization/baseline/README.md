# Latency baseline: 2026-11-23

## Scope

This is an independent lab fixture, not the earlier dated large-file comparison. The server runs on `iml39.nyp-lab.ms.com`, using its own tmpfs-backed export; the client runs on `iml310.nyp-lab.ms.com`. The two hosts are not sharing a backend filesystem. The source data is read through every mounted arm.

The broader study contains 60 FIO measurements and 180 metadata measurements: 13 workload comparisons, 48 workload/arm combinations, and five repetitions of each arm. This is not a general POSIX validation campaign and does not establish a universal ordering of network filesystems.

## Measured results

The [generated comparison](comparison.md) and [machine-readable comparison](comparison.json) are derived from all 240 trial receipts. The summarizer rejects FIO job errors, short or dropped I/O, missing completion samples, metadata failures, and incomplete payload verification.

Conclusions supported by this fixture:

- Single-threaded random-read work is not the gap in this build. The 4 KiB QD1 median was 8,196.721 IOPS for vbaurfs versus 4,149.378 IOPS for the strongest SSHFS alternative. Median completion latency was 120.355 versus 239.273 microseconds.
- At QD32, vbaurfs led throughput, 59,880.240 versus 37,735.849 IOPS, but both completion-latency metrics still showed substantial per-request queueing: 528.384 versus 817.245 microseconds mean, and 610.304 versus 1,236.992 microseconds at the median of the per-job p95 values.
- Larger requests retain a substantial protocol/latency advantage. The 128 KiB direct-read result was 780.488 versus 179.775 MiB/s, with mean completion latency of 158.102 versus 692.992 microseconds.
- The cache-matched `vb-uncached` metadata results are faster across all nine measured operations. The median stat rate was 863.112 versus 560.327 operations/s, rename was 393.691 versus 267.545 operations/s, and open/read/close was 734.913 versus 407.373 operations/s. These advantages must not be confused with the invalid preliminary comparison against the default-cached SSHFS arm. Default cache semantics remain a separate configuration comparison; default SSHFS wins several metadata rows because of that caching, not because of a controlled uncached protocol advantage.

## Measurement definitions

- Random reads use synchronous QD1 or FIO `libaio` QD32, direct I/O, 4 KiB requests, and 10,000 operations in the broader study. The focused latency rows use 4,000 direct QD1 reads with a fixed random seed, and 512 direct 128 KiB reads over a 64 MiB source.
- Random writes issue 4,000 synchronous 4 KiB writes with FIO CRC32C verification. FIO's verification read covers the final state of the unique touched blocks, not an arbitrary full-file read count. Its timing receipt is separate from the write timing fields.
- Metadata uses the recorded 2,000 files in 40 directories and verifies every file's content. The small write/read phase is not primarily a bulk-throughput test. Reported operation rates and operation latencies come from the completed metadata helper.
- For FIO, the reported mean and p95 are `clat_ns` (completion latency) in microseconds. Mean and p95 summaries are medians over five separate trial summaries, not pooled-tail statistics.
- `vb-uncached` uses explicit zero attribute/entry timeouts. Metadata comparison selects the corresponding uncached SSHFS arm where available, rather than attributing ordinary default SSHFS caching to protocol speed. Those metadata rows use `ssh377-uncached`; the reader can select any arm from the complete trial set. `ssh377x4` is the separate `max_conns=4` variant and is included for I/O alternatives.
- The primary comparison chooses the strongest alternative rate among the applicable measured SSHFS arms. It does not hide weaker alternatives: raw receipts and aggregate keys are preserved for every arm.

## Provenance and limits

The experimental change is limited to the server's queued-request notification. The [preserved source archive](source.tar.gz) contains the before-source tree, whose `src/server.cpp` has SHA-256 `cac98e8137cd00ad92ddab408ff10145c66369a0f8ff8ca790e3364d6fa170cf`. The after-source is defined by applying the preserved [one-hunk server patch](../bounded-worker-wake.patch) to that tree; its resulting `src/server.cpp` has SHA-256 `bad9c8ec76294c80b1ad5aa6c148c6d2ffd9d469eac2ab653b8004bbea6dd475`. There is not a second, after-source tree inside this archive. Both measured server executables and the client control executable are preserved separately in the parent `executables/` directory.

The server binaries differ: baseline `7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff`, candidate `ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979`. Measured clients use the immutable binary `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`; the exact path and hash are repeated in every trial's `runtime/client-hashes.txt` receipt.

There are other uncommitted source and documentation changes in the user's repository. They are not experimental variables. The measurement deliberately retains the same actual client binary and swaps only the server executable. A later repository archive or later client build must not be silently substituted for these tested identities.

The fixed-count FIO phases are short-burst measurements, not long steady-state throughput phases. Across the five retained vbaurfs repetitions, FIO `job_runtime` was 0.475-0.522 seconds for 4 KiB QD1 reads, 0.154-0.174 seconds for QD32 reads, and 0.078-0.086 seconds for 128 KiB direct reads. Random-write `write.runtime` was 0.098-0.123 seconds; overall `job_runtime` was 0.952-1.004 seconds because FIO also performs the separate verification reads. These windows are shorter than the project's legacy 8-15 second phase floor. Do not convert these short-job results into a sustained-throughput claim, and do not infer from the window length alone whether startup or steady-state service dominates. The comparison applies to the repeated, named, cache-warm fixture described here.

The independent fixture is warm on the server's tmpfs, so disk latency and disk durability are not being compared. FIO direct I/O bypasses normal buffered page-cache service, but FUSE concurrency and cache settings still matter. The experiment used a private toolroot containing the independently obtained FIO, libaio plugin and SSHFS executables. Exact paths and recorded hashes identify those inputs; that third-party toolroot is not preserved as a self-contained toolchain in this bundle. A future rerun must restore compatible tools rather than silently substituting a different SSHFS/FIO version. There are no privileged server-tooling results and no same-version kernel NFS or SMB performance claims here.

## Reproduction

The receipt archive contains each arm's invocation, binary hashes, source archive, runtime configuration, raw FIO and metadata JSON, chronological trial order, and teardown receipts. The analysis script is preserved here. The matching QD32 experiment is in the adjacent `../qd32-wake-paired/` directory and is a separate five-pair, one-local-repetition-per-variant decision probe; it is not substituted for this broader five-repetition baseline.

All owned mounts and server processes were stopped before this evidence was assembled. Later probe teardown is recorded in its own receipts. No commit is part of this evidence.
