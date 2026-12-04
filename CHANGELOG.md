# Changelog

All notable changes to this project are documented in this file. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

`[Unreleased]` contains changes not yet in a tagged release. Binary version output
is generated from `VERSION` in the Makefile, the single version source.

## [Unreleased]

## [3.0.0] - 2026-12-03

### Added
- `README.md` now documents the actual `make install` contract: server, client,
  and `tcp-throughput` under `PREFIX`/`DESTDIR`, matching non-default `BUILD`
  selection, and the client runtime requirements `/dev/fuse` and
  `fusermount3`. It does not claim package, service-unit, man-page, or
  uninstall support.
- Metrics snapshots (`VBAURFS_METRICS=1`) now start with process resource
  rows on both binaries: cumulative user/system CPU microseconds and
  voluntary/involuntary context switches as counters, plus `gauge` rows for
  resident set size, its peak (VmHWM) and thread count. These make CPU per
  GiB, CPU per operation and memory footprint measurable without an external
  profiler. Sampling happens only at dump time.
- Read-cache gating is now per inode. A pending write window on one file no
  longer makes reads, fstats and other operations on an open handle of a
  different file wait for it to drain, and a write no longer invalidates
  other files' client read buffers. Path-based operations (stat, open,
  lookup, truncate, directory operations) still settle every pending
  window. Handles whose backend identity is unknown keep the mount-wide
  behavior. A new `isolated_read` case in `tools/test-buffered-append.py`
  pins this. Measured effect and method:
  `docs/benchmark-results/2026-11-27/writer-reader-coupling/`.
- Protocol 18 folds an fsync into the last write. When a handle holds one
  coalesced buffer and nothing in flight, `fsync`/`fdatasync` now sends it
  as one `WriteFH` carrying the new `kWriteSync`/`kWriteSyncData` flags, and
  the server syncs before replying: one round trip instead of a write
  followed by `FSync`. On loopback, 4 KiB write+fsync went from 366 to 201 us
  median and 200 FSync RPCs to none. With writes still in flight, or after a
  stale handle, the old drain-then-FSync path runs. A failed folded write
  is reported by that fsync and never replayed. Client and server must both
  speak protocol 18.
- READDIRPLUS records are now linked to FUSE nodes at delivery, the way a
  lookup links them, so the kernel caches each listed entry with its
  attributes. The client sends each record's `st_dev` (protocol 17 already
  carries it) to the vendored lib, which keys the entry by
  `(st_dev,st_ino)` with per-record lookup accounting; previously every
  record went out with nodeid 0 and the first stat of each name cost a
  LOOKUP RPC. On loopback, listing 2000 files with an lstat per entry as it
  arrives went from 2003 GetAttr RPCs and 450-580 ms to 3 GetAttr and
  85-90 ms. A listing buffer filled before the reply of any request that
  may have changed a binding or attribute is delivered unlinked, so it
  cannot reinstate older attributes; record validity is shortened by the
  buffer's age. Tools that read every name before their first stat still
  look up the names the kernel listed without attributes (179 of 200 in
  `make test-rpc-counts`). Same change: a new directory or other non-file
  object that reuses the inode number of a removed regular file the mount
  had looked up is no longer bound to that file's node; before, listing
  such a directory through the mount failed with ENOENT (reproduced on
  XFS). `tools/test-readdir-rewind.sh` covers
  changes between listing windows, hardlinks listed together, a 2000-entry
  listing and inode reuse; `make test-rpc-counts` has a new `ls-l` step.
  Evidence, including a lookup-reference balance check with injected reply
  failures: `docs/benchmark-results/2026-11-27/readdirplus-linking/`.
- `tools/scorecard.py` runs fio from its private scratch directories, so a
  verify run no longer leaves `*-verify.state` files in the caller's
  working directory. Lab results:
  `docs/benchmark-results/2026-11-27/scorecard/`.
- The server's 1 MiB request-buffer tier now holds 1 MiB plus 64 KiB, so the
  default 1 MiB coalesced `WriteFH` frame (1 MiB of data plus its request
  fields) uses it instead of an 8 MiB buffer. In a 16-stream loopback burst
  (16 x 64 MiB written then read back, 1 MiB `O_DIRECT`), the largest pool
  buffer handed out fell from 8 MiB to 1.06 MiB and retained anonymous server
  RSS from 205-315 MiB to 149-188 MiB (three to four runs each). Glibc keeps
  freed pool memory mapped: on the earlier build, setting
  `GLIBC_TUNABLES=glibc.malloc.mmap_threshold=262144` in the server's
  environment left 43-48 MiB after the same burst, at the cost of an mmap per
  large buffer allocation. That setting is documented here, not applied by
  default.
- `make test-rpc-counts` (also run by `make check`): a fixed
  single-threaded script on fresh loopback mounts fails when any per-step
  `client.rpc.<Op>.requests` count exceeds its bound in
  `tools/rpc-counts.golden`, when a listed counter is missing, or when an
  unlisted RPC appears; counts below a bound print a `NOTE`. Also
  `make pgo`, which replaces `generate-pgo`/`use-pgo`: it builds
  `BUILD=pgo-gen`, trains it with `tools/test-loopback.sh` into
  `build/pgo-profile/`, and builds `BUILD=pgo-use` (final binaries in
  `build/pgo-use/`). No speedup is claimed yet.
- Added a [bounded server append-wait study](docs/benchmark-results/2026-11-25/append-gate-wait/README.md).
  Against the pinned immediate-first client, a 250 us server wait reduced
  shared-phase client busy retries from 506 to zero and gave a 1.805197% pooled
  median-rate gain. Only 6 of 9 candidate pairs were favorable, and the median
  pair delta did not exceed same-binary placebo variation. The candidate missed
  the predeclared adoption gates and was not promoted; no production source,
  protocol, or default changed. Complete trials, source/binary identities,
  payload controls, adversarial analysis, and cleanup receipts are retained.
- Added a [source-bound append retry-pacing boundary
  study](docs/benchmark-results/2026-11-24/append-retry-boundary/README.md).
  Nine alternating two-mount, same-file 16 KiB append pairs compare a 1 ms
  busy-append retry delay with 50 us, with nine additional same-binary control
  pairs. The candidate has an 18.306% B/A median-rate gain, wins all nine pairs,
  and exceeds the measured placebo variation, but misses the predeclared 20%
  promotion threshold. It was not promoted; no production source or default was
  changed. Full records, controlled source/binary receipts, payload negative
  controls, deferred-error coverage, cleanup records, and offline verification
  are preserved separately from the rejected ordered-pipeline prototype.
- Added a [source-bound append and response-publication
  study](docs/benchmark-results/2026-11-23/response-publication/README.md).
  It retains all 36 clean trials, complete content hashes, measured RPC costs,
  exact executable identities, a separately validated protocol mechanism,
  artificial-delay controls, and a deterministic offline evidence verifier.
  The prototype did not demonstrate an application append improvement, so no
  production source or default was changed.
