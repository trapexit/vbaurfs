# vbaurfs Technical Overview

## Audience And Intent

This document is for a senior software engineer who wants to understand how `vbaurfs` is structured, what engineering tradeoffs it makes, and where the current design is strong or intentionally incomplete. For a lighter user-story tour see [`whitepaper.md`](whitepaper.md); for a byte-exact recreation specification of the wire protocol and defaults see [`cleanroom-spec.md`](cleanroom-spec.md).

`vbaurfs` is a Linux-only remote filesystem prototype with `sshfs`-like ergonomics but a much simpler transport and implementation model. The current codebase optimizes for:

- low-friction bring-up
- good single-mount performance on commodity Linux hosts
- clear end-to-end control of the wire protocol
- pragmatic concurrency improvements without overbuilding a full distributed storage stack

It is not trying to be a general-purpose network filesystem with full POSIX parity, protocol negotiation, auth, or cluster semantics yet.

## High-Level Shape

The default `BUILD=release` build writes the main binaries under `build/`:

- `build/vbaurfs-server`: exports a local directory over a custom TCP RPC protocol
- `build/vbaurfs-client`: mounts that export via FUSE using the vendored `libfuse` from `mergerfs`
- `build/tcp-throughput`: raw TCP upload/download baseline
- `build/microbench`: in-process protocol/serialization microbenchmarks
- `build/vbaurfs-tests`: unit-test executable used by `make test`

Non-default builds use `build/<BUILD>/`; for example, `make BUILD=native-release` writes the same artifact set under `build/native-release/`.

At a high level:

```text
application I/O
    |
    v
 Linux VFS
    |
    v
 FUSE callbacks in vbaurfs-client
    |
    v
 client-side request construction
    |
    v
 multiplexed TCP transport over pooled connections
    |
    v
 server-side scheduler + worker pool
    |
    v
 local filesystem syscalls under export root
```

The design is intentionally split into a small number of coarse components:

- protocol and transport primitives in `src/common.hpp` and `src/common.cpp`
- client connection multiplexing in `src/connection_pool.hpp` and `src/connection_pool.cpp`
- FUSE client implementation in `src/client.cpp`
- server state, RPC dispatch, and execution pipeline in `src/server.cpp`

## Code Map

### `src/common.hpp` and `src/common.cpp`

These files define the shared contract between client and server:

- wire header format
- opcode enum
- serialization helpers for primitive types and common payloads
- protocol constants such as max payload and read/write sizes
- endpoint parsing and path normalization helpers
- framing helpers for send/receive operations
- socket tuning helpers

Important protocol constants today:

- `kProtocolMagic = 0x56424155`
- `kHandshakeMagic = 0x56424148`
- `kProtocolVersion = 18`
- `kMaxPayloadSize = 16 MiB`
- `kMaxReadRequestSize = 8 MiB`
- `kMaxWriteSize = 8 MiB`

The protocol is explicit, binary, and endian-stable. Messages use a fixed-size header followed by a payload serialized with `BufferWriter` and parsed with `BufferReader`.

### `src/connection_pool.hpp` and `src/connection_pool.cpp`

This layer implements the client transport abstraction. Its key job is to hide TCP connection management from the FUSE-facing filesystem layer while allowing multiple outstanding requests per socket.

Core responsibilities:

- maintain a pool of live TCP connections
- choose a connection with the lowest observed in-flight load
- create new connections on demand up to a configured maximum
- close idle extra connections after a configurable timeout while preserving the configured minimum
- assign requests to a `ClientConnection`
- track pending requests by `request_id`
- match asynchronous responses back to their callers
- fail all outstanding work if a transport breaks

Each `ClientConnection` owns:

- a socket fd
- a reader thread (response demux) and a sender thread (batched writes); when nothing is queued or being written, a request with a payload suffix of at most 64 KiB is written directly by the calling thread instead of waking the sender, with a non-blocking scatter/gather send whose unsent remainder (if the socket buffer is full) is copied into an owned sender tail, so a full socket buffer never blocks the direct send. A non-empty suffix additionally requires `_in_flight == 1`, so it is the only outstanding request on that connection; zero-payload requests retain the original direct path. Other suffix sends stay on that connection's sender. Each queued request with a separate suffix is sent as a standalone scatter/gather send; other requests can be batched. This also bounds caller-side copying
- a `_pending` vector of (request ID, request state) pairs
- an atomic in-flight counter
- synchronization around writes and pending state

The key optimization here is that one connection is no longer equivalent to one blocking RPC stream. A single socket can carry multiple in-flight operations, and the pool scales out only when needed.

### `src/client.cpp`

