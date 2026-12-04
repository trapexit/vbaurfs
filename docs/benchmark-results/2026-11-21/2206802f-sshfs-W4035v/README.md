# vbaurfs 2206802f: full and selective SSHFS comparison

Date: 2026-11-21. Client: `iml310.nyp-lab.ms.com`. Server:
`iml39.nyp-lab.ms.com`. Remote exports were tmpfs on the server; the local
control was independent client-local tmpfs. These independent memory-backed
fixtures are not the shared-NFS-backed fixtures used by earlier studies.

Source commit:
`2206802faff498577bf7a0dddc5e817b6339a5db`. Source archive SHA-256:
`3640a4c72fbb71f4334e85914e1a313dd267c4ec40562eeb7389dfb50122e936`.
The recorded compiler version is 14.2.1. The client/server binary identities
were checked before the selective phase was accepted, and both phases carry
the same source identity. This is a bounded lab observation, not a controlled
source-change A/B, a hermetic rebuild guarantee, a physical-disk benchmark, or
a universal SSHFS ranking.

The results, methodology, median tables, cache qualifications, and
interpretation are in the repository's [comparison document](../../../network-filesystem-comparison.md#pinned-source-full-and-selective-matrix-at-2206802f).
The root [README contains the shorter overview](../../../../README.md#performance-evaluation).

## Full phase

Primary FIO arms: `vb`, `ssh373`, `ssh377`, `ssh377x4`, and `local`. Metadata
also includes `vb-uncached` and `ssh377-uncached`. Each primary FIO
arm/workload has five measured repetitions; an identified warm-up per primary
arm is excluded from its medians. Each selected metadata arm/repetition
contains 40 directories and 2,000 files with the stated nine operation phases
and 2,000 verified small-file payloads. Five additional metadata warm-ups are
also excluded.

- 205 FIO JSON receipts: 200 selected trials and five warm-ups.
- 40 metadata JSON receipts: 35 selected trials and five warm-ups.
- 240 trial-order records, including the warm-ups.
- 515 scalar measurements and 103 arm/workload aggregate rows in the report.
- 254 files in the raw receipt SHA-256 manifest.

The full set of large-transfer medians, converted 4 KiB IOPS, cached metadata
rates, and separate uncached metadata comparisons is in the linked document.
For the stated primary tally, each workload's cached SSHFS reference is the
largest of three arm medians (3.7.3, default 3.7.7, and 3.7.7 x4), not the best
individual observation. vbaurfs has the higher median in 10 of those 17
comparisons. Uncached metadata is an additional 2-arm comparison and is not
counted as another nine primary votes. The local control is not a network
filesystem candidate in that tally.

**Full-phase large-transfer units:** MiB/s values are medians of FIO per-job
`bw` totals converted from KiB/s, with independent streams summed per
repetition. They are not whole-process `I/O bytes / elapsed wall time` rates;
the [separate complete-trial comparison](../../2026-11-22/small-suffix-loadgate/complete-trial-comparison/comparison.md)
defines that different metric.

Relevant files:

- [Aggregated CSV](artifacts/full/analysis/results.csv) and [JSON with all repetitions](artifacts/full/analysis/results.json).
- [Source/binary identity](artifacts/full/provenance.json) and [validation output](analysis/full.log).
- [Raw receipt manifest](artifacts/full/receipts-sha256.txt).
- [Runtime inputs, commands, and cleanup](artifacts/full/runtime/).

Both 4 KiB random-read tables in the document are IOPS. The converted median
is `MiB/s * (1024 KiB / 4 KiB) = MiB/s * 256`. `QD32` denotes requested queue
depth. The offline verifier checks the selected `posixaio` engine and requires
a nonzero `iodepth_level['32']` bucket in every retained QD32 job across both
phases (40 jobs); the corresponding QD1 jobs peak at depth 1 (40 jobs). These
are observed peak depths, not a claim of continuous full occupancy. Writes with
a terminal fsync still run against a memory-backed backend; they are not
disk-durability tests.

## Selective direct random-write phase

This is a separate 30-trial workload matrix: five alternating repetitions of
4 KiB QD1 and QD32 random writes on `vb`, default `ssh377`, and
`ssh377-uncached`. QD1 completes exactly 10,000 writes; QD32 uses `posixaio` in
the recorded five-second timed-window configuration. Neither workload issues a
terminal fsync in this phase (`end_fsync=0`, `fsync_on_close=0`). No results
from the earlier nine-trial QD1 experiment appear in this phase.

- 30 FIO receipts, with no nonzero job errors and no dropped or short writes.
- 30 trial-order records and 90 records for six explicitly unselected
  operations: append, append-reopen, mmap-read, sync-write, warm-reread, and
  warm-reread-prewarm.
- 35 files in the raw receipt manifest, including the validator output and
  matrix/engine configuration records.
- [Aggregated CSV](artifacts/random-write/analysis/results.csv),
  [JSON with all repetitions](artifacts/random-write/analysis/results.json), and
  [source/binary identity](artifacts/random-write/provenance.json).
- [Receipt manifest](artifacts/random-write/receipts-sha256.txt) and
  [runtime inputs and initial cleanup](artifacts/random-write/runtime/).

The vbaurfs/default-SSHFS medians are 20.9 versus 129.3 MiB/s at QD1 and 21.7
versus 132.9 at QD32. All 30 jobs are retained, including the low first SSHFS
QD1 observations. Neither a range nor a median is presented as a confidence
interval.

### Post-measurement validation recovery (explicit)

The initial wrapper ran all 30 FIO jobs successfully and completed its
mount/server cleanup, but its packaging then failed on the absent
`verify_only_qd1.py`. The retained reference helper also expected nine
repetitions of QD1 only, not this five-repetition QD1/QD32 matrix. The original
failure is preserved in `harness-logs/random-write.log` and
`harness-logs/random-write.exit-status.txt`.

The still-mounted, in-progress, or failed state was not mistaken for a complete
phase: independent validation happened only after the original job had stopped
and its `cleanup_complete label=random-write` marker had been checked. The
preserved 30 FIO receipts were captured locally before recovery. **No
random-write FIO job was rerun.** The measured bytes and rates were not edited.

`verify_random_writes.py` was added to validate the actual selected protocol:
its trial order, exact FIO receipt set, selected/excluded counts, per-depth
flags, error and short/drop fields, QD1 completion count, QD32 timed-window
record, and positive completed I/O. Its output is
[summary.json](artifacts/random-write/summary.json); a matching copy is
included in the receipts. The generic [analyze.py](analyze.py) was then run as a
separate inspection and report generator.

This is a measurement-harness packaging/validation recovery, not a product
source edit. The original measurement scripts and the new validation helper
are retained separately in the phase runtime directory and in
[random-write-validation-tools.tar](provenance/random-write-validation-tools.tar).
The [recovery note](artifacts/random-write/runtime/post-measurement-recovery.txt)
and [recovery script](recover-random.sh) record the distinction.

Three negative controls are retained:

1. The reference helper rejects a deliberately injected nonzero FIO error in a
   separate copy of a real QD1 receipt
   ([stderr](analysis/random-write-reference-negative-control.log)). The injected
   copy was disposable and is not part of the measured 30 receipts.
2. `analyze.py --negative-control` rejects its independently injected error in
   the full and selective validation logs without modifying the actual inputs.
3. The complete-bundle manifest check rejects a one-byte date change in a
   disposable copy's README and identifies the changed filename
   ([log](analysis/bundle-manifest-negative-control.log)). The published
   measured receipts were never altered.

The runtime identity, typed engine record, receipt completeness, FIO options,
and QD32 runtime bounds are validated rather than inferred from the workload
name. Large FIO transfers are not claimed to be byte-for-byte content
identity proofs; metadata helpers explicitly verify their own payloads.

## Offline verification

From this directory, run:

```sh
python3 verify.py
```

This checks the complete `SHA256SUMS` file set, cross-phase source/binary
identity records, both phase validators, regenerated reports, five-repetition
aggregate counts, workload units, and the QD1/QD32 depth counters. It needs
Python 3 and GNU `sha256sum`, but no network, lab access, or root privileges.

`SHA256SUMS` covers every regular file except the manifest itself; verification
rejects missing, extra, changed, and symlinked files. After an intentional
bundle documentation or tooling edit, regenerate the derived reports and the
manifest with:

```sh
python3 verify.py --write-manifest
```

This is an offline packaging operation: it never reruns a lab measurement.

### Component-level verification

For phase-by-phase inspection, the equivalent commands are:

```sh
C=2206802faff498577bf7a0dddc5e817b6339a5db
(cd artifacts/full && sha256sum -c receipts-sha256.txt)
(cd artifacts/random-write && sha256sum -c receipts-sha256.txt)
python3 artifacts/random-write/runtime/verify_random_writes.py \
  artifacts/random-write --include-uncached
python3 analyze.py artifacts/full --mode full --commit "$C" --negative-control
python3 analyze.py artifacts/random-write --mode random-write \
  --commit "$C" --negative-control
```

The phase-local `sha256sum` commands verify the full and selective manifests,
including the build, engine, and validation records. The subsequent commands
regenerate derived summaries from those raw receipts. The two parenthesized
commands do not change the caller's working directory.

Security-sensitive token/PEM/key files are excluded from publication and their
absence was checked. The packaged scripts contain the private fixture paths
and host names used for provenance; a new experiment needs its own roots,
credentials, ports, and binaries. They are not instructions to remove any
other lab session's tree.

## Provenance and cleanup

- `provenance/harness-inputs.tar`: original measurement/staging inputs. It is
  retained as an original input archive, not represented as including the
  later validator repair.
- `provenance/random-write-validation-tools.tar`: the updated reference wrapper
  and the compatible selective validator only.
- `provenance/server-build.log`, host storage/tool/compiler records, phase
  source identities, build records under the full receipt tree, runtime
  configurations, and source/binary hashes.
- `analysis/full.log` and `analysis/random-write.log`: generic validation,
  aggregation, and negative-control receipts.
- `analysis/random-write-reference-validation.log`: the successful reference
  validation of all 30 selected jobs.
- `harness-logs/random-write-recovery.log`: publication and cleanup stdout.
  The `tee` target was observed to be empty afterward. Its three lines were
  then filled with the exact stdout already captured by the calling tool;
  neither the measurements nor the cleanup were rerun to create this log.

The final `CLEANUP_OK` is emitted only after both hosts report no study-owned
vbaurfs client/server process at the private root, every checked fixture
mountpoint is clear, and removal of `/dev/shm/vbaurfs-fresh-sshfs.Y4I3IMc4`
returns with that path absent on both hosts. This is about the stated private
fixture; it is not a claim that all unrelated mounts or lab processes on those
hosts were removed.

No commit is created by this evidence bundle.
