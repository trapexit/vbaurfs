# Direct-response correctness evidence

This bundle records loopback protocol and backpressure checks for the
uncontended server direct-response path. It makes no cross-host performance
claim and is not a release certification.

## Scope and source pin

- Wire protocol: 15.
- Executed server binary SHA-256: `8c25c8c4b168210b729e4712a3499f4a4adff8dcd37cb3805303df4d5fc1ec38`.
- The archive at [`source/source.tar`](source/source.tar) is the source snapshot
  captured by the comparison launcher for this server implementation. It
  excludes `.git`, build outputs, and the vendored libfuse build directory.
- The executable probe is [`harness/direct_response_probe.py`](harness/direct_response_probe.py).
- Raw reports, metrics, arguments, and server logs are under [`raw/`](raw/).
  Authentication token files and generated export fixtures are intentionally
  not included. The argument records identify token paths, not their contents.

## Main protocol checks

The protocol-v15 checks exercised an idle Rename, a missing-path
GetAttr status, a large ReadFH followed by two smaller responses, a partial 64
KiB ReadFH tail followed by GetAttr, and a deliberate disconnect during a
partial response followed by a fresh healthy session. All eight checks in the
report passed. They cover rename/status preservation, large/then-small queue
ordering, byte-exact partial-tail continuation, a healthy fresh session after a
deliberate disconnect, complete contention responses, post-contention
operations, actual queue engagement, and full tail drain.

In the initial metrics snapshot, Rename took the direct path once; GetAttr took
it twice. There were two partial direct frames, one deliberately disconnected,
and one remaining saved tail fully drained before the following GetAttr. The
raw disconnected-prefix counter is not incorrectly presented as a flushed tail.

## Four-worker bounded-queue contention

The probe issued 1,536 outstanding 65,536-byte
ReadFH requests with 4 workers before initial draining. That is
100,663,296 response-payload bytes (96 MiB)
processed through the bounded response queue, not a claim that all 96 MiB was
queued simultaneously.

Every response status, opcode, request ID, length, and deterministic payload was
verified: 1,536/1,536, with no loss, duplication, or
unexpected ordering. GetAttr and Release then succeeded on the same connection.

Authoritative mechanism counters are:

| Observation | Value |
|---|---:|
| Direct ReadFH frames | 3 |
| Queued responses | 1533 |
| Queue-delay observations | 1533 |
| Sampled response-queue depth: maximum | 511 |
| Sampled response-queue depth: observations | 69 |
| Enqueue deadline drops | 0 |
| Direct-send errors | 0 |
| Partial direct ReadFH frames | 3 |
| Saved direct tails fully drained | 3 |

Queue depth was sampled (69 observations), not continuously recorded;
511 is the maximum of those samples. All partial direct ReadFH frames had a
saved tail, and each such tail was fully drained exactly once. The partial and
fully drained tail counts match. The queued-response and delay counters demonstrate that
the scenario exercised the bounded queue rather than accidentally covering only
uncontended sends.

## Re-running the probe

From a repository checkout with a freshly built compatible server:

```sh
export TMPDIR="${TMPDIR:-$HOME/tmp/omp}"
mkdir -p "$TMPDIR"
OUT=$(mktemp -d "$TMPDIR/vbaurfs-direct-response.XXXXXX")
rmdir "$OUT"  # the probe requires a previously unused output path
PROBE=docs/benchmark-results/2026-11-21/direct-response/correctness/harness/direct_response_probe.py
python3 "$PROBE" --server build/vbaurfs-server --out "$OUT"
```

The probe binds temporary loopback ports and creates its own export directories
and mode-0600 authentication tokens. Normal exits and handled exceptions or
signals stop its owned server through a bounded shutdown path. It records the
server binary hash in the report. It does not mount FUSE or contact the
comparison lab hosts.

## Integrity

[`SHA256SUMS`](SHA256SUMS) covers every file in this bundle except itself. Check
it from this directory with:

```sh
sha256sum --quiet --check SHA256SUMS
```

Measured values above were generated from [`raw/report.json`](raw/report.json).
The checked source-binary and metrics hashes are preserved in that JSON.