- Added a [source-bound buffered large-write attribution
  study](docs/benchmark-results/2026-11-23/big-write-isolation/README.md).
  It separates FUSE big-write granularity, restricted-xattr settlement, and
  legacy server positioned-write admission using 21 full CRC-readback cases,
  matched positive and negative controls, a self-checking offline verifier,
  and focused deferred-error, overlap, and synchronous-write checks. Raw
  receipts, buildable source snapshots, surgical patches, invocation records,
  and the measurement limitations are retained; no universal filesystem
  ranking follows from this source-only study.
- Added opt-in `--buffered-append` (default off). Ordinary `O_APPEND`
  callbacks of at most 256 KiB are accepted locally and delivered to the
  server's EOF in order, one flight per handle (one 256 KiB staging group
  plus one flight; at most 16 workers per client). `O_SYNC`, `O_DSYNC`,
  `O_DIRECT` and oversized appends stay strict; `fsync` and close drain and
  report delayed errors. A client crash before drain can lose accepted
  data. In the [matched 16 KiB study](docs/benchmark-results/2026-11-26/hardlink-coherence/README.md)
  it raised open-through-close throughput 3.87x/3.97x over strict at 64/128 MiB
  and was 1.18x/1.15x faster than cached SSHFS; p99 write latency and the final
  fsync were slower.
- Added mounted gates `make test-buffered-append` and
  `make test-hardlink-visibility` to `make check`.
- Added bounded pipelining for direct client reads larger than 512 KiB:
  independent 512 KiB request sinks, at most four in-flight RPCs, and ordered
  handling of short reads, errors, retries, and cache-generation changes.
- Added a one-way read-engagement latch for alias invalidation. Handles that
  have never read can avoid unnecessary locking; handles that have entered any
  read path retain full invalidation for their lifetime. Opt-in counters make
  the skipped and locked populations explicit.
- Added an offline complete-trial derivation for the preserved 2026-11-22 full
  matrix. It recomputes 400 external FIO trial values using direction-specific
  `io_bytes` and process-wrapper intervals, while retaining original reference
  selections, all cached SSHFS medians, and the existing metadata results.
- Added an uncontended direct-write path for server responses of at most
  64 KiB. Complete writes bypass response-queue and eventfd dispatch when no
  sender owns the socket; partial frames retain FIFO order through the sender's
  dedicated tail queue. Larger responses, contended sends, and nonblocking
  zero-progress sends retain the existing bounded response queue. Opt-in
  metrics distinguish direct sends and saved-tail drains from queued replies.
- Extended the uncontended direct-send path to client payload suffixes of at
  most 64 KiB when the outbox is empty, no other thread is sending, and, for a
  non-empty suffix, no other RPC is outstanding. The in-flight test is a send
  heuristic, not the wire-ordering mechanism. Zero-payload requests retain
  their direct path; larger or concurrent suffix sends retain the sender path.
  A partial direct send copies its unsent
  bytes into an owned tail placed before requests queued during that send,
  preserving byte order without retaining the caller's suffix buffer. Added
  payload-boundary and strict FIFO regression cases. `make test` now performs
  ordinary and metrics-enabled unit-suite invocations, and the transport
  counter checks read cumulative totals rather than constant observation
  counts.
- Preserved the [small-suffix transport gate study](docs/benchmark-results/2026-11-22/small-suffix-loadgate/README.md)
  with paired random-write/append experiments and a separate full matrix. It
  records a bounded append improvement without claiming general QD1/QD32 gains.
  The full matrix has only sequential and parallel 1 MiB write workloads, no
  random-write FIO workload, and clearly reports candidate-vs-baseline median
  outcomes. Both raw full-matrix legs and the offline validators are retained.
- Preserved a source-bound, five-repetition direct-response comparison using
  independent tmpfs roots on the two benchmark hosts. Its candidate exceeded
  the maximum cached-SSHFS median across both full legs in all 17 metrics and
  the stronger ssh377-uncached median across those legs in all nine uncached
  metadata phases. The [evidence bundle](docs/benchmark-results/2026-11-21/direct-response/tmpfs-validation/README.md)
  retains source archives, binary receipts, raw trials, and an offline verifier.
  Both vbaurfs configurations led their SSHFS comparison in this backend, and
  the candidate had two lower sequential 1 MiB read medians than its own
  baseline; this is not a shared-NFS or universal performance claim.
- Preserved a [separate four-pair QD32 read-attribution
  study](docs/benchmark-results/2026-11-21/direct-response/qd32-attribution/README.md)
  with raw receipts and timestamp-derived execution order on the earlier
  shared-root backend. It records substantial backend-read variability and is
  not an all-metric performance rank or proof of a universal direct-response
  speedup.
- Added protocol-v13 OpenReadFH. Ordinary read-only opens of regular files
  return a real retained descriptor plus up to 4 KiB of offset-zero data, so
  the normal first read can avoid a second RPC. Non-regular files, direct
  reads requested by the application, writes, truncates, and appends retain
  their original Open/Read behavior. A short fused read seeds the existing EOF
  memo and completes without an unnecessary trailing zero-byte ReadFH RPC;
  its returned bytes and later-read freshness behavior are unchanged.
  Protocol-mismatched peers are rejected
  at the handshake rather than exposing fallback differences on open.
- Added `tools/networkfs-metadata.py`, a process-local metadata operation-sequence
  benchmark with deterministic file counts, verified 32-byte payloads, latency
  statistics, explicit fixture sizes, and cleanup-on-success plus best-effort
  exception cleanup.
- Added a comprehensive network-filesystem comparison summary to `README.md` and a
  full report in `docs/network-filesystem-comparison.md`. Preserved receipts for
  controlled vbaurfs/SSHFS/tmpfs tests, NFSv3/v4.1 deployment observations, a
  private Samba protocol-client fixture, and a raw TCP baseline. The report also surveys
  common network, distributed, shared-block, object-adapter, and VM transports,
  with evidence-class and feature/configuration limitations rather than a
  fabricated universal performance ranking.

### Changed
- Kernel writeback cache is now explicitly opt-in (default off). Previously,
  `--no-direct-write` without a cache setting implicitly negotiated writeback;
  two concurrent mount-local appends were placed correctly at the server, but
  each mount could report only its own writer's contribution to `st_size`.
  POSIX `tools/test-posix-compat.sh` leg P04D now covers the coherent ordinary
  `--no-direct-read --no-direct-write` configuration. Explicit
  `--kernel-writeback-cache` retains its measured performance tradeoff and
  backend append atomicity, but accepts mount-local metadata: zero attribute
  timeouts and `syncfs` cannot make cross-mount append sizes authoritative.
  The cached-append and writeback-hardlink fixtures now request the mode
  explicitly, including an effective-dump assertion in the latter.
