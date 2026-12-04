# Protocol-v16 ordered append prototype: rejected

Date: 2026-11-23

## Disposition

**Not adopted. No performance result is claimed.**

This was an isolated investigation of the measured 16 KiB append gap, not a
wire-compatible change to the existing protocol-v15 series. It introduced
`BEGIN`/`END`/`ABORT` flags, per-handle transaction identifiers, a per-inode
transaction gate, and an optional client append window. The candidate was not
merged or committed, and it did not reach a mounted runtime benchmark.

The narrower protocol-v15-compatible inline server-dispatch experiment is a
separate candidate. Neither it nor this rejected pipeline should be inferred
from the source hashes below.

## Source identity and build

| File | Candidate SHA-256 |
|---|---|
| `src/client.cpp` | `f9fc7a9bad0bab01376edb28af81e3bc51fc6a684b4215539a69b28962e32d66` |
| `src/server.cpp` | `db765bdb2f74bc964d3427a557bfbf0a11c1ce30b33c835d1d9aa2e0db41047b` |
| `src/common.hpp` | `1da29c3d0b8e636142ed7c1bdafa7ff5624d3a07e27818010cf7490d13d8742d` |

`common.hpp` declared protocol version 16 and defined the three append flags.
`append-rejected-source.tar.gz` is the exact captured `src/` tree, with archive
SHA-256 `557458563895b461af70918cb12bd0a2a17cce92314591f3443f2f7e40f68543`.
The source archive and its hash are receipts, not a claim that the prototype is
correct or present in another branch.

The compilation used the installed GCC 14 toolchain and its absolute static
`libatomic.a`, with the current project's normal warning and LTO flags:

```sh
compiler=/ms/dist/mstk/PROJ/rhdevtoolset/14.0-rhel9-1/bin/g++
archive=$("$compiler" -print-file-name=libatomic.a)
make -j16 all CXX="$compiler" LDLIBS_COMMON="$archive -lrt -pthread"
```

The build failed: `src/client.cpp:2184` defines `append_write_fh` with the same
signature already declared at `:1995`. Therefore the candidate did not produce
a validated executable, run the standard tests, or supply a runtime timing.
`build.log` is the captured compiler output rather than a successful-build log.

## Independent static review

An independent reviewer examined the exact files above without modifying them
or executing a build, mount, server, or benchmark. Four findings were classified
as merge-blocking. This document records the review; it does not claim runtime
reproduction of each error.

| Finding | Mechanism identified in the candidate |
|---|---|
| Worker starvation/deadlock | `server.cpp:1751-1757` could park a worker on a future transaction. A private worker batch can put that future BEGIN before the predecessor's required continuation or ABORT, making the continuation unavailable to every worker. The wait can also occupy an entire shard. |
| Disconnect teardown | `server.cpp:6149-6154` and the active-worker drain in `serve_client` came before the normal receive-side cancellation path. A worker parked for a missing predecessor can therefore prevent cancellation from being reached. |
| O_SYNC/O_DSYNC reporting | `client.cpp:2171-2180` drained with the latching write-window helper and then returned the full requested size. Combined with the checked FUSE write path, the reviewer identified a path where an append backend error is latched for a later fsync instead of preventing a successful full-size write acknowledgement. |
| Malformed transaction state | `server.cpp:1827-1833` activated a BEGIN|END transaction before rejecting inconsistent payload size. It left the protocol sequence depending on a corrective ABORT, rather than closing or rejecting the transaction before that dependency existed. |

A fifth, lower-severity finding described replacement of a real dispatch error
by a synthetic `append RPC is not active` cleanup error when request creation
fails before activation.

The direct parent inspection independently confirms the future-BEGIN worker
wait and the pre-write/after-drain ordering relevant to the first finding. The
remaining rows are independent-review findings against the preserved source;
none is presented as a measured production failure.

The reviewer also identified a conditional latency issue: when an early future
BEGIN receives a certified pre-write busy reply, the client sleeps for 1 ms
before retrying even after the ordered predecessor has completed. This could
throttle a pipelined 16 KiB window. It is a source-level concern, not a measured
throughput number, and was not repaired or re-benchmarked before rejection.

## Why the work stopped here

The prototype combined a wire-version change, a new transaction protocol, and
complex failure/abort/lifetime rules. Its shallow-feature unit change covered
the protocol-version tripwire only; no test exercised the new depth window,
split transaction interleavings, disconnect cancellation, malformed flags, or
O_SYNC/O_DSYNC append failures. Together with the explicit build failure and
blocking concurrency findings, that is insufficient for a safe performance
candidate. This comparison pass therefore does not continue the protocol
redesign or retain an untested implementation as a proposed product change.

The existing protocol-v15 synchronous callback behavior remains separate from
this rejected experiment. The measured append and SSHFS references in
`docs/network-filesystem-comparison.md` retain their original scope and are not
replaced by any number from this prototype.

## Receipts

- `append-rejected-source.tar.gz`: exact isolated candidate `src/` snapshot.
- `append-rejected-sources.sha256`: hashes reported above and the archive hash.
- `build.log`: observed failed GCC 14 build.
- This document: independent-review disposition and explicit scope boundaries.
