# Append retry pacing boundary (2026-11-24)

## Decision

This was a one-line retry-pacing experiment: after `client.append.retry_before_write`, the candidate changed the delay from 1 ms to 50 us in `append_write_rpc`. It did not add an ordered pipeline or protocol-v16, and it is not a complete append-latency fix.

Rates below are MiB/s derived from raw record counts and `wall_ns`; the probe's auxiliary rate field is unused. Pair delta is B-arm median minus A-arm median. Candidate A is the 1 ms baseline and B is the 50 us candidate; placebo A and B are both baseline.

| Series | A median | B median | Median paired B-A delta | B-faster pairs | Maximum absolute pair delta |
|---|---:|---:|---:|---:|---:|
| Candidate | 124.690711998 | 147.516096316 | +23.007051631 | 9/9 | 46.157785668 |
| Placebo (baseline vs baseline) | 119.497893173 | 121.564077085 | +1.104555107 | 5/9 | 11.081272980 |

The candidate's B-median/A-median effect is **18.305601077%** (computed value 18.305601077207%); its median paired delta is **+23.007051631 MiB/s**, versus the same-binary placebo maximum absolute delta of **11.081272980 MiB/s**.

| Predeclared promotion criterion | Observed | Result |
|---|---|---|
| Candidate median relative gain >= 20% | 18.305601077% | **NOT MET** |
| Candidate faster in all 9 pairs | 9/9 | **MET** |
| Candidate median delta > placebo maximum absolute delta | +23.007051631 > 11.081272980 MiB/s | **MET** |

**Disposition: NOT PROMOTED. Production source and the production default remain unchanged.** The consistently positive pairing and placebo clearance do not replace the required gain threshold. This bounded result is not a refutation that the candidate has an effect: one required criterion failed while the other two passed.

## Exact workload and evidence counts

Each of the 36 completed arms used two independent FUSE mounts on `iml310.nyp-lab.ms.com`, one frozen-server process on `iml39.nyp-lab.ms.com`, and the **same file** in the shared arm. Each writer used independent mounted access to that file, 16384-byte `O_APPEND` records, and 1024 records per trial. The server used a private warm-memory tmpfs export; the mount phase set `--min-connections 1`, `--max-connections 1`, `--idle-connection-timeout 0`, `--attr-timeout 0`, `--entry-timeout 0`, `--metadata-cache-timeout 0`, `--readdir-cache false`, `--direct-write` and one connection per mount.

Each arm had 1 warmup and 4 measured records, with A/B order alternating by pair. There are **144 measured trial records** (36 arms x 4; each is one logical same-file trial accessed through two mounts) and **36 warmups**. Each measured trial contains 2048 append calls and 33554432 bytes, giving 294912 measured append calls and 4831838208 bytes excluding warmups.

The retained receipts include 180 successful backend payload checks (36 warmups plus four measured checks per arm) and 36 per-arm corrupted-payload negative controls; every negative control rejected its altered file. The offline verifier checks per-trial writer and record counts alongside those retained backend receipts. No dsync, physical-durability, latency, confidence-interval, or cross-filesystem ranking claim is made.

## Exploratory records are separate

The earlier chronological four-repetition single/shared/separate blocks remain under [`exploratory/baseline/`](exploratory/baseline/) and [`exploratory/candidate/`](exploratory/candidate/). They document setup and independent controls. Because their baseline and candidate runs were chronological blocks rather than the final alternating pairs, they do not enter any paired gain, pair-win, placebo, or promotion statistic above. The separate-file records remain exploratory independent controls and are excluded from the shared-workload decision.

## Failed first startup and harness correction

The first new-paired-campaign arm is preserved under [`diagnostics/startup/`](diagnostics/startup/). Its new server logged `listen: Address already in use` on port 29741 while the old runner accepted an existing listener; both clients logged authentication rejection. This is a preserved partial startup failure, not an application-level authentication diagnosis and not a measured or discarded timing sample. It contributes nothing to the 36 completed arms.

