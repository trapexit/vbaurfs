# Source-pinned inline-server comparison

Date: 2026-11-23

## Scope and bottom line

This is an experimental **server-side inline-processing candidate**, not the
current production/default server and not a new protocol feature. The candidate
and its immediate control were built in separate private clones. No production
source or default was changed, and no payload-size or integrity check was
disabled to obtain a timing advantage.

Two different comparisons must not be conflated:

1. Two chronological, five-repetition full matrices on the same LAN/tmpfs
   fixture compare the candidate and control with cached and separately
   uncached SSHFS arms.
2. An independently balanced append ABBA study compares control and inline
   servers with the same client. Full-matrix control/candidate differences that
   are not interleaved are observations, not statistically isolated causal
   effects.

Against the strongest cached SSHFS arm for each workload, conservatively taken
across either full leg, the inline candidate wins **16 of 17** primary
comparisons. **The control also wins 16 of those 17 comparisons under the same
rule.** This is thus a result shared by both measured vbaurfs variants, not a
candidate-created 16-row advantage. Inline is slower than its own control for
`read-buffered-1m`, `multi-write-1m-x4`, and `metadata.chmod`; it is higher on
the other 14 rows. Its separately uncached vbaurfs arm wins **9 of 9** metadata
phases against SSHFS's corresponding uncached arm. Both inline and control
remain below the strongest SSHFS reference for four-job sequential writes.
These are selected-workload counts, not a weighted overall filesystem ranking.

The [full result table](analysis/full-comparison.md) lists every primary
workload and both full legs, including slower candidate medians. The
[machine-readable report](analysis/full-comparison.json) includes all individual
repetition rates and the source bindings. No cherry-picked slow SSHFS case is
used as the reference.

## Exact source and build identities

The two source archives contain 114 compiled source/input files each. An offline
comparison verifies that their file sets are the same and **only
`src/server.cpp` differs**. In particular, the client source, protocol/common
source, tests, vendored source, and Makefile are shared. The same client binary
was used in both variants.

```text
Shared vbaurfs-client SHA-256
  6e8910dfea95197053e9f7988885a92fa983b3300987c34077e566803bafe0d2
Control vbaurfs-server SHA-256
  f8d955bb80225d6bccdde664dcab989b4730bb9bb1b0f33441957642ebf0de7d
Inline vbaurfs-server SHA-256
  596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1
```

The source archives and recorded binary/build stamps live under
`full/control-full/provenance/` and `full/inline-full/provenance/`.
[Source-input verification](analysis/source-input-identity.json) is derived from
the actual tar members, not from directory names or commit labels.

Both gate build logs contain the same 46 compiler/archive commands after only
the two clone-directory labels are normalized and parallel scheduling order is
removed. Make directory-entry lines are excluded. The options include `-O3`,
LTO, and the compiler-provided static libatomic archive; see
[build-command verification](analysis/build-command-identity.json) and the
original `test-gates/*/final-gcc14-build.log` records. Both captured `make
check` logs report **189 passed, 0 failed**, and the POSIX reports report **21
ok, 2 documented gaps, 0 unverified**. These are source-variant gates, not a
claim of complete POSIX or production certification.

The actual candidate/control source difference can be inspected without relying
on a historical commit:

```bash
SOURCE_EXTRACT="${TMPDIR:?set TMPDIR to a private scratch directory}/vbaurfs-inline-source"
mkdir -p "$SOURCE_EXTRACT"
tar -xOf full/control-full/provenance/current-source.tar src/server.cpp > "$SOURCE_EXTRACT/control-server.cpp"
tar -xOf full/inline-full/provenance/current-source.tar src/server.cpp > "$SOURCE_EXTRACT/inline-server.cpp"
diff -u "$SOURCE_EXTRACT/control-server.cpp" "$SOURCE_EXTRACT/inline-server.cpp"
```

The example extracts into a named subdirectory under the caller's private
`TMPDIR`; remove that subdirectory after inspecting the difference. The
benchmark source trees themselves are no longer required by the offline
verifier.

## Full-matrix fixture and measurement rules

The LAN pair used iml39 as the export server and iml310 as the client. The
export and local reference data were on independent tmpfs instances. This was a
memory-backed network-protocol comparison, not a physical-disk benchmark.
No page caches were dropped, and cache-enabled results are not mixed with the
separately named uncached metadata results.

Each full leg retained **205 FIO records** (200 measured and five warmups) and
**40 metadata records** (35 measured and five warmups), for two complete legs.
Measured FIO rates use verified `io_bytes` divided by externally recorded
nanosecond wall time. The verifier enforces the actual transferred byte totals
for every workload and includes process setup/requested final synchronization
outside a bare daemon-reported transfer interval. FIO's own aggregate `bw`
fields are not substituted for these rates.

The single-stream buffered/direct read and buffered-write cases transfer 2 GiB
per repetition; `write-fsync-1m` transfers 1 GiB. Random-read cases each perform
10,000 reads of 4 KiB; QD1 and QD32 are reported as reads/s for readability.
Four-job sequential cases transfer 2 GiB in aggregate. Metadata repetitions
cover 2,000 files and 40 directories. The original reference parser, collector,
arm options, and trial receipts are preserved. The raw local-tmpfs calibration
arm is retained but is not counted as a competing network filesystem.

The primary table selects the strongest SSHFS 3.7.3/default-cache,
3.7.7/default-cache, or four-connection 3.7.7 result **per workload**. The
conservative cross-leg denominator takes the stronger result across both full
legs. The independent uncached comparison uses vbaurfs and 3.7.7 with caches
explicitly disabled; it is not compared with a cache-enabled SSHFS baseline.