- Version 3.0.0 uses wire protocol 18. Client and server must be upgraded
  together: the handshake rejects older protocol peers rather than attempting
  a mixed-version session.
- On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP` (before Linux 6.6), the
  shipped default deliberately keeps write-only handles on coherent cached
  writes whenever readable handles use the page cache. It does not adopt the
  experimental per-inode direct-open mode. This avoids putting a direct writer
  beside a cached reader and does not impose that experiment's reader-side
  `MAP_SHARED` restriction. Linux 6.6+ and
  explicit `--direct-read` retain direct write-only handles. The explicitly
  unsafe `--fast-write-only` override still makes every write-only handle
  direct and accepts the stale-reader risk. Requested kernel writeback keeps
  its existing opt-in same-page append limitation. The per-inode rate, tail,
  and resource measurements remain a historical experiment record in
  `docs/benchmark-results/2026-11-28/per-inode-open-modes/`; they are not
  measurements of the final 3.0.0 candidate or substitutes for its gate.
- CI is configured to run for pushes to `master`, pull requests, `v*` tag
  pushes, and manual dispatch, retaining `CHECK_FUSE_REQUIRED=1`. This is a
  workflow configuration change, not a claim of a remote run for this release.
- Sequential read-ahead now defaults to a callback-sized refill between
  512 KiB and 1 MiB. Positive `--read-ahead-size` values still select a
  fixed quantum.
- Deferred positioned writes now default to 128 asynchronous RPCs and a
  16 MiB outstanding-byte budget per handle, replacing the old 16-request
  count-only policy. `--write-max-in-flight-bytes=0` retains count-only
  limiting. The client prewarms its default pool to 16 connections; when only
  a smaller maximum is requested, the unset minimum follows that maximum.
  Explicit invalid minimum/maximum pairs remain invalid. These controls let
  small writes overlap delayed replies without presenting fresh connection
  handshakes as steady-state asynchronous-write work.
- Small positioned writes stage their actual payload instead of reserving
  the entire coalescing buffer. Writers in an uninterrupted mutation epoch
  avoid redundant alias scans and unnecessary wakeups of contending writers.
  See the [parity implementation and cross-host results](docs/benchmark-results/2026-11-26/parity-implementation/README.md)
  for matched SSHFS controls, tuning tradeoffs, correctness gates and binary pins.
- Reduced contended same-file append latency in `src/client.cpp`: an append
  RPC's first certified pre-write busy response is retried immediately, and
  subsequent busy responses in that RPC use 50 us instead of the former
  unconditional 1 ms delay. Retry bounds, timeout handling, server pre-write
  certification, and the prohibition on replaying ambiguous or transport-failed
  appends are unchanged. No ordered pipeline or early durability response was
  introduced. A [nine-pair baseline/candidate study and nine-pair same-binary
  placebo study](docs/benchmark-results/2026-11-24/append-immediate-retry/README.md)
  measured 159.613 versus 127.011 MiB/s (25.668%) in the isolated two-mount
  16 KiB append workload, was faster in all nine candidate pairs, and met every
  predeclared adoption criterion. Exact shared-file payloads, deferred-error
  behavior, synchronous descriptors, source/binary identities, and scoped
  cleanup records were verified. Coverage includes busy appends under this
  configuration, not a claim of universal single-client, WAN, disk-backed, or
  durability improvements, and not O_APPEND-specific fault injection.
- Coalesced non-append payloads can occupy free asynchronous write-window slots
  instead of forcing a drain merely because they arrived as one aggregated
  payload. Overlap ordering, append handling, synchronous-write draining, and
  deferred-error reporting retain their explicit gates. A [paired
  baseline/candidate/placebo study](docs/benchmark-results/2026-11-21/write-path-paired/README.md)
  and a separate [three-arm QD1 SSHFS comparison](docs/benchmark-results/2026-11-21/write-path-reference/README.md)
  retain the exact binaries, complete trials, source validation, and cleanup
  records. The former improved QD1 direct writes but did not demonstrate an
  improvement in its 64 MiB append-plus-sync-plus-close workload.
- Successful Create responses in protocol v15 now carry the created entry's
  actual `struct stat`, collected during server-side creation. The client
  supplies it to the mandatory FUSE create-entry result instead of issuing a
  redundant `FGetAttr` on the same retained handle.
- Successful Chmod/FChmod responses in protocol v14 now carry the actual
  post-change `struct stat`. The client supplies it to the FUSE setattr path,
  avoiding a redundant attribute lookup for chmod-only updates. Compound mode,
  ownership, size, and timestamp updates retain the authoritative lookup
  whenever a later mutation supersedes the chmod response.
- Ordinary positioned writes now share a per-inode participation count instead
  of competing for the append transaction's exclusive gate. An active append
  still excludes positioned writes, and append begin still waits for positioned
  writes already in flight, but independent positioned writes no longer force
  busy replies and synchronous retries. An isolated positioned-only loopback gate
  checks concurrent content integrity and requires an empty client retry counter;
  the mixed phase separately verifies active append-transaction exclusion.
- Remote Release replies are consumed through the existing asynchronous request
  machinery rather than synchronous waits on the file-close path. The transport
  still owns and completes each response; flush/fsync and the existing write
  error latch remain the durability and deferred-error reporting paths.
- Idle append-coordination gates are reclaimed after transaction completion,
  handle/owner aborts, and the last positioned-write participant exits. Ordinary
  writes no longer accumulate one per-inode entry for every subsequent Release
  to scan; active and in-flight transactions retain their existing protection.
- Independent non-append positioned writes may now occupy free asynchronous
  write-window slots instead of requiring adjacency to the newest queued write.
  Full-range checks preserve overlap ordering and append behavior, while alias
  read buffers remain valid until outstanding writes on the handle have drained.
  Synchronous `O_SYNC` and `O_DSYNC` writes now drain the handle's pending
  requests instead of returning while their bytes are only queued.

### Fixed
- Preserved `O_NOATIME` when the cached write-backfill path reopens a
  write-only backend descriptor for reading. Readable 0600 files now retain
  their atime under `O_WRONLY|O_NOATIME`, with native controls and a plain
  cached-write control proving that the backfill actually ran.
- Made the vendored helper-directory configuration a tracked build input.
  Changing `PREFIX`, `EXEC_PREFIX`, `BINDIR`, or `FUSERMOUNT_DIR` now rebuilds
  affected objects and relinks the client instead of silently reusing a
  library compiled for a different helper directory. Unchanged settings do
  not cause recompilation or relinking.
- Fixed premature `EIO` from `--io-timeout-ms` when a request arrived after
  a fully idle response-header wait had already spent part of that timeout.
  Such a stale timeout now retries at a clean header boundary instead of
  failing the younger request. Timeouts with a request already outstanding
  when the header wait begins, and all partial-message timeouts, still fail
  the connection. `tools/test-io-timeout.sh` includes a delayed new request
  with request deadlines explicitly disabled.
- Fixed max-only client preset dump and reload. When the minimum connection
  count is not explicitly set, a smaller requested maximum now also becomes
  the derived minimum before CLI11 captures option defaults. Thus
  `--max-connections=4 --dump-config` records `min-connections=4` and reloads
  with min=max=4 instead of producing an invalid saved minimum of 16. An
  explicitly invalid `--min-connections=16 --max-connections=4` remains
  rejected with `min_connections cannot exceed max_connections`.
  `tools/test-client-preset-roundtrip.py` covers the exact dumped preset,
  reloaded mount, four live sockets, write/fsync/backend readback, and invalid
  explicit pair; naming that coverage is not a new 3.0.0 gate receipt.
- Added the separate Jeff Preshing lightweight-semaphore zlib notice to the
  third-party inventory in `README.md`; the source adaptation and its own
  notice remain in `vendored/moodycamel/lightweightsemaphore.h`.
- Fixed stale reads between hardlinked names opened by path with no
  intervening stat on a fresh mount. A LOOKUP that created a fresh node did
  not record its backend identity, so the second name of the same inode got
  its own kernel inode and page cache; a write through one name then left a
  primed reader of the other with stale bytes. Fresh nodes are now armed
  with their identity and file type at LOOKUP. New regression phase in
  `tools/test-hardlink-visibility.py` ("fresh-mount alias opened by path with
  no stat").
- Fixed EBADF on a partial-page cached write through a write-only handle.
  The kernel can issue FUSE_READ on that handle to populate an incomplete
  page, but the server tried pread on its O_WRONLY backend descriptor. For
  a regular write-only entry, the server now verifies and opens an
  independent read-only descriptor through `/proc/self/fd` just for that
  read, preserving the live writer and rename/unlink identity. The
  fresh-mount no-stat hardlink case, including the prior-server EBADF
  control, pins the fix.
- Fixed stale bytes from a hardlink: a reader that had already cached one
  name kept returning the old size or data after writes through another name
  on the same mount. Every name of one backing `(st_dev, st_ino)` now shares
  one FUSE nodeid and therefore one kernel page cache. Protocol 17 adds `st_dev`
  to every stat record. **Upgrade client and server together:** protocol 17
  rejects protocol 16 peers before any file operation.
- Fixed stale zero bytes for an open reader after a partial-page write
  through a write-only handle on kernels without
  `FUSE_DIRECT_IO_ALLOW_MMAP` (before Linux 6.6). Those kernels do not drop
  cached pages on direct-I/O writes, so write-only handles now write through
  the page cache whenever readable handles use it. Measured cost, iml310 to
  iml39: one 4 GiB writer 2303 -> 1356 MiB/s (0.64x paired, slower in 5/5
  rounds), eight parallel writers to separate files unchanged (1.02x).
  Same-file writers serialize on the kernel inode lock. Opt-in
  `--fast-write-only` restores direct write-only handles and accepts stale
  already-open cached readers. Linux 6.6+ and explicit `--direct-read` keep
  direct write-only handles.
- Restricted `security.*`/`trusted.*` getxattr probes are answered before
  path resolution, so they never wait on the server (for example while a
  hardlinked file's identity would otherwise be re-verified).
- Fixed reordered `O_APPEND` data on writeback-cache mounts. Writable append
  handles keep server-side EOF selection; a kernel writepage using a guessed
  append handle is explicitly positional (protocol 16).
- Fixed admission of a positioned write contiguous with the newest request
  but overlapping an older outstanding request on the same handle. The FIFO
  error, synchronous-write, and close/fsync boundaries are unchanged.
- Corrected the small-suffix evidence documentation: the rejected candidate's
  aggregate placebo-adjusted medians, QD32's distinct per-role execution counts,
  the driver's actual executable hashing/re-hashing, and the evidence boundary
  for retained native-status control cases.
- Distinguished the full matrix's FIO-internal per-job bandwidth convention from
  complete-process throughput. The corresponding complete-trial derivation
  preserves the original 17/17 tables while reporting 16/17 cached comparisons.
  The 2206802f matrix convention and the Class A wall-time scope are explicit.
- Clarified that queued separate-suffix requests use standalone scatter/gather sends
  and that the direct-send outstanding-request condition is per connection.
- Positioned writes that overlap any still-outstanding asynchronous write now wait for the necessary predecessor before further admission. The check covers every outstanding range, including an older range still buffered after a noncontiguous write, and does not change append handling or deferred-error reporting. The regression checks blocking versus disjoint admission and exact post-fsync content.
- Adaptive FUSE directory reads now request both `READDIR_PLUS` and
  `READDIR_PLUS_AUTO`. Each open directory handle records its buffer's encoding
  and forces a refill if the kernel switches between legacy and Plus requests,
  instead of parsing one format as the other on a nonzero-offset refill. The
  readdir regression covers the legacy rewind and 90,000-entry listing paths,
  plus 2,040 mixed-format entries with exact names/types, portable attribute and
  inode checks, create/unlink coherence, and nonzero request counts for both
  directory opcodes. The directory-size field is intentionally excluded because
  its representation is filesystem-specific; exact file sizes remain checked.
- FAllocate now captures the native syscall's `errno` before metric observation,
  preserving the backend error identity for RPCs with metrics enabled. The
  ordinary mount probe covered native success and a backend-rejected
  `FALLOC_FL_ZERO_RANGE|FALLOC_FL_KEEP_SIZE` request and confirmed that both
  requests reached the server counters.

### Documentation
- Corrected the earlier claim that helper-path changes required no
  recompilation.
- Recorded the retained cold 0200 cached-write `EACCES` limitation from
  CT-053; it is a retained backend-authority behavior, not a fixed defect.

## [2.0.0] - 2026-11-19

### Added
- Protocol v12 carries FUSE lock owner/PID on Lock/GetLock and append
  transaction id/logical size/flags on WriteFH, with a pre-write retry flag in
  the response. POSIX locks use retained owner-keyed backend descriptions for
  kernel range arbitration, inherited-close and partial-unlock behavior, and
  real F_GETLK PID attribution. Append chunks are serialized per inode across
  one FUSE callback among cooperating clients of one server; no atomicity is
  claimed across pre-callback kernel fragments, host-local writers, or
  independent servers.
- Deep normalized paths shorter than PATH_MAX use a confined component
  fallback after ENAMETOOLONG, preserving intermediate/final open flags and
  symlink confinement. Dangling open descriptors support fd-based
  stat/statx/chmod/chown/utimens/truncate through a pinned matching handle,
  and nodeid-alias plus metadata-L2 invalidation covers link/unlink/rename
  and metadata changes without evicting file-data pages.

### Changed
- Vendored dependencies are now CLI11 2.7.2, fmt 12.2.1, and scope_guard
  0.10.0; the moodycamel concurrentqueue headers already matched upstream
  1.0.5. The fmt migration uses `fmt/format.h` directly, and its microsecond
  literal preserves the upstream UTF-8 bytes with ASCII source escapes.
- The mergerfs-lineage libfuse fork now includes compatible node-retention,
  cache-fingerprint, and failure-cleanup updates through mergerfs commit
  ce3737ff3314ee0eb5edc38720b1a3f1fcb0e153. Its local POSIX-lock API, both
  readdir rewind resets, pre-INIT max-pages sizing, per-thread reply buffers,
  local stat hashing, and tmpfile ENOSYS handling are preserved. The
  incompatible upstream lock-removal and CRC32 changes were not adopted.
  The FreeBSD unmount fallback is also refreshed.
- First-party vbaurfs licensing has changed from ISC to GPL version 3 only
  (`GPL-3.0-only`). Vendored third-party components retain their existing
  licenses; historical records are unchanged.
- On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP`, the default keeps direct
  network reads but leaves readable handles kernel-buffered for mmap/exec.
  Explicit `--direct-read` retains the legacy old-kernel limitation, and
  write-only direct-IO behavior is unchanged. Executable opens now accept
  the kernel's internal `FMODE_EXEC` bit, then strip it before backend
  `openat2`, which rejects that internal marker. Unsupported user-facing
  `O_EXEC` behavior is unchanged.
