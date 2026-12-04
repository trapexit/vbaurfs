# Source-bound tmpfs validation of the direct-response server

This directory preserves the complete successful replay output from
`tmpfs-comparison-20261121T131443Z-1073744640-207295723`, plus this report,
the offline verifier, and a manifest. The replay compared the same base client
with the baseline and direct-response servers on independent tmpfs fixtures.
No lab workload was run while packaging this directory.

## Measured result

Under the **original acceptance rule**, the SSHFS reference for each workload
is the strongest median among `ssh373`, `ssh377`, and `ssh377x4` in the
`baseline15-full` leg only:

- direct-response vbaurfs: **17/17** workloads above that selected SSHFS median;
- baseline vbaurfs: **17/17** under the same rule (the baseline also wins);
- direct01 `vb-uncached`: **9/9** metadata phases above baseline15
  `ssh377-uncached`.

A supplemental, more conservative check independently selects the strongest
cached-SSHFS median among all three arms in **both** full legs, separately for
each workload. Direct-response vbaurfs remains **17/17**, and baseline vbaurfs
also remains **17/17**. For the uncached control, taking the larger of the
baseline15 and direct01 `ssh377-uncached` medians still leaves direct01
`vb-uncached` ahead in **9/9** phases. These supplemental checks do not replace
or rewrite the baseline-only fields in `analysis/comparison.json`; `verify.py`
re-derives both selections from every raw repetition.

The candidate improved most of its own baseline medians, but not all:
`read-buffered-1m` was **0.9706x** and `read-direct-1m` was **0.9770x** the
baseline. Both nevertheless exceeded the applicable SSHFS reference. The
candidate metadata `multi-write-1m-x4`, `metadata.rename`, and `metadata.unlink`
ratios to the originally selected SSHFS arm were **1.1091x**, **1.1089x**, and
**1.1584x**, respectively.

The separate `direct01-engage` diagnostic leg had positive
`server.response.<Opcode>.direct_frames` counters for all 14 observed response
opcodes: 32,835 dispatched requests comprised 32,820 direct frames and 15
queued responses (GetAttr 13, OpenReadFH 1, Release 1). Batches/enqueued and
the timing-sample counts independently agree with those totals. The retained
`server-metrics.unavailable` says that the post-teardown server-metrics copy
was unavailable; it is qualified by, and does not replace, the byte-identical
cleanup-path snapshots at `artifacts/direct01-engage/server-metrics.csv` and
`server/run/direct01-engage/server-metrics.csv`. Client metrics and workload
receipts were also retained. Metrics were enabled only in this engagement leg
and were disabled in both full performance legs.

### All 17 primary metrics

QD1 and QD32 values below are **4 KiB reads/s**, obtained by multiplying the
fio MiB/s rates by 256. Other fio values are aggregate MiB/s (summed over jobs);
metadata values are operations/s. "Best SSHFS" uses the original baseline-leg
selection rule described above.

| Workload | Unit | Baseline vbaurfs | Direct-response vbaurfs | Best SSHFS arm | Best SSHFS | Direct / SSHFS (x) | Direct / baseline (x) |
|---|---|---:|---:|---|---:|---:|---:|---:|
| `write-buffered-1m` | MiB/s | 1464.950 | 1593.774 | 3.7.7 | 797.508 | 1.9984 | 1.0879 |
| `read-buffered-1m` | MiB/s | 873.720 | 848.033 | 3.7.3 | 770.504 | 1.1006 | 0.9706 |
| `read-direct-1m` | MiB/s | 1419.265 | 1386.594 | 3.7.7 x4 | 466.515 | 2.9722 | 0.9770 |
| `write-fsync-1m` | MiB/s | 1464.950 | 1477.633 | 3.7.7 | 788.299 | 1.8745 | 1.0087 |
| `randread-4k-qd1` | reads/s | 7230.658 | 7942.812 | 3.7.7 | 4547.521 | 1.7466 | 1.0985 |
| `randread-4k-qd32` | reads/s | 55248.619 | 65359.477 | 3.7.3 | 39525.692 | 1.6536 | 1.1830 |
| `multi-read-1m-x4` | MiB/s | 2873.200 | 2927.731 | 3.7.3 | 1280.601 | 2.2862 | 1.0190 |
| `multi-write-1m-x4` | MiB/s | 2830.213 | 2834.612 | 3.7.7 x4 | 2555.832 | 1.1091 | 1.0016 |
| `metadata.mkdir` | operations/s | 1459.685 | 1612.037 | 3.7.3 | 1258.578 | 1.2808 | 1.1044 |
| `metadata.create_write_close` | operations/s | 1323.182 | 1414.972 | 3.7.3 | 886.914 | 1.5954 | 1.0694 |
| `metadata.stat` | operations/s | 5620.732 | 6371.689 | 3.7.3 | 4632.693 | 1.3754 | 1.1336 |
| `metadata.open_read_close` | operations/s | 3426.284 | 3763.333 | 3.7.3 | 2038.613 | 1.8460 | 1.0984 |
| `metadata.chmod` | operations/s | 4777.765 | 4823.702 | 3.7.3 | 2279.950 | 2.1157 | 1.0096 |
| `metadata.rename` | operations/s | 1409.495 | 1519.842 | 3.7.3 | 1370.536 | 1.1089 | 1.0783 |
| `metadata.readdir` | operations/s | 688.792 | 745.498 | 3.7.3 | 645.499 | 1.1549 | 1.0823 |
| `metadata.unlink` | operations/s | 2179.627 | 2406.077 | 3.7.3 | 2077.145 | 1.1584 | 1.1039 |
| `metadata.rmdir` | operations/s | 2670.919 | 3000.743 | 3.7.7 | 2344.095 | 1.2801 | 1.1235 |