This is the FUSE-facing side of the system. It translates high-level filesystem operations into RPCs against `RemoteFilesystem`.

The major design choices are:

- regular files are opened once and represented by persistent remote handles
- directory opens allocate remote handles so the client can set FUSE `cache_readdir` and use handle-based directory reads, with path-based fallbacks for unsupported server operations
- most metadata operations remain path-based today
- FUSE kernel attr, entry, and readdir caches are the first metadata cache layer; an optional client-side per-UID/GID metadata L2 can absorb immediate follow-up lookups after kernel cache misses
- reads use per-handle buffering and adaptive prefetch
- non-append writes use ordered asynchronous writeback and contiguous write coalescing

The client also now supports CLI11-based config files and environment-variable overrides so mounts can be launched from reusable presets instead of long command lines.

### `src/server.cpp`

This file contains almost all server-side runtime behavior:

- exported filesystem state and handle table
- per-op syscall implementations
- request classification and scheduling
- configurable worker pool implementation, with the default capped to avoid excessive scheduler overhead on high-core hosts
- per-session response queues and dedicated sender thread
- top-level accept loop and client session lifecycle

The server keeps the syscall layer intentionally direct. RPC handlers are thin and mostly perform:

1. payload decode
2. path resolution or handle lookup
3. local syscall
4. payload encode

That keeps latency predictable and makes it easy to reason about behavior during profiling.

## Protocol Model

The wire protocol is a custom RPC framing over TCP. Each connection starts
with a fixed client handshake containing the handshake magic, protocol
version, a client-instance ID used to scope remote handles across pooled
connections, and the shared-secret auth token length/payload. The server
requires that token unless `--insecure-no-auth` is explicitly set. The server
then replies with an 8-byte handshake acknowledgement (`[magic][version]
[status]`); the client reads it before issuing any RPC, so a version mismatch
or auth rejection is reported as a clean connect-time error instead of an
opaque later transport break. (A rejected connection where the server sends no
ack is observed by the client as an immediate EOF during the handshake.)

Each message header contains:

- protocol magic
- protocol version
- opcode
- request ID
- status
- payload size
- forwarded UID/GID credentials (the client records the caller's identity,
  but the server ignores them and runs every request as its own identity)

Request IDs are the core enabler for multiplexing. The client allocates unique IDs from an atomic counter. The server copies the ID back in the response. The client connection reader thread then uses the ID to find the waiting request state and complete it.

This yields three useful properties:

- operations are no longer serialized behind one request per socket
- responses can arrive in a different order than requests were sent
- the client can saturate a connection before growing the pool

The protocol is intentionally narrow and Linux-biased. It includes `statx`, `fallocate`, `copy_file_range`, xattrs, and handle-based variants for several operations. That is a deliberate choice: the target is Linux-to-Linux pragmatism, not portability.

## Filesystem Semantics

### Export Root And Path Safety

The server exports exactly one local directory. Client paths are first normalized (NUL bytes and `..` components are rejected in `normalize_remote_path_into`), and then resolved under the export root with `openat2(2)` using `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`. The kernel enforces confinement: a resolution that would escape the export root - through `..`, an absolute path, or a symlink at *any* component, including intermediate directories - fails at the syscall rather than relying only on lexical normalization or leaf-only `O_NOFOLLOW`. `openat2` support is required at startup.

This is not a full security boundary because the shared secret is only a cleartext connection gate, but the export-root confinement itself is kernel-enforced and holds even against a malicious token holder.

### Handle-Based Versus Path-Based Operations

The current design is mixed-mode.

Handle-based today:

- regular file open, create, release
- file reads and writes after open
- `fgetattr`, `ftruncate`, `fchmod`, `fchown`, `futimens`
- `fsync`, `fallocate`, `copy_file_range`
- `statx` on an already-open handle
- directory handle lifetime for `fsyncdir` and handle-backed directory operations

Still path-based today:

- `getattr`
- ordinary one-shot directory listings
- most namespace operations such as `rename`, `mkdir`, `unlink`, `rmdir`, `symlink`, `link`
- xattr operations

In practice, some of those path-based metadata lookups can now hit the client memoization layer first, so they do not always imply a new round trip even though the authoritative operation is still path-based.

The handle-based direction is important because it reduces repeated pathname resolution on the server and gives better semantics around open-file state. The current implementation pushes handle-based behavior first where it matters most for data path performance.

## Client Architecture

### RemoteFilesystem

`RemoteFilesystem` is the client-side facade that exposes operations in filesystem terms instead of transport terms. It is what the FUSE callbacks call.

The class owns the connection pool and a request ID generator. Most operations reduce to:

1. serialize request payload
2. send via `request()` or `request_async()`
3. parse the response

### Per-Handle State

Each open remote file maps to a `RemoteHandle`. This structure is central to client-side performance because it stores transient per-open-file state:

- remote file handle ID
- read buffer and current read window offset
- queued asynchronous read prefetches
- sequential-read confidence state
- write coalescing buffer
- bounded queue of ordered in-flight async writes

Buffering is intentionally per handle, not global: there is no shared page cache or deduplication across handles. Client-local writes do invalidate compatible read buffers on other opens of the same inode. The one-way `read_path_started` latch lets alias invalidation skip handles that have never read or cached file data. This is not a distributed coherence protocol between independent client mounts.

### Metadata Caching

The client asks the kernel to do the primary metadata caching:

- `--attr-timeout` controls the FUSE attr cache for `getattr` and `statx` replies
- `--entry-timeout` controls the FUSE entry cache for directory-entry replies
- `--readdir-cache true` sets `cache_readdir` on directory opens so the kernel can cache names returned by `readdir`, and sets `keep_cache` while the cached listing is younger than `--attr-timeout` (timed from the start of the RPC that filled it). The kernel otherwise drops the cached listing on every open, and its own revalidation compares only directory mtime, which misses remote changes landing in the same timestamp tick. The time bound limits remote staleness to the attr timeout.
- the mount still enables `auto_cache`, which applies to non-direct-I/O file handles when `--no-direct-read` or other cache-preserving modes are used
- `READDIRPLUS` records are linked to FUSE nodes when delivered, as if each name had been looked up, so the kernel caches every listed entry with its attributes for `--entry-timeout`/`--attr-timeout` (shortened by the listing's age) and a `stat` of each entry as the listing arrives (`ls -l`, `rsync`) needs no `LOOKUP` RPC. A listing buffer filled before a change made through the mount is delivered unlinked instead, so it cannot reinstate older attributes. Tools that read every name before their first `stat` still pay one `LOOKUP` for the names the kernel listed without attributes.

The optional vbaurfs-owned path-attribute memoization layer sits behind those kernel caches and is disabled by default (`--metadata-cache-timeout 0`).

Its job is narrow:

- capture `struct stat` data returned by `getattr`
- capture child metadata learned during `readdir_plus`
- satisfy immediate follow-up path lookups like `getattr` and `access` without another RPC when the same UID/GID asks again after the request already missed the kernel FUSE cache

It is intentionally conservative:

- entries are keyed by forwarded UID/GID so one user's successful lookup is not reused for another
- the cache lifetime is controlled separately by `--metadata-cache-timeout` so FUSE-only metadata caching can be benchmarked independently
- local mutating operations invalidate affected paths aggressively rather than trying to maintain exact metadata deltas in place

This keeps the implementation small while covering a common lookup-heavy pattern: userspace walks that still issue non-plus metadata probes immediately after a plus-capable directory listing.

### Read Path

Sequential reads are optimized with an adaptive prefetch pipeline:

- reads happen against remote file handles rather than reopening by path
- the client keeps a read buffer for the current window
- when access looks sequential, it increases prefetch depth up to a small cap
- future windows are requested asynchronously with `request_async()`
- if the next read lands exactly on a prefetched window, the client consumes that already-in-flight result

Current defaults:

- `--read-ahead-size 0` selects automatic read-ahead: after sequential detection, each refill uses the callback size clamped to 512 KiB..1 MiB
- an explicit positive `--read-ahead-size` selects a fixed read-ahead quantum up to 8 MiB; automatic prefetch submissions for different callback sizes can have different sizes
- maximum prefetch depth is 2 windows

The read-ahead size and depth are runtime-tunable with `--read-ahead-size` and `--read-prefetch-depth`, so sequential scan, high-latency, and memory-constrained workloads can adjust the amount of queued read I/O without rebuilding.

This favors simple streaming and bulk scan workloads. It is less effective for random I/O, but the heuristics deliberately fall back toward depth 1 when sequential confidence drops.

For workloads where the client-side copy itself is the bottleneck, `--direct-read` changes the miss path to receive each `ReadFH` response directly into FUSE's read buffer through `ConnectionPool::request_into()`. Direct read invalidates the per-handle read buffer and prefetch queue. When FUSE `direct_io` is selected it also keeps the kernel from splitting reads through the page-cache readahead path. On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP`, the default suppresses only FOPEN_DIRECT_IO on readable handles so mmap and ELF execution work while direct network receives continue; explicit `--direct-read` retains the old-kernel mmap/ENODEV limitation. The client enables direct-read by default, enables `FUSE_CAP_MAX_PAGES`, sets mergerfs/libfuse's `max_pages` to 512 pages by default, and passes `max_read` equal to the configured `--fuse-max-pages` payload. On normal 4 KiB-page systems the default gives a 2 MiB read payload and a 2 MiB + 1 page receive message buffer in the vendored mergerfs/libfuse code. Use `--no-direct-read` when a workload benefits more from kernel caching or buffered prefetching.

Direct-read callbacks above 512 KiB split into independent 512 KiB requests with at most four outstanding. All issued requests are drained before results are retired in offset order; short/error handling and cache-generation retries therefore remain ordered rather than completion-order dependent.

Protocol 13 adds `OpenReadFH` for eligible read-only regular-file opens. The
server returns the retained descriptor and up to 4 KiB read from offset zero
in one reply. The client consumes that buffer for the original first read,
including the zero-byte EOF case, and performs ordinary `ReadFH` requests for
the remainder. A non-regular file still returns its normal retained handle
with an auxiliary-unavailable marker. Open-time data errors close the new
handle and are returned through the original open/read-selection error path;
a peer that does not recognize the opcode is rejected rather than silently
falling back to another protocol.

Protocol 14 returns the actual post-change `struct stat` from successful
`Chmod` and `FChmod` responses. For a mode-only FUSE setattr, the client
uses that response for the required attribute refresh instead of issuing
another `GetAttr`/`FGetAttr` RPC. If the same setattr also changes ownership,
size, or timestamps, the later mutation supersedes the chmod response and the
ordinary authoritative attribute lookup remains mandatory. Server-side
privilege scrubbing and client cache invalidation are unchanged.

Protocol 15 returns the created entry's actual `struct stat` in a successful
`Create` response. The server reuses the attributes already collected during
creation; the client supplies them to libfuse's mandatory create-entry result
instead of issuing a second `FGetAttr` request for the same descriptor. The
created handle, ownership, cache invalidation, and mutation semantics are
unchanged.

Protocol 16 adds a positional cached-writeback marker, `kWriteCachePositional`
(`WriteFH` `tx_flags=8`). It must appear alone with zero `append_tx_id` and
`logical_size`, and both the client and server require protocol 16 through the
exact-version handshake. Marked writes are positional at the supplied offset on
the same inode, not EOF append transactions.

Protocol 17 appends the backend `st_dev` to every stat record
(`kStatWireSize` 96). The vendored FUSE layer keys regular files by backend
`(st_dev, st_ino)`: every discovered name of one backing inode binds to one
nodeid, so the kernel keeps one page cache for all hardlinked names and a
reader through one name observes writes through another. A bound name that
is replaced out of band is detached rather than re-keyed, and path
operations on a shared node verify the canonical path's identity, falling
back to a still-valid alias.

Protocol 18 adds `kWriteSync` (16) and the optional `kWriteSyncData` (32)
bit. They let an ordinary transactionless positioned `WriteFH` request
`fsync` or `fdatasync` after a complete write. Append transactions and
combinations with `kWriteCachePositional` are rejected. The client folds
only an eligible final buffered chunk with no writes in flight and never
replays a transport-ambiguous sync write.

Negotiated kernel writeback remains separate from ordinary per-append direct
writes. When writeback is active, every writable `O_APPEND` open uses direct
I/O so its ordinary callbacks still perform synchronous server-side append
transactions; independent mounts cannot choose independent cached EOFs. Only a
kernel cached writepage dispatched through an append handle uses the marked
positional path. On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP`, these direct
append handles retain the mmap/ENODEV limitation, and because such kernels do
not drop cached pages on direct writes, a reader that already cached the
partial last page may read zeros there after a same-page append. Without negotiated writeback on those kernels, readable handles that use
the page cache trigger a coherent mount-wide default: write-only handles
remain page-cached rather than direct so cached readers and writers stay
coherent and mmap remains available. Explicit `--fast-write-only` overrides
this default, retains direct write-only handles, and accepts stale or
zero-filled cached reads. There is no per-inode open-mode selector or extra
identity RPC for this policy. The `O_APPEND` flag is still an open-time
snapshot, so a later flag-only `F_SETFL` change does not reconfigure this
behavior.

### Write Path

The write side uses contiguous-write coalescing and ordered async writeback for non-append writes.

Behaviorally:

- small adjacent writes are accumulated in a per-handle buffer
- sequential streams coalesce up to 1 MiB by default (`kClientWriteCoalesceSize`; at most `kMaxWriteSize`) before issuing a `WriteFH`
- non-append buffered writes are pushed asynchronously with `WriteFH`, up to 128 in flight per handle by default; `--write-max-in-flight-bytes` (default 16 MiB) bounds outstanding positioned-write payload, with one request always admitted. Set it to 0 for count-only limiting
- a coalesced non-append payload can also occupy a free asynchronous window slot instead of forcing a drain merely because it arrived as one aggregated payload; the existing range-overlap, visibility, append, and error-delivery rules still apply
- a non-append `write()` returns once its data is buffered or in flight; it waits if the window is full or its byte range overlaps an outstanding write, and then retires the necessary predecessor
- opens with `O_SYNC` or `O_DSYNC` drain the handle's pending writes and await their RPC responses before the synchronous write returns; this is not a claim that every buffered write performed an explicit `fsync()`
- append-mode writes are kept synchronous and drained before `write()` returns
- any other operation that can observe file data or attributes first settles pending writes so it sees every `write()` that already returned: path operations (stats, opens, truncates, directory ops) settle every open handle, while reads and other operations on an open file handle settle only handles of the same backend inode, so a busy writer does not stall reads of unrelated files
- a failure of an asynchronous write that the writer had already returned from is latched on the handle and reported by its next `write()`, `fsync()`, or `close()`; it is never dropped and never reported to an unrelated reader

The coalesce size, request-count cap, and optional byte budget are runtime-tunable with `--write-coalesce-size`, `--write-max-in-flight`, and `--write-max-in-flight-bytes`. Measured cross-host (iml39 -> iml310, 25GbE), a single 4 GiB writer reaches 2.35-2.84 GB/s until `close()` returns (data in the server page cache), against 0.88-1.21 GB/s when every `write()` drained its window. Those figures used direct write-only handles. On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP` (before Linux 6.6) the coherent default writes through the page cache instead; a 2026-11-27 iml310 -> iml39 single 4 GiB writer measured 1356 MiB/s versus 2303 MiB/s for the direct path. `--fast-write-only` restores direct write-only handles on those kernels ([evidence](benchmark-results/2026-11-26/hardlink-coherence/README.md#cost-of-not-mixing-modes-on-older-kernels)).

The 2 MiB tail profile is a workload measurement, not a change to the global coalescing default. QD32 write profiling uses `--write-max-in-flight 32` and `--fuse-read-threads 4`, allowing 32 asynchronous RPCs per handle and four FUSE readers; these are write-specific profile settings, not global defaults, which remain 128 RPCs and eight readers.

The pipeline preserves contiguous admission as its simple fast path, but no longer requires it. With a free window slot, a positioned non-contiguous write may start asynchronously when its complete byte range has no overlap with any outstanding write. An overlapping predecessor still forces retirement in RPC order; append writes remain outside this mechanism. Alias read buffers are invalidated only after this handle's buffered and in-flight writes have drained, including the stale-handle retry path. Before a further deferred range is admitted, the client compares its complete byte range against every outstanding write and retires a needed predecessor if they overlap. This includes an older range that was buffered but had not itself started an RPC; the ordering guard uses ordered-start differences so valid ranges near the offset limit cannot overflow an interval-end calculation.

### FUSE Integration

The client mounts via the vendored high-level `libfuse` API from `mergerfs`. The FUSE callbacks are intentionally direct wrappers around `RemoteFilesystem` methods.

The current FUSE mount arguments include:

- `default_permissions`
- `use_ino`
- `auto_cache`
- `fsname=vbaurfs`
- `max_read=<configured fuse_max_pages payload>`

`default_permissions` is part of the client-side behavior, not a server security boundary: the client kernel performs DAC checks before the FUSE callback sends an RPC, while the server performs export-root operations with the server process privileges. The shared-secret token is the normal gate for direct protocol access, so every token holder must be trusted.

The client now defaults entry and attr timeouts to one second in getattr/statx paths, sets `cache_readdir` for directory opens, mounts with `auto_cache`, requests kernel writeback cache support when available, and advertises the configured FUSE request payload limit with `max_read`. These defaults trim repeat metadata round trips for common shell, build, and source-tree workloads while keeping staleness bounded. Mounts that need fully uncached metadata can still set either timeout to zero explicitly, disable `--readdir-cache`, and pass `--no-kernel-writeback-cache`. Trusted single-writer mounts can also opt into `--no-direct-read --keep-cache`, which lets the kernel retain warmed file data across close/open cycles. FUSE max pages, background request pressure, congestion threshold, and vendored libfuse thread counts are all runtime-tunable. The vbaurfs client-side metadata L2 is configured separately with `--metadata-cache-timeout` and defaults off.

At init the client also requests `FUSE_CAP_ASYNC_DIO` when the kernel offers it. A large direct-I/O `read()`/`write()` is then sent as all of its `max_pages`-sized FUSE requests at once instead of one at a time, and the syscall still waits for every chunk, so application-visible semantics are unchanged. In the vendored libfuse, `fuse_lib_read` takes its page-aligned reply buffer from a per-thread cache (`msgbuf_alloc_page_aligned_local`) instead of the shared buffer pool. Each read worker reuses the same cache-warm, node-local pages for its replies. Buffers no longer bounce between CPUs, which had doubled the cost of copying each reply when several read threads were running.

The client runs 8 FUSE reader threads, and the kernel hands each new request to whichever reader has been sleeping longest. For a synchronous stream (one `dd` with 128 KiB or 1 MiB blocks, a metadata walk) that means every request woke a cold thread on another core, and that wakeup, not the network, set the pace: 128 KiB reads ran at half the speed of a single-reader mount. After finishing a request, each reader therefore polls its `/dev/fuse` fd for up to `--fuse-read-spin-us` (default 50 us) before going back to sleep, so the thread that just replied picks up the next request of the stream itself. An idle mount pays nothing (readers only spin right after a request), concurrent streams still spread across all readers, and `--fuse-read-spin-us 0` restores the previous behavior.

## Transport And Connection Management

The transport layer is simple TCP, but it has been optimized in pragmatic ways.

### Why TCP Instead Of A Higher-Level Transport

The project explicitly avoids introducing gRPC, HTTP, or ZeroMQ at this stage. The goals are:

- low framing overhead
- predictable behavior under profiling
- full control over batching and socket usage
- minimal dependency surface

### Socket Usage

TCP sockets are tuned in shared transport helpers. The implementation enables `TCP_NODELAY` and uses larger socket buffers to reduce avoidable latency and improve throughput. Client and server `--tcp-send-buffer`/`--tcp-recv-buffer` options default to 4 MiB and can be set to `0` to leave socket buffer sizing entirely to the OS.

### Connection Pool Behavior

The client pool is configured by minimum and maximum connection counts. On startup it warms the pool to 16 connections by default; an explicitly smaller maximum reduces the unset minimum to that maximum. An explicit minimum greater than the maximum remains invalid. At runtime it:

- prunes broken connections
- prunes idle extra connections above the configured minimum after the idle timeout
- returns an idle connection immediately if one exists
- otherwise picks the least-loaded existing connection
- opens a new connection if below the configured maximum and there is enough demand

This is a pragmatic middle ground between one-socket simplicity and a heavyweight adaptive transport stack.

## Server Architecture

### ServerState

`ServerState` is the server-side facade over the exported directory and the open-handle table.

It owns:

- canonical export root
- next server-side handle ID
- a sharded handle table (16 shards, each a `std::shared_mutex` + hash map,
  keyed by a Fibonacci hash of the handle)

Each handle entry tracks:

- local fd
- open flags
- active operation count
- closing state
- per-handle mutex and condition variable

The active-op and closing bookkeeping prevents file descriptors from being closed while an operation is still using them.

### Request Scheduling

Earlier versions used a thread-per-request model. The current server replaces that with a bounded, **sharded** worker pool (`RequestExecutor`): `max(4, workers/8)` shards, each with its own worker threads and its own bounded FIFO work queue, with sessions hash-routed to one shard.

Requests are classified into three classes used for *admission control* (not a
priority dequeue):

- `Latency`: metadata and short control-path operations such as `Hello`, `GetAttr`, `Open`, `Release`, `FGetAttr`, `StatX`
- `Normal`: everything not explicitly latency-sensitive or bulk
- `Bulk`: read/write heavy operations such as `Read`, `ReadDir`, `Write`, `ReadFH`, `WriteFH`, `CopyFileRange`

Admitted requests are appended to their shard's bounded FIFO work queue, which
that shard's workers drain in batches. Classification does not reorder dequeue;
instead it gates admission:

- bounded total queue depth for global backpressure
- bounded per-session queue depth so a single client cannot dominate memory
- a bulk-reservation cap (`Bulk` work is refused above a fraction of total
  depth) so a bulk burst always leaves room for latency/normal work to be
  admitted ahead of further bulk work

The current worker cap defaults to `min(16, max(4, 2 * hardware_concurrency))`, and the queue depth defaults to `worker_count * 64`. The cap was lowered from 32 to 16 after a 2026-10-21 cross-host sweep measured the resolved-32 pool trailing the 16-worker pool by +32.3% single-client sequential-write on a 256-core host while 8, 16 and 32 ran indistinguishable under 4-client load and 8-vs-16 head-to-head was noise; hosts with 8 CPUs or fewer resolve identically to before.

The effect is to protect metadata/latency work from being *starved of queue
space* by bulk I/O, while still letting bulk I/O fill the machine. It is
capacity reservation rather than strict priority scheduling.

### Response Path

Each client session has worker activity tracking, a bounded response queue,
and a dedicated sender thread. A shared sending claim protects the socket from
concurrent worker and sender writes.

A completed response with a payload of at most 64 KiB can bypass the response
queue when it is empty, no partial-response tail is pending, and the sending
claim is uncontended. The request worker writes the normal frame with one
nonblocking vectored send; a complete write needs no queue wakeup. The
per-session serialization is therefore retained without making every small
reply pass through the eventfd dispatcher.

If that send is partial, the worker stores the remaining frame bytes in a
dedicated tail and the sender drains it before dequeuing another response.
Zero-progress sends and contended or larger responses use the ordinary bounded
queue unchanged. The sender continues to batch queued replies with vectored
writes through `send_messages()`.

Worker activity reaches zero only after every response has been directly sent
(including storing any partial tail), queued, or intentionally dropped during
session close. Before joining the sender, `serve_client` waits for the workers;
the sender then drains queued responses and a saved partial tail in the same
stored order, before the socket is closed.

This preserves the existing wire format and backpressure while avoiding an
eventfd round trip and sender wake for eligible small replies. Batched sending
remains important for parallel and larger responses. Queue capacity, batch
message count, and batch payload target remain runtime-tunable.

## Observability And Benchmarking

Runtime metrics are intentionally opt-in so the default hot path stays as close as possible to the production behavior. Set `VBAURFS_METRICS=1` on the client or server to enable cumulative counters and summaries. Metric names are registered once into sharded storage so enabled metrics avoid repeated string allocation and one global update lock. Snapshots are written to stderr by default, or appended to `VBAURFS_METRICS_FILE` when it is set. Long-running processes can also set `VBAURFS_METRICS_INTERVAL_SECONDS` to emit periodic snapshots before shutdown.

The main metric surfaces are:

- client FUSE callback latency, mounted read/write byte counts, read/write method latency, read-before-write flush time, client copy-to/from-FUSE-buffer time, direct-read request/response counts, RPC latency, request/response byte counts, read-buffer reuse, prefetch issue/hit/miss/wait behavior, writeback/coalescing pressure, and metadata-cache hit/miss/eviction
- transport connection selection, pool size, acquire wait time, per-request latency, pending request depth, payload sizes, and connection failure propagation
- server dispatch latency/status by opcode, read/write request and completion byte counts, syscall latency by operation, path read-cache behavior, scheduler queue depth/backpressure/class service, worker activity, response queue wait time, response batch size, response send timing, direct initial-send and saved-tail counts/timing, and read-buffer pool hits/allocations/releases/drops

Use `tools/benchmark.sh` to pair those metrics with repeatable filesystem workloads. The script expects an already-mounted `vbaurfs` path and can optionally run the same workloads against a local baseline directory:

```sh
tools/benchmark.sh --mount /mnt/vbaurfs --local /srv/share --output build/benchmarks/latest
```

The benchmark output is a CSV of workload durations plus throughput/count fields. Metadata/count workloads use `bytes=0` and should be compared with `items` and `items_per_second`. Failed or skipped rows keep their row, set rate fields to `-1`, put `failed` or `skipped` in `status`, and explain the non-ok result in `reason`. The intended workflow is to compare local-vs-remote results, inspect the matching metrics snapshots, then choose targeted optimizations only where the data points to a bottleneck.

The client also has a synthetic RPC benchmark mode that skips FUSE and server filesystem syscalls while still using the vbaurfs connection pool, framing, scheduler, response path, and request/response code:

```sh
./build/vbaurfs-client --server 127.0.0.1:9900 --auth-token-file ./vbaurfs.token --benchmark upload --benchmark-mib 256
./build/vbaurfs-client --server 127.0.0.1:9900 --auth-token-file ./vbaurfs.token --benchmark download --benchmark-mib 256
```

Use this together with `build/tcp-throughput` to separate raw TCP capacity from vbaurfs protocol/runtime overhead and mounted filesystem overhead. `build/microbench` covers lower-level serialization and framing hot paths and exits non-zero if any sub-benchmark records `status=failed`. The examples assume default release binaries; for `BUILD=native-release`, use `build/native-release/...` or set `BUILD=native-release`/`VBAURFS_BUILD_DIR` when invoking benchmark helpers. The raw TCP client transfer size can be given as either `--bytes BYTES` or `--mib MIB`; `--mib` is convenient for matching MiB-based benchmark sizes.

## Request Lifecycle

The following flow is representative for a handle-based read.

```text
1. Application issues read() on mounted filesystem
2. FUSE calls client read callback
3. client.cpp maps fh -> RemoteHandle
4. RemoteFilesystem::read_fh decides whether direct-read mode or the buffered read path should serve the request
5. In the buffered path, it checks the read buffer, then either consumes a prefetched ReadFH or issues a new ReadFH RPC
6. ConnectionPool assigns the request to a live ClientConnection
7. ClientConnection sends request with unique request_id
8. Server accept loop receives frame and submits it to RequestExecutor
9. Worker thread dispatches Opcode::ReadFH to ServerState::read_handle
10. Server does pread() on the fd for that server-side handle
11. Response is queued on the session sender path
12. Sender thread batches and writev()s the reply
13. Client reader thread receives the response and matches on request_id
14. Waiting request state is completed; direct-read responses land in the FUSE buffer, while buffered responses land in the per-handle read buffer
15. Client may queue next sequential prefetch window
```

That lifecycle is a good example of the project's philosophy: keep the path explicit, reduce avoidable serialization points, and use narrow local optimizations rather than broad abstraction layers.

## Build And Runtime Dependencies

Build system:

- plain `make`
- C++17
- GCC-compatible flags

Vendored dependencies:

- `CLI11.hpp` for command-line parsing and config-file support
- `libfuse` from `mergerfs`

Platform assumptions:

- Linux only
- FUSE available
- Linux syscalls such as `statx`, `copy_file_range`, `syncfs`, and extended attributes available where used

The codebase intentionally avoids introducing a package manager or a more elaborate build orchestrator at this stage.

## Ease Of Use Improvements

The project has recently added some operational ergonomics without changing the protocol:

- CLI parsing moved to CLI11
- both binaries support `--config` files
- both binaries support `--dump-config` to emit a reusable resolved preset; raw
  `auth-token` values are cleared, while `auth-token-file` paths remain visible
- both binaries support `--auth-token-file` for `0600` shared-secret files instead of passing tokens in argv
- major options can also be supplied through environment variables

That means the system is moving toward "save a preset and launch" workflows instead of ad hoc shell history, while still remaining transparent and scriptable.

## Current Strengths

- Small and understandable codebase
- Full control over transport and wire format
- Good performance-oriented improvements without large dependency cost
- Sensible handle-based optimization on the hot data path
- Clear server-side backpressure story through bounded queues
- Separation between request execution and response sending

## Known Limitations And Tradeoffs

- No strong authentication or encryption; the required auth token is a cleartext shared-secret connection gate, and anyone with the token is trusted to issue direct protocol requests
- No service discovery or control plane
- No shared userspace per-handle read buffer and no cache coherence protocol between independent mounts; same-mount hardlink aliases use backend inode identity and matching client read-buffer invalidation
- Most metadata paths still resolve by pathname instead of handle
- The optional vbaurfs client-side metadata L2 cache defaults to disabled
- Directory entries are fetched from the server in bounded protocol pages, but
  the vendored FUSE layer still materializes one client-side listing buffer per
  open directory. The client caps that buffer at 1 GiB and returns `EOVERFLOW`
  beyond that instead of growing without bound.
- The server still uses a thread per connected session for receive and send paths; it is not yet an `epoll` or `io_uring` reactor
- `renameat2` flags work (protocol v11) except `RENAME_WHITEOUT`, which is rejected with EINVAL; server-side `O_TMPFILE` and POSIX ACL negotiation remain deferred
- Linux-specific behavior is a feature of the current design, but it reduces portability

These are not accidental gaps. Most are deferred explicitly to keep the prototype compact and to focus on performance and operational simplicity first.

## Extension Opportunities

The most natural next investments are:

- metrics-driven tuning: prefetch depth, async writeback behavior, metadata-cache sizing, queue weights, RTT, sender batch sizes
- more handle-based metadata operations where they materially reduce path resolution
- a small control plane for discovery, auth, and mount presets
- buffer pooling or slab allocation to reduce hot-path memory churn
- eventual server-side reactor model if connection count becomes a scaling bottleneck

## Recommended Mental Model

The right way to think about `vbaurfs` today is:

- not a production-hardened network filesystem
- not a distributed storage system
- not a cache-coherent client/server FS with deep consistency machinery
- a focused, Linux-native remote filesystem prototype with a custom RPC path and carefully chosen concurrency optimizations

If you are onboarding to the code, start with these files in order:

1. `README.md`
2. `src/common.hpp`
3. `src/connection_pool.cpp`
4. `src/client.cpp`
5. `src/server.cpp`

That reading order mirrors the actual architecture: protocol first, transport second, then the two runtime endpoints.