- Documentation now separates historical protocol-v11 diagnostics from
  current source behavior and records the intentional setuid/setgid masking
  policy and unresolved kernel-owned mknod inotify ordering.

### Fixed
- Restored the missing upstream copyright and LGPLv2 license notices in
  `vendored/libfuse/include/fuse_common.h` and
  `vendored/libfuse/include/fuse_lowlevel.h`.
- Flush and fsync now exclude other per-handle write drainers until every
  detached inflight request has rejoined and its error is latched, so they
  cannot report success while another drainer still owns a failing write.
- Restored a warning-free release build: the two forced-inline helpers now
  declare C++ `inline`, and locally scoped C++ diagnostics preserve the exact
  GNU flexible-array Linux/FUSE wire layouts. Layout and diagnostic-scope
  controls, byte-identical release binaries, and the full FUSE-required gate
  verified the candidate against its preserved warning-producing baseline.

## [1.0.0] - 2026-11-17

First public release.

### Added
- Protocol v9: the server now acknowledges the client handshake so
  version/auth rejections surface as a clean client startup error instead
  of an opaque later transport break.
- `--version` on both `vbaurfs-server` and `vbaurfs-client` (single-source
  `VERSION` in the Makefile; the server Hello reply reports the same
  version).
- `--request-deadline-ms` client option (and
  `VBAURFS_CLIENT_REQUEST_DEADLINE_MS`): opt-in per-request steady-state
  deadline that fails an RPC with `EIO` after the given milliseconds
  instead of waiting forever on a live-but-silent server. Default 0 keeps
  the trusted-server behavior.