Every displayed candidate/SSHFS result is "above" under the original rule.
The full-precision five-element baseline and candidate arrays, medians, chosen
arm, and ratios are in [analysis/comparison.json](analysis/comparison.json);
the generated table is in [analysis/comparison.md](analysis/comparison.md).

### All nine uncached metadata phases

This is a separate control and is never mixed into the three default-cache
SSHFS arms used for the 17-metric selection.

| Uncached workload | Direct-response vb-uncached (operations/s) | Baseline ssh377-uncached (operations/s) | Ratio (x) |
|---|---:|---:|---:|
| `mkdir` | 787.765 | 523.899 | 1.5037 |
| `create_write_close` | 572.449 | 354.689 | 1.6139 |
| `stat` | 830.752 | 532.413 | 1.5604 |
| `open_read_close` | 713.695 | 391.857 | 1.8213 |
| `chmod` | 812.561 | 486.588 | 1.6699 |
| `rename` | 384.565 | 252.069 | 1.5256 |
| `readdir` | 476.749 | 314.609 | 1.5154 |
| `unlink` | 692.695 | 473.230 | 1.4638 |
| `rmdir` | 923.030 | 597.132 | 1.5458 |

## Measurement protocol and limits

The chronological driver order was `direct01-engage`, then the complete
`baseline15-full` leg, then the complete `direct01-full` leg. The two full legs
are therefore chronological blocks, **not** alternating baseline/candidate A/B
commands. Within each full leg, five measured repetitions interleaved the fio
arms as `vb`, `ssh373`, `ssh377`, `ssh377x4`, `local` on odd repetitions and in
reverse order on even repetitions. The two uncached metadata arms likewise
swapped order on alternate repetitions. Five unmeasured fio/metadata warmups
per full leg preceded measurement. The raw order is preserved in each leg's
`receipts/trial-order.jsonl`.

Each full leg contains 103 workload-arm metrics: eight fio workloads across
five arms, plus nine metadata workloads across seven arms. Every one has
exactly five measured values, for 515 metric repetitions per leg. Across both
legs the verifier reads 400 measured fio JSON receipts and 70 measured metadata
JSON receipts, checks every fio job for zero error, requires 2,000 verified
file payloads and 40 directories per full metadata receipt, and also checks
all 20 warmup receipts. There are no dropped or substituted cases. The
engagement leg separately contains one 2,000-file/40-directory `vb` metadata
receipt.

The fio arms were vbaurfs (`vb`), SSHFS 3.7.3 (`ssh373`), SSHFS 3.7.7
(`ssh377`), SSHFS 3.7.7 with `max_conns=4` (`ssh377x4`), and the client-local
tmpfs control (`local`). Metadata added `vb-uncached` and `ssh377-uncached`.
The vbaurfs uncached mount disabled attribute, entry, readdir, and metadata
caches; the SSHFS uncached mount used `dir_cache=no`, zero cache timeouts, and
zero negative timeout. The eight fio workloads were buffered 1 MiB write,
buffered 1 MiB read, direct 1 MiB read, fsync 1 MiB write, random 4 KiB QD1 and
QD32 reads, and four-job 1 MiB reads and writes. The nine metadata phases were
mkdir, create/write/close, stat, open/read/close, chmod, rename, readdir,
unlink, and rmdir.

These are five-repetition median observations on a shared-host fixture, not
statistical significance bounds or a universal performance guarantee. No QD32
paired study, earlier shared-NFS result, or result from any other backend is
used in this bundle's 17/17 or 9/9 claims.

## Storage, versions, and execution identity

The replay used the same literal fresh root on two different hosts, which was
**not** a shared filesystem:

- client and local control: tmpfs on `iml310.nyp-lab.ms.com`;
- server export: independent tmpfs on `iml39.nyp-lab.ms.com`.

Both storage receipts required at least 17179869184 available bytes in tmpfs
and MemAvailable and recorded more than that amount. `storage-layout.txt`
also records the client local control and server export as tmpfs. The export
contained six pre-created 2 GiB source files reused by the arms, preserving the
warm-server-cache model; distinct buffered-read files limited client-cache
reuse. This was not the earlier shared-NFS export.

All three legs used base client SHA-256
`5c0100629c7ba0ec309ea887a3be991e73adb077d59dfe41dab5072f01b6dc14`.
The baseline server was
`6a3bbd52fb4a2a84586a726b4f16ed508aea9c00ec0c95effbb6c930b487fa55`;
the direct01 engagement and full legs used candidate server
`7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff`.
The selected source archives, binaries, original manifests, staging receipts,
and every per-leg runtime hash receipt are retained. The verifier hashes the
actual preserved source archives and selected binaries and joins them to the
original and runtime records rather than trusting names alone. Runtime version
receipts identify SSHFS 3.7.3 and 3.7.7.

`provenance/tmpfs-execution-harness.sha256` is the execution-bound four-file
manifest. Its `mount-and-bench.sh` hash is
`830c8cbf3fc4a4efdc67cc108b0ef1e045c85d64cfc9410ab9fa7942c61d1bd4`;
the executed copy and both original-run execution receipts match it. The older
`harness/input-hashes.sha256` is preserved unchanged as a **legacy** receipt:
its entries for `mount-and-bench.sh` and `run-fuse-battery.sh` predate their
last edits and do not validate the current bytes under those names. It is not
presented as the execution manifest.

### External libaio qualification

The unchanged fio plugin has DT_RPATH
`/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64`, so its libaio dependency
resolved **outside the fresh replay root**, at
`/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64/libaio.so.1` (real file
`libaio.so.1.0.1`). Preflight, engagement, baseline-full, and candidate-full
receipts each record that the resolved and staged libraries were byte-equal,
with SHA-256
`04a838cf4de14d747af0af4ecbeb6ebabb4beefe5700214d72b9478235a55d97`.
The offline verifier validates all four receipts and the staged-library hash
provenance; it does not access that external file. Consequently, although the
replay output and its hash bindings are preserved, this bundle must not be
called a self-contained toolroot or a hermetic fio plugin environment. The
pre-existing external library location was not modified or cleaned.

## Completion and private-fixture lifecycle

The parent observed normal outer-driver completion after the driver printed
`complete replay preserved; original 17-metric target was met`. The preserved
per-leg status files for engagement, baseline full, and candidate full are all
zero, and the comparison status is zero with empty stderr. The driver's
expected top-level `exit-status.txt` is unexpectedly absent from the completed
bundle. It has **not** been recreated, and no outer status byte is inferred by
`verify.py`.

Per-leg `cleanup.txt` receipts say cleanup completed. The driver's final
cleanup logic checked for mounts and live executables beneath its fresh root
on each host before deleting only that root on both hosts. Historical absolute
paths in receipts are provenance, not links or currently runnable input paths.
Authentication-token files and key files were excluded from capture; token
pathnames in argv are not credential values.

## Artifact map

- `analysis/`: original comparison JSON/Markdown, compare stdout/stderr/status.
- `artifacts/`: all raw fio/metadata/trial receipts, runtime identities, logs,
  and engagement server metrics.
- `run/` and `server/run/`: preserved client and server runtime copies.
- `provenance/`: source archives, selected binaries, original and staged
  manifests, build logs, hash checks, libaio bindings, and tmpfs receipts.
- `harness/`, `compare_full_results.py`, `run-tmpfs-comparison.sh`: preserved
  execution inputs and analysis/driver logic. Their absolute historical paths
  are not portable rerun instructions.
- `verify.py`: independent, read-only derivation and provenance checks.
- `SHA256SUMS`: sorted hashes for every bundled file except the manifest itself.

The separate NFS-attribution report is deliberately not included; it is a
different experiment.

## Offline verification

From this directory, run exactly:

```sh
python3 verify.py
sha256sum -c SHA256SUMS
```

`verify.py` uses only the Python standard library and paths relative to its own
location. It performs no network or lab operations and writes nothing. It
checks exact receipt sets and repetition order, all raw values and medians,
original and supplemental SSHFS selections, every comparison array/ratio/win,
uncached results, engagement opcodes, runtime binary/source identity, execution
and legacy manifests, four external-library binding receipts, tmpfs storage,
status records, credential-shaped names/content, and ASCII authored/analysis
documents. Keep command output outside this directory; writing new files here
would invalidate `SHA256SUMS`.
