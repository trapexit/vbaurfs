# Paired write-buffer reuse experiment (C01)

## Verdict

**Do not integrate C01 on the measured evidence.** Retaining one completed
write-buffer allocation removed almost every recorded allocation request in
the targeted path, but neither tested workload showed an end-to-end gain.

This is an isolated prototype study, not a release candidate. No C01 product
change was applied to the project and no commit was made. The evidence is a
measurement pin, not a claim that the control snapshot is the current working
tree or that this prototype includes the separate small-suffix changes.

## Exact identity and mechanism

| Artifact | SHA-256 |
|---|---|
| Control `src/client.cpp` | `f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999` |
| C01 `src/client.cpp` | `6b3187346eed83bc5f8c0b144e71d4ec0cd485a09c6271b6ecc4a7b0f7027ac3` |
| Control/placebo client executable | `d08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a` |
| C01 client executable | `2ff4996f8935f20aa3ca75be2e31ce82cd704125ea93edfea94e65c4e8c44dd9` |

The control starts each new coalescing group with a fresh empty
`RawByteBuffer`. C01 retains at most one empty completed buffer per handle,
only after the pending payload's `shared_ptr` `use_count()` is one, and swaps
that buffer into the next coalescing slot. It does not bypass RPC completion
or sync handling.

The exact two sources are in `source/`. `source/candidate.patch` uses normal
`a/src/client.cpp` and `b/src/client.cpp` labels. The two source archives
contain the full isolated build inputs, excluding build outputs. Compiled
executables are hash-bound in the raw records rather than bundled here.

## Controlled timing study

The study ran on a client host and a separate server host, with private
mounts and independent exports. All three client roles were pinned: the
control, C01, and an independently mounted placebo client byte-identical to
the control. Measured work was serialized; warmups and mount setup were not
included in the reported workload durations.

Each workload wrote an aggregate 2 GiB using FIO `ioengine=sync`, 1 MiB
write blocks, `direct=0`, `fallocate=none`, `end_fsync=0`, and
`fsync_on_close=0`:

- **single:** one job with `size=2g`;
- **multi:** four independent jobs with `size=512m` each.

Nine actual control/C01 pairs and nine control/placebo pairs were run per
workload, with order alternated. Throughput is aggregate direction-specific
`io_bytes` divided by the whole FIO-process wrapper interval, not a sum of
FIO-internal per-job bandwidth rates. The 72 reported FIO legs include both
comparisons; their corresponding 180 distinct server-backend files were
independently checked against the complete expected 0x5a payload and size.

| Workload | Pooled control median (MiB/s) | C01 median (MiB/s) | Median paired change | Favorable pairs | Median absolute placebo change | Maximum absolute placebo change |
|---|---:|---:|---:|---:|---:|---:|
| single | 865.206 (18 trials) | 861.128 | +0.749% | 5/9 | 1.628% | 5.326% |
| multi | 1274.833 (18 trials) | 1249.293 | +0.761% | 5/9 | 3.184% | 7.209% |

The control median combines control observations from both comparisons. The
paired change is the median of trial-by-trial percentage changes, not the
ratio of the pooled medians. Adoption required a median gain above the
maximum absolute placebo change and at least 7 favorable pairs out of 9.
Both workloads failed that rule, so the small positive medians are not
evidence of a speedup.

**Scope:** this is private-fixture, buffered, no-fsync throughput through the
actual FUSE clients. Its figures must not be merged with earlier comparisons
that used different source pins, file patterns, timing metrics, or full
filesystem matrices. It is not a WAN, physical-disk, or cross-study ranking.
This FIO did not emit latency histograms, so no per-I/O-tail claim is made.

## Mechanism and independently varying data

A separate probe used each of those exact timed clients, with their binary
hashes checked against the timed-study pins. The client wrote a fresh 2 GiB
file in 1 MiB chunks. The generator is preserved in
`tools/vary-offset-payload.py`; its content varies with chunk index:

```text
SHAKE-256(SEED_ID || uint64le(chunk_index) || uint32le(1 MiB))
SEED_ID = "vbaurfs-c01-vary-offset-v1"
```

The server-side verifier read every byte of each backend file and compared it
with that expected stream, also checking exact file length and absence of
trailing data. This tests changing buffer contents and chunk offsets rather
than accepting one repeated pattern as proof of all possible writes.

| Measurement | Control | C01 |
|---|---:|---:|
| Recorded 1 MiB allocation requests | 2048 | 4 |
| Reduction | baseline | 99.8046875% |
| Client-written bytes | 2,147,483,648 | 2,147,483,648 |
| Server-byte-verification SHA-256 | `41cac079333349225d61aee71a09622544f36c6d6af8598f9b61b6ec56214ab3` | same expected digest |

Both source and backend records match. Successful backend verification
removed that temporary payload, so the large byte streams are reproducible
from the generator rather than stored in this repository. The offline
verifier independently regenerates and hashes all 2 GiB of the expected
stream; this does not pretend that a deleted backend file is still present
for another live comparison.

The controller's optional server-metric copy emitted an unavailable-file
warning. Subsequent auxiliary CSV retrievals were inconsistent and those
CSVs are not used for any verdict here. Client allocation counters, source
and backend payload receipts, and the timing study do not depend on that
auxiliary copy.

## Reproduce the evidence checks

From this directory:

```bash
TMPDIR=/dev/shm python3 tools/verify-evidence.py .
```

The command checks every `SHA256SUMS` entry and the exact file set, replays
all timing analysis into a temporary directory, validates binary and source
bindings (including the source archives), checks the allocation and payload
records, and independently recomputes the full varying-payload digest. The
analyzer controls cover valid input without latency data, the one recognized
FIO warmup warning, rejection of an unknown diagnostic prefix, a mismatched
backend digest, and a missing FIO job. These are synthetic analyzer controls, not additional client measurements.
They test detection and rejection logic, not performance.

Raw records live under `raw/paired-v1/` and `offset-v8/`. The console and
independent check logs are under `checks/`. The final verifier output is
`checks/verification.json`, and every other file except `SHA256SUMS` itself
is covered by that manifest.

The earlier isolated prototype check log is retained under
`checks/isolated-candidate-check.log`; it records 21 successful POSIX
scenarios and two listed gaps. It is not a fresh correctness gate on the
current project tree and is not evidence that C01 must be integrated.

## Provenance and execution boundary

The allocation counts came from a separate glibc `LD_PRELOAD` diagnostic
probe, enabled only on the designated vbaurfs mount in the write-probe modes.
Its source, `new[]` self-test, and preserved local diagnostic library are in
`source/`. `checks/allocation-probe-selftest.txt` records one exact-size 1 MiB
request from that local self-test. These artifacts explain the counter; they
are not substituted for the two timed-client binary hashes or presented as a
retroactive measured preload-binary hash. The raw allocation counts are
records from the controller, not a value inferred from reading C++ code.

`tools/run-fuse-battery.sh` and `tools/verify-pattern-file.py` are retained
with their driver because they are inputs to the pair workload and backend
byte validation respectively. Harness/build scripts and the scoped cleanup
script are **run drivers**: they create, update, or remove private fixtures.
They require suitable lab hosts and external tools; unpacking the sources is
not a hermetic fixture. Dry-only Bash/Python syntax checks prove parsability,
not safety. `verify-evidence.py` does not execute those lab drivers or
reconstruct the archived measurements; it reads the frozen inputs and writes
new analysis only in its temporary output directory.

## Conclusion

C01 demonstrates that the allocation counter is real but **not a sufficient
performance proxy in this path**. The mechanism did not produce a measurable
client completion-time improvement. It therefore does not close the existing
SSHFS comparison gaps and should not be shipped as a claimed optimization.
Future work needs fresh attribution of pacing, transport, or server-side
cost before another write-path change; this study does not establish a new
causal bottleneck.