- `make check` target combining the unit suite and the malformed-frame
  probe.
- Cleanroom recreation specification (`docs/cleanroom-spec.md`),
  whitepaper (`docs/whitepaper.md`).
- Protocol v11 (wire-incompatible; handshake rejects mismatched
  versions cleanly): the `Rename` request carries a trailing flags
  field, so `renameat2` is supported end-to-end. The vendored FUSE
  layer now decodes the kernel's FUSE_RENAME2 request and calls the
  high-level `rename2` handler; the server validates the flags
  (rejecting `RENAME_WHITEOUT` and unknown bits with EINVAL) and calls
  `renameat2(2)` on its confined dir fds. `RENAME_NOREPLACE` fails
  EEXIST with both names untouched when the target exists and succeeds
  to a new name; `RENAME_EXCHANGE` swaps the two names and keeps the
  client node cache consistent via a two-step rehash.
- FUSE: `open(..., O_TMPFILE)` is refused cleanly with EOPNOTSUPP
  instead of crashing. The vendored high-level layer's `tmpfile`
  handler used to dereference a NULL operation (verified kernel
  segfault that killed the mount); it now answers ENOSYS when the op is
  unset, the kernel caches that and refuses O_TMPFILE locally for the
  rest of the connection (one round trip total), and the mount keeps
  serving.
- Protocol v10 (wire-incompatible; handshake rejects mismatched
  versions cleanly): new `Lock`/`GetLock` opcodes carrying POSIX record
  locks to the server, which enforces them with
  `F_OFD_SETLK`/`F_OFD_GETLK` on the handle's open file description -
  cross-client coherent, range-aware, lifetime bound to the open
  handle. The client now requests `FUSE_CAP_POSIX_LOCKS` so fcntl
  byte-range locks (`lockf`/`F_SETLK`/`F_GETLK`) are forwarded instead
  of handled per-mount. Documented divergences: blocking `F_SETLKW`
  blocks with a client-side 20 ms retry on contention and is
  interruptible (returns EINTR when the waiting request is
  interrupted); at most 4 concurrent blocking waiters are allowed
  (shared cap with `flock`) and the 5th gets ENOLCK. Locks are keyed
  by open file description (two handles to one file from one client
  conflict with each other); `F_GETLK` replies report pid 0; there is
  no EDEADLK deadlock detection. A
  flush-path `F_UNLCK` from a lock owner that never locked the handle
  (fork/exec child closing an inherited fd) is answered locally, so a
  child's exit can no longer erase the parent's lock, and files that
  never take a lock save one RPC per close.
- Server: `--read-only` rejects every mutating opcode server-side with
  EROFS (and Open with write/trunc/append/creat flags - O_TRUNC mutates
  on open); `FSync`/`SyncFs`/reads/xattr reads stay available. Client:
  `--read-only` mounts with FUSE `ro` so the kernel never sends
  mutations at all.
- Client: read EOF memoization. A server read that returned fewer bytes
  than requested proves the file ends there; the client remembers that
  offset and answers the kernel's follow-up EOF-probe read locally (0
  bytes, no RPC) for the trust window (`--eof-trust-timeout`, default =
  `--attr-timeout`; `0` disables; any buffer invalidation - write, alias
  mutation, reopen - drops the memo immediately). Growth made on the
  server side (or by another client) becomes visible only when the
  trust window expires - the same staleness contract as the attribute
  cache. Measured cross-host (iml39 -> iml310, same server, 2000 files
  of 1200-1999 B, alternating A/B legs, median): reading every file
  once 1.043 s -> 0.868 s (1.20x) and ReadFH RPCs 4000 -> 2000 (2/file:
  the data read plus one locally-answered EOF probe). The short-read
  comparison uses the size the RPC actually requested (a prefetch was
  issued at `--read-ahead-size`), so a full non-EOF prefetch buffer
  never seeds a false mid-file EOF (regression:
  tools/test-read-eof-memo.sh, 4 legs).