`port-attribution.txt` identifies the old listener as PID 909409 with the prior `candidate50us1` executable path. After checking that recorded PID's argv0/runtime identity, the operator stopped it; `stale-server-cleanup.log` records the verified stop.
The record does not infer why the earlier process lingered. The corrected readiness check requires both `/proc/$pid/exe` to match the newly launched server and the listening socket to name that same PID. Final execution metadata records unique per-arm ports, and cleanup uses the recorded owned PID and wait/stop checks.

## Additional functional and cleanup receipts

A separate deferred-write-error test used the same candidate client and frozen server identities and recorded **12 PASS lines**, covering reader-during-open behavior, deferred EFBIG reporting, overlap/disjoint ordering, and O_SYNC/O_DSYNC waiting/readback behavior. Its final teardown says both clients and the server were reaped with no fixture mount remaining. The [test log](diagnostics/additional-verification/deferred-candidate-local-test.log) and [identity receipt](diagnostics/additional-verification/deferred-candidate-local-identity.txt) are retained. This is functional coverage against the frozen candidate, not another performance trial, a physical-durability claim, or a reason to promote it.

The separately collected [lab cleanup records](diagnostics/cleanup/) report `CLEAN` and are preserved as historical cleanup evidence only. Offline verification cross-checks their measured/exploratory/startup runtime relationships and does not probe live systems; these receipts do not alter the paired decision.

## Source, binaries, and artifact map

- [`analysis/paired-analysis.json`](analysis/paired-analysis.json) and [`analysis/analysis-summary.txt`](analysis/analysis-summary.txt) are regenerated from [`paired/`](paired/) by the copied analyzer; [`analysis/paired-analysis.sha256`](analysis/paired-analysis.sha256) binds both files.
- [`source/baseline-source.tar`](source/baseline-source.tar) is the complete retained baseline source input with `.git` and build-output directories excluded. Its per-file hash list, candidate hash list, and derived identities are in [`source/`](source/). This is an experiment input, not a claim of Git HEAD or a new production default.
- [`source/candidate-client.cpp`](source/candidate-client.cpp) and the normalized one-hunk [`source/candidate-client.diff`](source/candidate-client.diff) isolate the sole production-source difference. The ordinary `client.write.retry_before_write` one-millisecond continuation remains unchanged.
- [`binaries/`](binaries/) contains the baseline client, candidate client, and frozen server. [`source/identities.json`](source/identities.json) derives their hashes, source/archive hashes, harness hashes, and build-log hashes; it also records the pre-copy byte comparison of the baseline/control servers.
- [`harness/`](harness/) and [`build-logs/`](build-logs/) retain the executed scripts, workload producer, analyzer, unchanged control build, and one-file candidate build. The recipe's runner hash is rechecked offline.
- [`verification.json`](verification.json) is the deterministic closure record, including negative controls. [`SHA256SUMS`](SHA256SUMS) covers every other bundle file except itself.

## Offline regeneration and closure

Run from this bundle directory:

```bash
# Rederive paired analysis from paired/ and deterministically render this report.
python3 -B verify.py --write-analysis --render

# Recheck all evidence and run rejecting self-tests in an external temporary directory.
python3 -B verify.py --check --self-test --record

# Freeze every artifact except SHA256SUMS itself, then independently check it.
python3 -B verify.py --manifest
set -o pipefail
sha256sum --quiet -c SHA256SUMS

# Optional final read-only validation after the manifest exists.
python3 -B verify.py --check --self-test
```

The verifier uses only the Python standard library and bundle files: no lab path, token file, mount, network, SSH, or live service is accessed. If verifier stdout is captured, redirect it to an external scratch path, **never into this bundle while it is being hashed**. The verifier's self-tests mutate only disposable copies outside the immutable bundle.
