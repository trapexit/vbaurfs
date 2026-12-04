# Fresh current-source write confirmation

This is a bounded follow-up to the
[big-write source-isolation study](../big-write-isolation/README.md), not a
rewrite of its historical 21-case table or a general filesystem ranking. It asks two
questions about the exact working source measured here:

1. Does the current client still lose a protocol-matched 1 MiB buffered-FIO
   comparison to SSHFS?
2. What happens with the same client executable and server when genuine kernel
   cached writes are selected with `--no-direct-write`?

The answer on this snapshot is faster current vbaurfs in both runtime modes,
with full CRC-verified readbacks. The slow legacy mechanisms in the parent
report remain the measured attribution; the current execution avoids those
mechanisms rather than providing evidence for another invented coalescing
problem.

## Source and tool identity

- Client source: `ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f`.
  This is byte-identical to the archived current-isolation client.
- Client executable: `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`.
  This is also byte-identical to the archived current-isolation client binary.
- Server source: `bad9c8ec76294c80b1ad5aa6c148c6d2ffd9d469eac2ab653b8004bbea6dd475`.
  [`current-server-wakeup.patch`](current-server-wakeup.patch) is its one
  bounded-wakeup hunk relative to the parent study's archived current server.
  The writegate and direct-response paths are unchanged.
- Server executable: `ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979`.
- FIO 3.35 and SSHFS 3.7.7, using the retained toolroot from the parent study.
- Memory-backed private exports on `iml39`, client mounts on `iml310`.

The exact executed driver and launcher copies are under
[`provenance/`](provenance/). Their fixed private path values are retained as
an execution record, not presented as portable one-click reproduction commands.
The parent report supplies the FIO command, source archives, and reproduction
recipe. Every cache-policy execution used the same client binary; `candidate`
in its receipts means only the recorded `--no-direct-write` launcher option.

## Common workload and checks

For every full-size case, one FIO job used `rw=write`, `bs=1m`, `size=2g`,
`ioengine=sync`, `direct=0`, and `end_fsync=0`, with `verify=crc32c`,
`verify_fatal=1`, `verify_dump=1`, and `unlink=1`. A 64 MiB warmup per profile
was excluded. Three measured executions alternated role order in each phase.

Each full case has an exact 2 GiB FIO write and a 2 GiB CRC verification read.
Client and FIO exit statuses are zero. vbaurfs metric snapshots were enabled for
both binary roles; these are not uninstrumented defaults or disk-durability
numbers. In particular, `end_fsync=0` and kernel cached completion are not
claims of committed storage at the time the application write loop finishes.

## Current vbaurfs versus SSHFS

Rates below are the three measured FIO write rates and their median, in MiB/s.

| Client runtime | Repetition 1 | Repetition 2 | Repetition 3 | Median |
|---|---:|---:|---:|---:|
| Current vbaurfs defaults | 1126.513 | 1241.212 | 1158.371 | **1158.371** |
| SSHFS 3.7.7 | 590.372 | 601.999 | 628.414 | **601.999** |

Every current execution had 2,048 FUSE write callbacks, all exactly 1 MiB.
`client.fuse.big_writes_requested` was set, `client.fuse.max_pages_requested`
was 512, and no max-pages-unsupported counter was recorded; 4 KiB callbacks did
not recur. Mean per-callback in-flight depth was
2.998-3.022, getxattr latency was 0.520-0.716 us, and in-flight wait was
1.276-1.438 us. Server positioned-write retries were zero in every repetition.
These counters agree with the already-measured legacy cause in the parent
report: they do not show a suppressed 1 ms attribute settle or write-gate
retry storm hidden behind the throughput result.

The write handles in this workload were write-only. Current default
`direct_write=true` therefore made them FUSE direct-I/O handles even though FIO
used `direct=0`. This result is deliberately not relabelled as kernel page-cache
buffering; the next experiment measures that separately.

## Same executable: default direct-write versus kernel cached writes

| Client runtime | Repetition 1 | Repetition 2 | Repetition 3 | Median |
|---|---:|---:|---:|---:|
| Default direct-write | 1125.893 | 1153.803 | 1117.903 | **1125.893** |
| Same binary with `--no-direct-write` | 1576.597 | 1939.394 | 1939.394 | **1939.394** |

The cached arm had no direct-write handles and requested kernel writeback cache.
The default arm did the reverse, with the explicit direct-write activation and
implicit cache-disable counters. Server retries remained zero. Cached runs had
2,139-2,187 FUSE callbacks with observed sizes between 4 KiB and 1 MiB, about
1 MiB on average, and mean in-flight depth 13.452-13.674 out of the configured
16-RPC limit. Those mixed-size cached callbacks must not be confused with the
legacy profile's 524,288 uniformly 4 KiB callbacks.

The cache comparison is an application-write-phase result with verified
subsequent content, not an `fsync` or durability equivalence proof. It also does
not justify globally reversing the default without multi-writer and
error/completion tests: the direct-write default exists partly to avoid
single-kernel-writeback-worker serialization under many concurrent writers.
For an O_RDWR cached-write experiment, `--no-direct-read` is additionally
needed under current defaults; this measured workload used write-only handles.

## Interpretation

The actual old cause is the combination demonstrated by the source-isolated
controls: missing large FUSE delivery, remote settlement of restricted
privilege attributes that could never supply file contents, and legacy
exclusive positioned-write admission. Coalescing alone was not the cause;
logical coalescing stayed around 1 MiB while callback geometry and settlement
changed. Those fixes are already present in the measured current source.

A still-slow mounted deployment should first have its running client and server
executable identities and mount options bound to this evidence. Rebuilding does
not change an already-mounted old client, and legacy/current protocol peers
must match. Append-mode and fully synchronous handles are different code paths
and are outside these sequential positioned-write probes; they need a separate
measurement if they are the actual workload.

## Receipts

- [`observations/current-vs-sshfs/`](observations/current-vs-sshfs/): alternating
  current-client and SSHFS execution records.
- [`observations/direct-vs-kernel-cached/`](observations/direct-vs-kernel-cached/):
  alternating same-binary direct-write and kernel-cached records.
- [`provenance/`](provenance/): exact executed drivers, shared run helper and
  cached-runtime launcher.
- [`verify.py`](verify.py): offline validation of every retained full case and
  warmup, role-specific cache counters, and injected incomplete-read and cache
  flag defects.
- [`verify.log`](verify.log) and [`verification.exit-status`](verification.exit-status):
  the retained validation output and status.
- [`SHA256SUMS`](SHA256SUMS): hashes of every other file in this sibling bundle,
  excluding the manifest itself. The parent bundle's existing manifest is
  unchanged by this addendum and passes its own full check.

`async_flushes` and `sync_flushes` are caller-branch counters, not a complete
RPC-attempt ledger. The verifier instead compares actual
`client.rpc.WriteFH.requests` against `server.dispatch.WriteFH.requests`, with
zero server write-retry counter events required for the vbaurfs runs.

The parent bundle's `validate.py` was also rerun successfully: all 21 original
cases, source/binary bindings, callback/settle/retry mechanisms, and all five
injected-defect rejections passed.