The full runs are chronological blocks rather than alternating every source
variant, so host load and cache history limit causal attribution. Five
repetitions do not establish a percentile distribution or a WAN/storage
invariant. Full runs use the inherited benchmark settings; the separate
engagement run's opt-in metrics are not charged to normal full-matrix timing.

## Balanced append study

The append study uses 64 MiB nominal payloads, calls of 16, 32, 48, and 64 KiB,
and eight cases ordered `inline-1, control-1, control-2, inline-2, control-3,
inline-3, inline-4, control-4`. Each of four arms (`vb`, SSHFS 3.7.7,
3.7.7 with four connections, and separately uncached 3.7.7) has three measured
repetitions per case: **96 complete measured trials**. There are 24 trials
across the four arms at each block size; six are same-client vbaurfs trials
(three control and three inline). All payloads were verified on the server.
Timed append runs have metrics disabled.

| Append block | Calls / inline trial | Control MiB/s | Inline MiB/s | Inline change | SSHFS 3.7.7 MiB/s | SSHFS 3.7.7 x4 MiB/s | SSHFS uncached MiB/s |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 16 KiB | 4,096 | 87.568 | 99.646 | +13.793% | 331.913 | 314.334 | 322.719 |
| 32 KiB | 2,048 | 137.256 | 156.403 | +13.950% | 380.721 | 356.168 | 378.393 |
| 48 KiB | 1,365 | 172.337 | 204.135 | +18.451% | 382.026 | 379.934 | 347.699 |
| 64 KiB | 1,024 | 212.197 | 246.741 | +16.279% | 361.631 | 368.687 | 365.366 |

The 48 KiB case has 1,365 whole calls and therefore transfers 67,092,480 bytes;
other sizes transfer 67,108,864 bytes. The result is not silently rounded up to
64 MiB. Inline/control repetition ranges do not overlap at these four sizes.
That supports this particular measured improvement, not universal append or
multi-client superiority. Inline still trails all of the presented SSHFS append
references by a wide margin. Those SSHFS columns are peer/sensitivity references,
not claims of equal cache or completion semantics: vbaurfs used direct-write,
while cached SSHFS arms can complete through the client kernel cache. For
filesystem-level write comparisons, use the full FIO matrix and its explicitly
documented cache configurations rather than treating these append references as
matched A/B timings. The complete raw trial set and server-verified content
hashes are under `append/`; the computed aggregates are in
[append-summary.json](analysis/append-summary.json).

### Mechanism engagement, explicitly scoped

A separate metrics-enabled 16 KiB inline run recorded exactly **12,416** calls
to the inline path: 12,288 measured appends plus 128 warmup calls. Its server
binary hash matches the candidate above, and all 12 measured payloads were
verified server-side. See [engagement-summary.json](analysis/engagement-summary.json).
This proves engagement of the candidate in that probe; it is **not** evidence
that every FIO operation used the same path, nor a complete server latency
profile.

## Validation and retained negative controls

From this directory, run:

```bash
python3 -B analysis/verify-study.py --bundle .
sha256sum -c SHA256SUMS
```

The Python verifier uses only this bundle. It calls the full-analysis generator
to bind the recorded server/client source and binary provenance and to recompute
all full-matrix measurements, verified byte counts, external-time rates,
repetition lists, per-workload strongest SSHFS references, ratios, and win
counts. It compares the entire returned JSON report with the frozen report and
the rendered Markdown byte-for-byte, not just the vbaurfs medians. It also checks
all 96 append trials, exact four-arm by three-repetition case coverage,
source-input differences, binary identities, gate summaries, the scoped
engagement counter, normalized build commands, absence of symlinks, and every
manifest entry. The credential scan covers credential-shaped names and common
private-key/token patterns. Python `-B` prevents import-time cache files from
changing the sealed file set.

`construction/negative-control-mislabeled-16k/` is a clearly labeled synthetic
apparatus test. A preserved, valid 16 KiB control case is copied into the 32 KiB
position, with only its case labels changed; the original operation results and
archive bytes are retained. The verifier must stop on expected block 32768
versus actual 16384. `construction/negative-control-duplicate-repetition/`
replaces one arm's repetition-2 row with its repetition-1 row while retaining
12 rows and an intact source archive; the verifier must instead reject the
missing `('ssh377', 2)` pair before aggregation. The actual rejection receipts
and checks that each fixture retains its intended defect are in
[negative-control.json](analysis/negative-control.json). These are required,
reason-specific refusal cases, not accepted forged complete batches.

The retained `analysis/lab-final-cleanup-iml39.json` and
`lab-final-cleanup-iml310.json` records describe the remote fixture's exact
owned root, its pre-removal mounts and runtime processes, and its verified
absence afterward. `analysis/local-scratch-cleanup.json` lists the local
experiment trees removed after the package was assembled and records the
restoration of the two lab receipts from their prior observed contents after
that sweep. Neither record claims an unrestricted host-wide cleanup or deletes
unrelated lab work.

The earlier `construction/initial-layout-attempt/` records our preserved-parser
caller-layout failure. It is a setup diagnostic, not a failed filesystem
benchmark and not negative performance evidence.

The preserved execution driver contains its historical absolute staging paths.
Those paths document the original run; reproducing the live lab experiment
requires supplying equivalent paths and hosts. The **offline verification above
is location-independent** and requires no live mounts or laboratory access.

## Limits and next decision

These observations favor further review of the inline server mechanism for
small-server-latency work and metadata-heavy loads. They do not justify changing
the product default without ordinary source review, parity/race/stress testing,
and an explicit decision. Four-job writes remain an important counterexample;
small append calls remain substantially slower than SSHFS despite improvement.
This study supplies no controlled NFS/Samba, WAN, physical-storage, fault/failover,
or scaled-cluster result and does not override earlier differently sourced protocol
studies or the broader feature comparison.
