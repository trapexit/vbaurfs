# Append latency and bounded response-publication study (2026-11-23)

## Decision

This source-bound private experiment measured the remaining serial-append gap and tested one bounded response-publication candidate. **The candidate did not demonstrate an application-level append improvement and was not applied to the repository.** No production source, production default, or earlier user's edit was changed.

The raw-wire mechanism test did prove its narrow premise: after eight completed responses, publication can precede an intentionally delayed ninth dispatch. That is not proof of a general speedup, a full concurrency-safety review, or a promoted new option. The synthetic delay was not present in the application-timing candidate build.

## Append measurements

Each trial created a new file with 16 KiB `O_APPEND` calls, then closed and checked the complete backend file. Each arm has three timed repetitions. The operation column uses the microprobe's append interval; the wrapper column is `trials.jsonl`'s process-wrapper interval. The wrapper includes process startup and the terminal close/sync path. **All rates below are MiB/s, independently calculated from the preserved nanosecond fields.** All 36 clean trials completed successfully; every file's expected size and SHA-256 matched.

| Case | Bytes per trial | vbaurfs operation | vbaurfs wrapper | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | SSHFS 3.7.7 uncached |
|---|---:|---:|---:|---:|---:|---:|
| [First baseline](receipts/append/baseline-20261123T084059-1034/) | 67108864 | 87.934 | 87.298 | 359.466 | 358.642 | 347.039 |
| [Response-publication candidate](receipts/append/server-candidate-20261123T085115-2447/) | 33554432 | 87.736 | 86.550 | 281.479 | 317.680 | 318.523 |
| [Immediate control](receipts/append/server-control-20261123T085138-24821/) | 33554432 | 88.493 | 87.085 | 319.714 | 321.369 | 321.776 |

The candidate/control operation-median ratio is **0.991454**, a 0.855% lower displayed median. There are only three samples per arm and these are chronological treatment/control blocks, not alternating pairs or confidence intervals. This small observed difference is not evidence of harm, and this study does not attribute reference changes to a server-only candidate.

In the initial baseline, default SSHFS repetition 1 was slower in both its operation interval and its process-wrapper interval than repetitions 2 and 3. No cold or slow sample was removed. The separately named 64 MiB baseline and 32 MiB candidate/control blocks are not pooled or converted into a source-caused trend. The strongest SSHFS operation medians were **359.466 MiB/s** in the initial baseline, **318.523 MiB/s** in the candidate block, and **321.776 MiB/s** in the control block. The reference's variability is retained rather than selecting the best historical number.

## Why response batching cannot repair this append path

A separate metrics-enabled run repeated the same 16 KiB append geometry. Its timing is **excluded** from the clean tables. Metrics were enabled on the vbaurfs client and server, not on the SSHFS arms. The table below reports only measured RPC/queueing costs; it is not a complete CPU profile.

| Measurement | Requests | Mean latency (microseconds) |
|---|---:|---:|
| `client.rpc.WriteFH.latency_ns` | 2176 | 156.325 |
| `server.dispatch.WriteFH.latency_ns` | 2176 | 33.748 |
| `server.request.WriteFH.worker_ns` | 2176 | 35.120 |
| `client.rpc.GetAttr.latency_ns` | 15 | 294.715 |
| `server.dispatch.GetAttr.latency_ns` | 15 | 76.608 |

The metrics run contained **2176 `WriteFH` requests** for its 2,048 measured append calls plus a 128-call warmup, rather than an extra attribute exchange per write. The dominant observable behavior is synchronous acknowledgment waiting and transport/FUSE overhead, not the eight-response server batch boundary that this prototype changes. A genuine asynchronous-append design must preserve cooperative append ordering, atomicity, and deferred-error delivery; this response-batch experiment does not attempt to redefine those semantics.

## Response-publication discriminant

The isolated server patch flushes completed responses through the existing publication path when eight have accumulated. Two otherwise matched artificial-delay builds were compiled with `VBAURFS_EARLY_PUBLISH_TEST_DELAY_NS=150000000`; only publication differed (`0` versus `1`). Servers used `--workers 4`. The Python probe authenticated one v15 TCP connection, sent sixteen fixed-payload `BenchmarkSink` requests in one burst, and verified every request ID, opcode, status, and exact response payload. The table reports elapsed receive times from burst submission.