- Client: `--io-timeout-ms` (and `VBAURFS_CLIENT_IO_TIMEOUT_MS`), an
  opt-in steady-state socket stall bound. Armed once per connection as a
  fixed `SO_RCVTIMEO`/`SO_SNDTIMEO` right after the handshake (zero
  per-syscall cost on the hot path). A stall that fires while any request
  is outstanding - mid header/payload read, or a blocked send - tears the
  connection down with `EIO` (the wire framing or send offset is
  unrecoverable); only a completely idle header wait (no bytes read, no
  in-flight requests) retries, so healthy idle pooled connections survive
  long server silences. Note this also bounds response latency: a server
  that stays silent past the timeout while a request is outstanding loses
  the connection. Default 0 keeps the unbounded-blocking behavior.
- Client: `--fuse-read-spin-us` (and `VBAURFS_CLIENT_FUSE_READ_SPIN_US`),
  default 50. After answering a request, each FUSE reader thread polls
  `/dev/fuse` for up to this long before sleeping. The kernel hands each
  request to the longest-sleeping reader, so with 8 readers a synchronous
  stream woke a cold thread on another core for every request. Idle mounts
  pay nothing; `0` restores the old behavior. Cross-host (iml39 -> iml310,
  25GbE), HEAD vs new client, 5 alternating reps, median (min), GB/s:
  single-stream reads 128 KiB 1.56 (1.47) -> 2.87 (2.85), 1 MiB 2.84
  (2.31) -> 2.90 (2.89); single-stream writes, timed to close(), 128 KiB
  1.45 (1.08) -> 1.94 (1.73), 1 MiB 1.96 (1.77) -> 2.33 (1.78). 8 MiB
  single-stream and 8-stream reads/writes unchanged (within run-to-run
  noise). Metadata latency with N=2000 files (us): create 995 -> 933, stat
  269 -> 250, open+read 495 -> 435, unlink 696 -> 635; client CPU for that
  run 1.67 -> 1.81 s.

### Changed
- Client: faster single-stream sequential I/O defaults, measured cross-host
  (iml39 -> iml310, 25GbE, 8 GiB file, same server and file per A/B):
  - `--fuse-read-threads` default 1 -> 8, and a direct-I/O read that
    continues the handle's sequential stream now takes the buffered
    prefetch path instead of a synchronous RPC (short reads/EOF do not
    seed the sequence).
  - `--read-prefetch-depth` default 1 -> 2: single-stream reads
    1.58 -> 2.83 GB/s; 8-reader aggregate unchanged (2.91 GB/s).
  - Non-append `write()` no longer drains the handle's async write window
    before returning: it waits only when the window is full, and then only
    for the oldest in-flight `WriteFH`. Every other operation that can
    observe data or attributes first settles all handles' pending writes,
    so it still sees every `write()` that already returned. An async
    failure is latched on the handle and reported by the writer's next
    `write()`, `fsync()`, or `close()` (never dropped; never reported to an
    unrelated reader). `O_APPEND` writes still drain synchronously.
    `--write-coalesce-size` stays 1 MiB and
    `--write-max-in-flight` default 8 -> 16. Single 4 GiB writer, timed to
    close() returning (data in server page cache, not on disk), same
    server, alternating A/B: previous client at its defaults 1.06-1.17 GB/s
    (0.88-0.90 at 1 MiB/64); new client at its defaults 2.62-2.72 GB/s
    (1 MiB/64 2.47-2.84, 256 KiB/8 2.10-2.18). A 2 GiB urandom write with
    concurrent stat() calls reads back sha256-identical through the mount
    and on the server. 8 writers x 512 MiB unchanged at 2.89-2.90 GB/s.

- Server: the default worker-count cap was lowered from 32 to 16:
  `min(16, max(4, 2*hardware_concurrency))` in place of the former
  `min(32, ...)`. The change lands on hosts with more than 8 CPUs
  (9-15 CPUs: the resolved count drops from 2*ncpu to 16; 16+ CPUs:
  from 32 to 16; hosts with 8 CPUs or fewer resolve identically to
  before; the measurements below come from 256-CPU lab hosts only).
  Reference pairs from the 2026-10-21 confirm battery (4 reps per
  level, ABBA order, drift-corrected null floor 387.4 MiB/s on W_SEQ,
  ~26% of phase rate; receipt md5 976cec49ba86e7dc98d8cb934c02b172):
  16 workers 2456.1 MiB/s single-client sequential write vs the old
  32-cap 1753.7 (+32.3%, all four rep-pairs positive); 8 workers
  2435.3 vs 1693.0 (+47.5%); the 8-vs-16 head-to-head was NO-DIFF on
  all ten phases (-76.3..+247.9 MiB/s, mixed signs), and a 4-client
  concurrent run (three reps of 4 x 8 GiB 128K writes) ranked the
  pools 2636.2 / 2653.3 / 2668.4 MiB/s aggregate at 8 / 16 / 32 with
  zero failures and the bulk queue never binding (bulk_depth peaked
  at 63). 16 was chosen over 8 because the cap derives queue geometry:
  16 keeps `worker_count * 64 = 1024` admission slots where 8 would
  halve them. The new default resolves as `workers=16` under
  `--dump-config`.
- Server: closing a writable handle no longer calls
  `posix_fadvise(POSIX_FADV_DONTNEED)`. On dirty pages that call starts
  and waits for writeback inside the `Release` RPC while holding a server
  worker, so `close()` became a partial fsync. Measured cross-host: each
  Release blocked 2-9 s, and concurrent writers' in-flight `WriteFH` stalled
  up to 7.7 s behind it. After the change, Release takes 0.13-0.6 ms. For
  8 writers x 512 MiB, time until every close() returns improves from
  0.58-0.69 to 2.89 GB/s; a single 4 GiB writer goes 1.05-1.15 -> 1.12-1.25
  GB/s (ranges overlap). Time until
  the server's dirty pages reach disk gets slower (0.44-0.46 -> 0.11-0.22
  GB/s), because writeback now waits for the kernel's dirty-expire and
  background thresholds instead of starting at close. fsync'd writes are unchanged (0.41-0.44 GB/s,
  disk-bound). Durability is unchanged: data reaches disk through kernel
  writeback or an explicit fsync, as before.
- Client: requests `FUSE_CAP_ASYNC_DIO`, so one large direct-I/O
  `read()`/`write()` sends all of its FUSE requests together; the syscall
  still waits for every chunk. Measured cross-host, single 4 GiB writer,
  bs=8M, timed to close() returning: previous client 2.08-2.39 GB/s (2 runs);
  with this change and the read-buffer change below, 2.09-2.78 GB/s over 10
  runs (median 2.64). Low runs near 2.1-2.4 GB/s still occur.