| Build | First-eight maximum (ms) | All-response maximum (ms) |
|---|---:|---:|
| Publication off, late control | 151.139 | 151.139 |
| Publication on, early publication | 1.013 | 151.266 |

The timing difference shows that the injected ninth-item delay held the first eight responses in the control but not in the early-publication build. It is a positive mechanism control, not a user-workload benchmark. The retained probe recipe rejects an idle server that does not actually exercise the batch-delay boundary. Default/ordinary production compiles do not define the delay macro.

## Isolation and limitations

- Private tmpfs exports on iml39 and private FUSE/SSHFS mounts on iml310 supplied the workload. The SSHFS arms are default single-connection, `max_conns=4`, and explicitly uncached configurations of the retained SSHFS 3.7.7 build; they are configuration variants, not different SSHFS releases.
- All three clean cases used the exact same client executable, hash `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`. The candidate and its immediate control differ by the server patch and publication compile flag. Ordinary server and client binaries were captured from the hosts that actually ran them.
- These are small-synchronous, warm-memory LAN observations. They do not test physical-disk durability, WAN latency, many-client scalability, encryption, access control, or a universal network-filesystem ranking. Existing [NFS production observations](../../../network-filesystem-comparison.md#class-b-kernel-nfs-production-mount-observations) and [rootless Samba protocol observations](../../../network-filesystem-comparison.md#class-c-samba-smbclient-protocol-transfers) retain their different, explicitly qualified scopes.
- No production performance gate was declared: there was no winning candidate to promote. The mechanism-only patch and injected delay make this a bounded negative application result, not a complete asynchronous-append implementation or a whole-protocol safety certification.
- 2 [setup-attempt directories](receipts/setup-attempts/) have no `trials.jsonl` and contribute no measurement. `append-preflight-trace.log` preserves an earlier local-host launcher mistake; the actual append driver was then run on its documented client host iml310. Neither creates a discarded filesystem timing sample.

## Evidence and executable/source bindings

- [`analysis.json`](analysis.json): mechanically derived per-trial rates, medians, ranges, RPC means, protocol-probe timings, and source/binary identities.
- [`receipts/append/`](receipts/append/): four independent runs, including the separate metrics run. Configuration, hashes, stdout/stderr, content expectations, raw trial order, metrics, and cleanup receipts are retained.
- [`receipts/publication/`](receipts/publication/): the raw probe, its controller, server/probe logs, binary identities, and endpoint records. Credentials are deliberately excluded.
- [`binaries/`](binaries/): the exact ordinary client, ordinary server, candidate server, and matched artificial-delay probe servers.
- [`source/`](source/): baseline source archive and manifest, candidate `server.cpp`, and the candidate-only patch. The retained archive's SHA-256 is `714b113c547fe6973cb873338f7778649a85d16d905270eff40fd4d3d66b1dbf`; its captured `src/client.cpp` and `src/server.cpp` hashes are `ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f` and `bad9c8ec76294c80b1ad5aa6c148c6d2ffd9d469eac2ab653b8004bbea6dd475`.
- [`build-logs/`](build-logs/): actual compile commands and flags. The application candidate does not define the test-delay macro.
- [`receipts/lab-cleanup.log`](receipts/lab-cleanup.log): zero measured processes, mounts, live token files, and recorded listening endpoints on the relevant hosts.
- [`verification.json`](verification.json): complete closure validation and negative controls, plus [`SHA256SUMS`](SHA256SUMS) for every other artifact.

The retained source, source manifests, executable identities and captured executables are not claims of equality with a later working tree. The laboratory fixture has been removed; these records describe an immutable experiment, not a turnkey installer for those now-removed lab paths.

## Offline verification and regeneration

From this directory:

```sh
# Regenerate summary and report deterministically from frozen records.
python3 verify.py --write-analysis --render

# Revalidate every raw trial, identity, generated file and negative control.
python3 verify.py --check --self-test --record

# Freeze the artifact map, then independently verify it.
python3 verify.py --manifest
sha256sum --quiet -c SHA256SUMS
```

Capture verifier stdout outside the evidence root when manually reproducing `--record`, so no generated log can change during hashing. No network, remote execution, server, mount or new benchmark is needed for any offline command. The verification run and manifest cover the report itself; `SHA256SUMS` excludes only itself. Read the [general comparison](../../../network-filesystem-comparison.md) for the broader protocol feature matrix and older, separately scoped measurements.