- Vendored libfuse: read replies use a per-thread cached reply buffer
  instead of the shared global buffer pool, so each worker's copy target
  stays cache-warm and node-local. Cross-host hot-cache sequential reads at
  the default 8 read threads: bs=128K 1.25 -> 1.49-1.69 GB/s, bs=1M
  1.85-1.98 -> 2.42-2.88 GB/s; bs=8M unchanged at 2.89 GB/s.
- Client: `getxattr` of a `security.*` or `trusted.*` name is answered
  locally with `ENODATA` instead of a round trip the server always rejects
  with `EPERM`. On the measured hosts every stat() issued one
  `security.capability` getxattr (about 1 per stat in the client counters),
  most likely from kernel syscall auditing, which auditd runs there; the
  kernel's write path also checks it before clearing privileges. `ls -l`
  reads `security.selinux` per entry. So every uncached stat and every
  listed file cost one wasted RPC, and `ls -l` printed "Operation not
  permitted" twice per entry. Hosts without auditing may not see the stat
  part. `setxattr`/`removexattr` in those namespaces still fail `EPERM` on
  the server. Measured cross-host, alternating A/B,
  5 reps each, default timeouts: stat() of a cached file 121-133 -> 9.1-10.3
  us; `ls -l` of 1000 files 480-534 -> 303-328 ms on a fresh mount and
  347-399 -> 169-185 ms repeated, client CPU 45-51 -> 28-33 ticks, `ls -l`
  errors 2002 -> 0.
- Client: a request without a bulk payload is written to the socket by the
  calling thread when nothing is queued or being sent on that connection,
  instead of always being handed to the per-connection sender thread. This
  removes a cross-thread wake from every idle-connection RPC; bulk
  `WriteFH` bodies and anything queued behind a busy connection still go
  through the sender, which keeps write-behind and frame order unchanged.
  The direct write never blocks: if the socket buffer is full, the request
  (or the unsent rest of its frame) is handed to the sender, so a stalled
  server still fails the caller at `--request-deadline-ms` even with
  `--io-timeout-ms 0`. Counters `transport.send.direct` and
  `transport.send.direct_deferred`.
  Measured cross-host on 53ab2e4 against 5b48f1b, alternating A/B, 5 reps,
  `--attr-timeout 0 --entry-timeout 0` (three GetAttr RPCs per stat):
  single-stream stat 590.6-628.3 -> 542.7-584.6 us, client CPU 471-502 ->
  383-404 ticks per 20000 stats; 8 concurrent stat loops 10476-11314 ->
  11406-12369 stats/s with client CPU 681-821 -> 625-670 ticks. Sequential
  2 GiB dd read (1 MiB blocks) and fsync'd write unchanged within noise (3
  reps). Absolute latencies vary with host load between sessions; compare
  within a row.
- Server and client: lower CPU per stat and per directory listing.
  - Server: idle worker threads poll a lock-free queue-depth counter while
    spinning instead of taking the queue mutex on every spin iteration.
  - Server: directory listings call `telldir` once per reply page and use
    each entry's `d_off` as the cookie for the next one (previously
    `telldir` ran per entry), and each entry is encoded on the stack and
    appended to the reply in one copy.
  - Client: directory-reply decoding no longer zero-fills each FUSE dirent
    record before writing it (only the padding tail is cleared), and the
    buffer-capacity checks are inlined.
  - Client (vendored libfuse): the per-reply attribute-change detector is a
    four-word multiply/xorshift mix instead of a bytewise CRC32.
  Measured on iml310 (client and server on one host, loopback) against
  5f2a70f, alternating A/B, user-space instructions per operation (3 reps
  for stat/readdir, 5 for ls, all within 1% unless a range is given).
  stat = one `stat()` with `--attr-timeout 0 --entry-timeout 0`; readdir =
  one listing of a 2000-entry directory; ls = one `scandir` plus `stat` of
  every entry of that directory.
  - Server: stat 80.5k -> 21.3k; readdir 895k -> 314k; ls 5.22M -> 1.48M
    with `--fuse-read-spin-us 0`. At the default spin, ls runs land in one
    of two modes in both builds: 1.97M -> 0.60M and 3.05M -> 0.89M.
  - Client, `--fuse-read-spin-us 0`: stat 18.6k -> 17.8k; readdir 312k ->
    206k; ls 4.59M -> 4.44M. At the default 50 us spin the client numbers
    are dominated by poll/clock overhead and vary run to run: stat
    34.0k-34.8k -> 33.7k-34.3k, readdir 494k-549k -> 386k-423k.
  Server CPU time per readdir drops 530-557 -> 462-511 us; wall-clock
  latency is unchanged within noise. A new end-to-end leg lists a
  90000-entry directory with 200-byte names (many reply pages) and checks
  every name appears exactly once.
- Client: repeat directory listings are served from the kernel readdir
  cache. `cache_readdir` alone never hit, because the kernel drops a
  directory's cached listing on every open without `keep_cache`. Directory
  opens now set `keep_cache` while the cached listing is younger than
  `--attr-timeout`, timed from the start of the RPC that filled it. After
  that the kernel refills the listing. Changes made through the mount show
  up at once. Changes made on the server show up within `--attr-timeout`,
  even when they land in the same mtime tick as an earlier change: the
  kernel's own mtime-only revalidation misses that case and would keep a
  stale listing indefinitely. `--attr-timeout 0` or `--readdir-cache false`
  turns this off. FUSE requests per repeated listing of a 200-entry
  directory at default timeouts (20 listings, decoded from the client's
  `/dev/fuse` reads): 7.05 -> 3.30 (READDIR 3 -> 0.15, GETATTR 1 -> 0.10).
  For `ls -l` (scandir, plus lstat and a `security.selinux` getxattr per
  entry), 617.05 -> 613.30 per listing; the remainder is almost entirely
  kernel-issued getxattrs, which the client answers locally.
- Server: fewer syscalls per stat and per directory open. A stat of an
  entry directly under the export root is one `fstatat(AT_SYMLINK_NOFOLLOW)`
  on the export-root fd instead of `openat2(O_PATH)` + `fstat` + `close`.
  Deeper paths still resolve through `openat2(RESOLVE_BENEATH)`. Directory
  opens no longer add `O_NONBLOCK` and then restore blocking mode with
  `fcntl`, which `O_DIRECTORY` makes unnecessary. Server syscalls per
  operation (`strace -c`, `--attr-timeout 0 --entry-timeout 0
  --readdir-cache 0`): stat of a root-level file 27 -> 21, stat of
  `a/b/c/f` 81 -> 75, listing of a 2000-entry directory 57.1 -> 55.4.
  FUSE requests per operation are unchanged by this.

### Fixed
- FUSE restart, CT-027, and deferred-write fixtures now reap client/server
  processes and retry a transient `EBUSY` during unmount for up to 10 seconds.
  Persistent failures are reported instead of letting a passing test leave an
  abandoned mount behind or letting the next operation reuse a disconnected
  mount and fail with `ENOTCONN`.
- Handshake sends are now bounded by an absolute deadline (previously
  `SO_SNDTIMEO` was set once per syscall, so a dribbling peer could stretch
  the handshake send far beyond the intended bound).
- ReadBufferPool bucket table sorted ascending; the 8 MiB read tier was
  previously unreachable behind the 8.0625 MiB write tier, causing every
  read response to over-allocate ~64 KiB.
- `VBAURFS_METRICS_INTERVAL_SECONDS` values above 86400 are clamped,
  preventing a hot spin-loop dumping the metrics file.
- Handshake flags-mismatch now sends the same mismatch ACK as the
  version-mismatch path.
- `open_confined` counts `set_fd_blocking` failures in metrics instead of
  discarding them.
- Syncfs group-commit errno races fixed (per-ticket completion ring);
  `connect_tcp` preserves real poll errors; token comparison hardened
  (constant-time, length-capped allocation).
- Client: a request that outlives its `--request-deadline-ms` deadline no
  longer leaves a dangling direct-response sink registered. Previously, if
  the server recovered and replied after the caller's FUSE read buffer had
  been freed, the reader thread wrote the late payload into freed memory
  (heap corruption under ASan, silent corruption in release). The deadline
  path now detaches the sink under the request-state mutex and the reader
  claims the sink and fills it under that same mutex; verified live with an
  ASan late-response probe (pre-fix tree aborts with heap-use-after-free,
  fixed tree discards the late response and keeps the stream in sync).
- Client: attaching `strace`/ptrace (or any signal that restarts a blocked
  `/dev/fuse` read) no longer kills the mount with "error reading from
  /dev/fuse - Invalid argument". FUSE read workers allocated their receive
  buffers before INIT at libfuse's 256-page default, but INIT advertised
  `max_write` for the configured 512 pages; the kernel rejects a read whose
  buffer cannot hold `max_write` plus headers, so a restarted read on a
  pre-INIT buffer failed with EINVAL and ended the session. Buffers are now
  sized for the configured `--fuse-max-pages` before any worker starts.
  Measured iml39 -> iml310 (attach strace to a freshly mounted client, stat
  through it, detach): unfixed clients died in 5/6 runs (without the read
  spin) and 6/6 (spin 0); the fixed client survived 30/30 (10 each: spin 0
  and 50 on a fresh mount, spin 50 after warm-up).
- Server: the `std::atexit` metrics dump no longer runs after the metrics
  registry has been destroyed (function-local static destructors run before
  atexit handlers), which read freed registry state on every graceful exit
  with `VBAURFS_METRICS=1`.
- `tools/param-sweep.sh`: the 16/32 MiB OFAT levels for `--read-ahead-size`
  and `--write-coalesce-size` always failed client validation (both knobs
  are capped at 8 MiB); the sweep now stays within the accepted range
  instead of burning mount-retry windows on mount_failed rows.
- Client: the chunked-read EBADF reopen-retry no longer throws
  `std::system_error` (resource_deadlock) on every successful retry. The
  retry catch relocked `handle->mutex` before exiting, and the loop body
  below locked it again; the redundant acquisition is removed (review
  2026-11-05 PR-024).
- Client: the FUSE handshake now requests `FUSE_CAP_READDIR_PLUS` when the
  kernel offers it, so the already-wired `fuse_readdir_plus` callback is
  actually reachable; without the capability the kernel never sent
  `FUSE_READDIRPLUS` (review 2026-11-05 PR-027).
- Build: `make check CHECK_FUSE_REQUIRED=1` now fails if any FUSE leg
  prints its "skipped (FUSE unavailable)" marker (missing-python3 skips
  stay non-fatal), and CI's Full-check step now preflights `/dev/fuse`,
  `fusermount3`, and the kernel fuse filesystem before running it - CI can
  no longer pass green with zero FUSE coverage on a FUSE-less runner
  (review 2026-11-05 PR-001).
- Build: `vendored/libfuse/build/libfuse.a` now depends on the vendored
  `fmt/`, `moodycamel/`, and `scope_guard/` headers it reaches through
  `-Ivendored`, so editing one rebuilds the archive
  (review 2026-11-05 PR-002).
- Build: `tools/test-ct027-drain-efbig.sh` is wired into `make
  check-serial` (it existed but never ran in the standard gate sequence;
  skip-77 on FUSE-less hosts like the sibling legs)
  (review 2026-11-05 PR-003).
- Tools: `test-posix-compat.sh` preflight now also requires `/dev/fuse`
  (hosts that register the fuse filesystem type but have no device node
  previously hard-failed the whole suite instead of honoring skip-77)
  (review 2026-11-05 PR-011).
- Tools: `test-confined-paths.sh` gains syscall-layer escape legs (PR-187):
  a magic-link directory inside the export pointing at an outside
  directory, and a leaf symlink with an absolute outside target. These wire
  paths contain no `..`/NUL so only openat2 `RESOLVE_BENEATH |
  RESOLVE_NO_MAGICLINKS` can reject them; removing the flags makes the
  probe fail its escape assertions (verified both directions). A
  slashed confined path through the same resolver and a readlink fixture
  check guard against vacuous batteries.

### Changed
- Documentation: the server shutdown "KNOWN LIMITATION" comment now covers
  SyncFs group-commit waits; README notes that cross-mount attr/entry
  staleness is bounded by each mount's cache timeouts; the short-write
  semantics of the synchronous remote write path are documented at the
  loop; `docs/cleanroom-spec.md` census corrected (`test_opcode` 11 -> 10).

- Documentation: `docs/cleanroom-spec.md` opcode tables complete again -
  sec 4.8 number table lists `46 Lock`, `47 GetLock` (and the sentinel),
  and sec 4.9 gains their payload rows, verified byte-for-byte against the
  live wire formats (review 2026-11-05 PR-004).
- Documentation: the client CLI table sec 7.8 records
  `--read-only/--read-write` and `--eof-trust-timeout` and the server CLI
  table sec 9.7 records `--read-only/--read-write`
  (review 2026-11-05 PR-005).
- License: `vendored/libfuse/LICENSE-NOTES.md` now scopes the GPL-2.0
  notice `util/` programs (they were outside the LGPL blanket without any
  declared class); the vendored tree's default build no longer compiles
  them, and its default `make install` no longer installs the setuid-root
  `mergerfs-fusermount` helper - both remain explicit deployer actions
  (`make utils` / `make install-utils`), stated in the README too
  (review 2026-11-05 PR-012).

### Removed
- Server-side credential impersonation: forwarded uid/gid are decoded but
  ignored; all syscalls run as the server identity. This is the documented
  trusted-server model (see the security section of the README).
