# vbaurfs - Cleanroom Recreation Specification

This document is an implementation-oriented guide to `vbaurfs`. It describes
its wire protocol, client and server runtime models, RPC layouts, tunables,
concurrency and memory-safety invariants, and build/test/benchmark tooling.

The source is authoritative where this document and the implementation
disagree. This guide is not a substitute for the test suite or a formal
conformance specification. Protocol-version literals in labeled examples are
historical snapshots, not current protocol identifiers.

---

## 1. Overview

`vbaurfs` is a Linux-only remote filesystem: a **server** (`vbaurfs-server`)
exports one local directory over a custom binary TCP RPC protocol, and a
**client** (`vbaurfs-client`) mounts that export locally through FUSE. It
targets `sshfs`-like ergonomics ("start a server here, mount it there") with a
simpler transport, a client-side multiplexing connection pool, handle-based
data operations, adaptive read-ahead, and asynchronous write-back.

Design priorities, in order: low-friction bring-up, good single-mount
performance on commodity Linux, full control over the wire format, and
pragmatic concurrency. It does **not** attempt full POSIX parity, encryption,
service discovery, or cluster semantics.

The end-to-end dataflow:

```text
application I/O
    |
    v
Linux VFS
    |
    v
FUSE callbacks in vbaurfs-client            (fuse_operations -> RemoteFilesystem)
    |
    v
client-side request construction            (per-handle read/write buffering)
    |
    v
multiplexed TCP transport                   (pooled connections, request ids)
    |
    v
server-side scheduler + worker pool         (sharded, admission-controlled)
    |
    v
local filesystem syscalls under export root (openat2-confined)
```

A representative handle-based read lifecycle: FUSE calls the client `read`
callback -> the client resolves `fh` to a `RemoteHandle` -> the read is served
from the per-handle buffer, a consumed prefetch window, or a fresh `ReadFH`
RPC -> the pool assigns the request to a `ClientConnection`, which sends it
with a fresh request id -> the server's receive loop batches the frame into a
shard's work queue -> a worker dispatches `Opcode::ReadFH` to
`ServerState::read_handle`, which `pread`s the fd behind the handle -> the
response is queued on the session's dedicated sender thread, batched, and
`writev`d -> the client reader thread matches the response to the request id
and completes the waiter (direct-read responses land straight in the FUSE
output buffer) -> the client may queue the next sequential prefetch window.

Non-negotiable platform assumptions:

- Linux with a kernel providing `openat2(2)` (`RESOLVE_BENEATH`,
  `RESOLVE_NO_MAGICLINKS`), `statx(2)`, `copy_file_range(2)`, `syncfs(2)`,
  `fallocate(2)`, extended attributes, and `eventfd(2)`.
- FUSE available; the client links a vendored high-level `libfuse` fork from
  `mergerfs` (not system libfuse2/libfuse3).
- C++17, GCC-compatible toolchain.

License: GPL-3.0-only (`LICENSE`); files under src/ carry GPL-3.0-only headers (tests/ and tools/ are unnoted first-party files).

---

## 2. Repository Layout

```
Makefile                     plain-make build (no CMake/autotools)
README.md                    user-facing docs
LICENSE                      GPL-3.0-only license
docs/technical-overview.md   senior-engineer architecture prose
docs/cleanroom-spec.md       this document
src/
  common.hpp / common.cpp    shared wire protocol + transport primitives
  raw_buffer.hpp             RawByteBuffer (zero-init-skipping byte buffer)
  connection_pool.hpp/.cpp   client transport: multiplexed connection pool
  metrics.hpp / metrics.cpp  opt-in observability
  open_mode_registry.hpp     backend inode identity + write-only flag helpers (client)
  client.cpp                 FUSE client + RemoteFilesystem facade + main
  server.cpp                 server state, RPC dispatch, scheduler + main
tests/
  test_main.{hpp,cpp}        tiny hand-rolled test harness
  test_common.cpp            wire/serialization contract
  test_raw_buffer.cpp        RawByteBuffer semantics
  test_opcode.cpp            opcode enum + name table
  test_cascade.cpp           BufferView/Reader ctors + protocol constants
  test_wire.cpp              socketpair send/recv round-trips
  test_transport.cpp         multiplexing, routing, and transport regressions
  test_fix_verification.cpp  decoder hardening + io-timeout stall regressions
  test_fuse_identity_index.cpp  backend-inode identity/alias indexing
tools/
  tcp-throughput.cpp         raw TCP baseline
  microbench.cpp             in-process serialization/framing microbenchmarks
  benchmark.sh               workload harness over a mounted export
  param-sweep.sh, concurrency-sweep.sh, analyze-param-sweep.py
  test-malformed-frame.sh    fuzz/hardening shell test
  test-loopback.sh, test-confined-paths.sh, test-handshake-deadline.sh,
  test-io-timeout.sh, test-ct027-drain-efbig.sh
                           make check integration probes
vendored/
  CLI11.hpp                  command-line + INI config parsing
  libfuse/                   mergerfs libfuse fork (high-level FUSE API)
  fmt/, moodycamel/, scope_guard/   transitive deps of vendored libfuse only
```

The vbaurfs `src/` code directly depends only on `CLI11.hpp` and the vendored
`libfuse` public headers. `fmt`, `moodycamel` (concurrent queues), and
`scope_guard` are used *inside* the vendored libfuse, not by vbaurfs itself.

---

## 3. Build System

Plain `make`. Key mechanics to reproduce:

- `BUILD` variable selects flags and output dir:
  - `release` (default) -> `build/`; `-O3 -flto=auto -fno-plt -fomit-frame-pointer -fvisibility=hidden -ffunction-sections -fdata-sections` (no host-specific `-march`).
  - `native-release` -> `build/native-release/`; release flags plus `-march=native -mtune=native -fdevirtualize-at-ltrans -fipa-pta -fopenmp-simd`.
  - `debug` -> `-O0 -g3 -fno-omit-frame-pointer`.
  - `asan` -> `-O1 -g3 -fsanitize=address,undefined -fno-omit-frame-pointer`. Debug, release, and native-release have empty default LDFLAGS; asan and both PGO flavors set the flags documented below.
  - Accepted values are debug, asan, release, native-release, pgo-gen, and pgo-use. Any other value is a hard error (`$(error)`).
- Required preprocessor flags always applied: `-D_FILE_OFFSET_BITS=64 -DVBAURFS_VERSION=\"$(VERSION)\"` (this release sets `VERSION=3.0.0`); required compiler/link flags: `-std=c++17 -Wall -Wextra -Wpedantic -MMD -MP -pipe` and `-Wl,-O1 -Wl,--as-needed -Wl,--gc-sections`; the separate `REQUIRED_*` sets always apply on top of user overrides. `-std=c++17 -Wall -Wextra -Wpedantic -MMD -MP -pipe`; link `-Wl,-O1 -Wl,--as-needed -Wl,--gc-sections`.
- `CXXFLAGS`/`LDFLAGS`/`CPPFLAGS` are assigned with `?=`: a user- or environment-supplied value REPLACES the whole per-BUILD default flag set, while the `REQUIRED_*` flags always apply on top.
- Include paths: `-Isrc -Ivendored -Ivendored/libfuse/include` (tests add `-Itests`).
- Link libraries: static `libatomic.a` (selected with `-l:libatomic.a`, so the linker finds the archive without a host-absolute path), `-lrt -pthread`. Link lines also carry `REQUIRED_CXXFLAGS`, which is how asan's `-fsanitize` reaches the linker even with empty `LDFLAGS`.
- Objects live in `$(BUILDDIR)/.objs/<name>.o` (tests in `$(BUILDDIR)/.objs/tests/<name>.o`); `-MMD -MP` deps are `-include`d.
- Two stamp files per build dir: `$(BUILDDIR)/stamp` (order-only, creates the dir) and `$(BUILDDIR)/.build-flags` (10 `KEY=VALUE` lines: BUILD, CXX, CPPFLAGS, REQUIRED_CPPFLAGS, CXXFLAGS, REQUIRED_CXXFLAGS, INC_FLAGS, LDFLAGS, REQUIRED_LDFLAGS, LDLIBS_COMMON). `.build-flags` is FORCE-regenerated but only replaced when content differs (`cmp -s`); it is a prerequisite of every object AND every binary link, so flag changes recompile and relink, unchanged flags rebuild nothing.

Artifacts:

- `vbaurfs-server` - links `common.o connection_pool.o metrics.o server.o`.
- `vbaurfs-client` - links the shared objects + `client.o` + `vendored/libfuse/build/libfuse.a` (built via `make -C vendored/libfuse NDEBUG=1 LTO=1 build/libfuse.a`).
- `tcp-throughput` - links only `tcp-throughput.o` (no vbaurfs objects; self-contained).
- `microbench` - links `common.o` + `microbench.o` (it exercises only the common.hpp surface).
- `vbaurfs-tests` - links the test TUs + `common.o` + `metrics.o` + `connection_pool.o`.

Targets: `make` = `all` = `products tools test-binaries`, `make products`,
`make tools`, `make test-binaries`, `make test` (build and run `vbaurfs-tests` normally, then rerun it
with `VBAURFS_METRICS=1`), `make test-malformed-frame`, `make check` (test +
test-malformed-frame + test-confined-paths + test-loopback +
test-handshake-deadline + test-io-timeout + test-readdir-rewind +
test-fh-revalidate + test-guard-pins + test-cap-shedding +
test-fh-ebadf-retry + test-deferred-write-error + test-client-preset-roundtrip +
test-fuse-read-restart + test-read-eof-memo + test-ct027 +
test-posix-compat + test-buffered-append + test-hardlink-visibility +
test-open-modes + test-rpc-counts), `make install`
(`install -m 755` of **vbaurfs-server,
vbaurfs-client, and tcp-throughput only** - microbench and the test binary
are never installed - to `$(PREFIX)/bin`, default `/usr/local`), `make clean`
(also runs `make -C vendored/libfuse clean`), and `make pgo` (removes
`build/pgo-profile`, builds `BUILD=pgo-gen` products - release flags plus
`-fprofile-generate=$(PGO_PROFILE_DIR) -fprofile-update=atomic` - trains them
with `tools/test-loopback.sh`, requires `.gcda` output, then builds
`BUILD=pgo-use` products with `-fprofile-use=$(PGO_PROFILE_DIR)
-fprofile-correction -Wno-missing-profile`; both flavors pass
`-fprofile-prefix-path=<their build dir>` so profile names match).
`PGO_PROFILE_DIR := $(abspath build/pgo-profile)` is used for the compiler
profile arguments above; pgo-gen adds `-fprofile-generate`
`-fprofile-update=atomic` on links, and pgo-use adds `-fprofile-use`
`-fprofile-correction`. `make pgo` also removes `build/pgo-use`, trains only
server/client products, and leaves final `build/pgo-use/vbaurfs-server` and
`build/pgo-use/vbaurfs-client` binaries.

### 3.1 Vendored libfuse

The client needs `vendored/libfuse/build/libfuse.a`, built by the Makefile
rule `make -C vendored/libfuse NDEBUG=1 LTO=1 build/libfuse.a` from the
mergerfs fork sources under `vendored/libfuse/lib` (its own plain Makefile).
`vendored/fmt`, `vendored/moodycamel`, and `vendored/scope_guard` exist only
to satisfy that fork; no vbaurfs `src/`, `tests/`, or `tools/` file includes
them. `vendored/CLI11.hpp` (CLI11 2.7.2, BSD-3-Clause) is single-header;
`vendored/CLI11.LICENSE` carries its license.

---

## 4. Wire Protocol

### 4.1 Primitives and endianness

All multi-byte integers are **big-endian** (network order). Encode and decode
are independent code paths and must both be big-endian (the tests pin raw byte
layouts, not just round-trips). Signed integers are two's-complement
reinterpreted as unsigned of the same width.

Helpers (`common.hpp`): `read_be16/32/64`, `store_be16/32/64` over
`memcpy` + `be*toh`/`hto*be`.

`BufferWriter` (append-only byte vector):
- `u16/u32/u64` (big-endian), `i32/i64` (cast to unsigned, then big-endian).
- `bytes(ptr,n)` - raw append, no length prefix; `n==0` is a no-op.
- `string(ptr,n)` - **u32 big-endian length prefix followed by `n` raw bytes**; throws `std::runtime_error` if `n > UINT32_MAX`.
- `overwrite_u32(offset,value)` - patch a previously written u32 in place; throws `std::runtime_error` if `offset+4 > size`.
- `reserve(n)`, `size()`, `take()` (moves out the `std::vector<uint8_t>`; writer is reusable but in unspecified state afterward).

`BufferReader` (over a `BufferView`/vector/`RawByteBuffer`):
- `u16/u32/u64/i32/i64` - big-endian reads; throw `std::runtime_error` ("short protocol read") on underflow.
- `bytes_view(n)` - returns a non-owning `const uint8_t*` into the buffer (or `nullptr` when `n==0`, without advancing); throws on underflow (unsigned-overflow-safe check).
- `string()` - reads a u32 length then that many bytes into an owning `std::string`.
- `string_view()` - same but returns a non-owning `std::string_view`.
- `expect_end()` - throws `std::runtime_error` if unconsumed bytes remain.

All decode-time failures throw **plain `std::runtime_error`**, never `RpcError`
(`RpcError` derives from `std::runtime_error`; the server dispatcher relies on a
`catch(const std::exception&)` catch-all so a bad frame maps to `EIO`, not
`std::terminate`).

### 4.2 Protocol constants

| Constant | Value |
|---|---|
| `kProtocolMagic` | `0x56424155` ('V''B''A''U') |
| `kProtocolVersion` | `18` |
| `kOpenReadPrefetchSize` | `4096` |
| `kHandshakeMagic` | `0x56424148` ('V''B''A''H') |
| `kHandshakeFixedSize` | `28` (client -> server handshake header) |
| `kHandshakeAckSize` | `8` (server -> client ack) |
| `kHandshakeAckOk / VersionMismatch / AuthFailed` | `0 / 1 / 2` |
| `kWireMessageHeaderSize` | `32` |
| `kInvalidCredentialID` | `UINT32_MAX` (uid/gid "unset" sentinel) |
| `kMaxPayloadSize` | `16 MiB` (per-message payload cap) |
| `kMaxReadRequestSize` | `8 MiB` |
| `kMaxWriteSize` | `8 MiB` |
| `kWriteCachePositional` | `8` (v16 cached positional-writeback `tx_flags`; valid alone) |
| `kWriteSync` / `kWriteSyncData` | `16` / `32` (v18: write then fsync / fdatasync; plain positioned writes only) |
| `kDefaultTcpSocketBufferSize` | `4 MiB` |
| `kStatWireSize` / `kStatxWireSize` / `kStatvfsWireSize` | `96 / 126 / 72` |

Protocol version is a tripwire: version 8 added `st_rdev` to the stat wire
layout; version 9 added the server -> client handshake ack; version 10
added the Lock/GetLock opcodes (POSIX record lock forwarding,
docs/posix.md P-2); version 11 added the flags field to the Rename
request (renameat2 RENAME_NOREPLACE/RENAME_EXCHANGE support,
docs/posix.md P-11); version 12 appends `lock_owner`/`pid` to Lock and
GetLock requests and adds append-transaction fields to WriteFH requests
plus its response's `retry_before_write` flag. Version 13 adds OpenReadFH:
ordinary read-only opens of a regular file can include up to 4 KiB of
offset-zero data in the Open reply. Version 14 returns the post-change `stat`
from successful Chmod/FChmod requests. Version 15 appends the created entry's
`stat` to the handle in successful Create responses, allowing the client to
satisfy the FUSE create-entry attributes without a second FGetAttr.
Version 16 adds `kWriteCachePositional` (`tx_flags=8`) for positional cached
kernel writeback. The marker is valid only by itself with zero `append_tx_id`
and `logical_size`. Producing and consuming it both require protocol 16.
Version 17 appends `st_dev` (u64) to the stat record (96 bytes) so the client
can key every name of one backing inode to one FUSE nodeid. Version 18 adds
`kWriteSync` (16) and `kWriteSyncData` (32) to WriteFH `tx_flags`: after a
complete plain positioned write the server runs `fsync` (or `fdatasync` with
both bits) before replying, so an fsync with one coalesced buffer left costs
one round trip. Mixed-version
peers are rejected by the exact-version handshake, and an unknown-opcode
disconnect is not treated as a safe Open fallback.

### 4.3 Handshake

Immediately after TCP connect, before any RPC, the client sends a fixed
28-byte header, then the auth token bytes:

```
offset  size  field
0       4     handshake magic  (0x56424148, big-endian)
4       2     protocol version (18)
6       2     flags            (must be 0)
8       8     client_instance_id.high
16      8     client_instance_id.low
24      4     auth token length (u32; 0..65536)
--            <token length> raw token bytes
```

`client_instance_id` is a 128-bit random id (from `getrandom`, non-zero),
generated once per `ConnectionPool` and reused on every pooled connection. It
scopes server-side handle ownership across the pool's sockets.

The server replies with an 8-byte ack:

```
offset  size  field
0       4     handshake magic (0x56424148)
4       2     protocol version (18)
6       2     status (0=ok, 1=version mismatch, 2=auth failed)
```

Client behavior: the handshake **send** (header + token) runs under the same
absolute 10 s deadline as the ack wait: `_write_fully` recomputes the remaining
budget before *every* `write()` and re-arms `SO_SNDTIMEO` with it (floored at
1 us, `EAGAIN` retried into the deadline check), so a dribbling peer cannot
stretch the send with a fresh per-syscall budget; `setsockopt` failure is a
setup error, not an ignored one. The ack wait is
bounded by the same absolute 10 s deadline (`kHandshakeAckTimeoutNs = 1e10 ns`)
- the writes and the ack-read share one budget - re-arming `SO_RCVTIMEO` to the
remaining budget before *every* recv, floored at 1 us (a `{0,0}` timeval would
disable the timeout); a failed `setsockopt` here is also a setup error - this
stops a dribbling peer from stretching the wait to ~8x. A
clean EOF means "rejected without ack" (e.g. bad magic or an old server that
closes); the client distinguishes auth failure, version mismatch, and generic
rejection from the ack status, then clears both the send and recv timeouts to
`{0,0}` for the steady-state reader and sender. Client-side, the token is only
capped at `token.size() <= UINT32_MAX`; the 64 KiB cap below is server-side.

Server behavior (`_read_client_handshake`): the handshake runs under a 5 s
deadline applied twice - `SO_RCVTIMEO = {5,0}` on the accepted socket before
reading (cleared to `{0,0}` after), and an internal `poll` deadline clamp where
each poll waits at most 5000 ms. Validation happens in wire order: magic ->
version -> flags -> client id -> token length -> token. The server sends **no ack**
(and just closes) on bad magic ("not our protocol"), a zero
client id, an over-long token length, or a short read/timeout; it sends the
8-byte ack with `VersionMismatch` on a version mismatch **or nonzero flags**,
with `AuthFailed` on a token mismatch, and with `Ok` on success. The ack is a
best-effort plain `write(2)`; send failures are ignored. The token length is
rejected before allocating (cap 64 KiB, `kMaxClientTokenLen`), and the token is compared in
**constant time without length short-circuit** (`_constant_time_equal` over the
overlapping length, then a separate length check) to avoid leaking the server
token length via timing.

### 4.4 Message header (32 bytes)

Every request and response is a 32-byte header optionally followed by a
payload:

```
offset  size  field
0       4     magic (0x56424155)
4       2     version (18)
6       2     opcode (u16)
8       8     request_id (u64)
16      4     status (int32 as u32; 0 on requests and success replies; positive errno on error replies)
20      4     payload_size (u32, <= kMaxPayloadSize)
24      4     credentials.uid (u32; kInvalidCredentialID if unset)
28      4     credentials.gid (u32)
```

`decode_message_header` validates in this exact order and rejects before
populating any field: magic -> version -> payload_size <= cap -> opcode <
`Opcode::_Count`. `recv_message_header` returns `false` (not throw) on a clean
EOF before a full header. The client reader treats that EOF as a transport
failure, completing pending waiters with `EIO`.

**request_id** is the multiplexing key. The client allocates ids from an atomic
counter starting at 1. The server copies the id verbatim into the response. The
client's per-connection reader matches responses to waiters by id, so responses
may arrive out of order and multiple requests may be in flight on one socket.

**status** on a response is `0` for success, or a positive errno value carried
in the low 32 bits (the client throws `RpcError(status, ...)`).

### 4.5 Framing (send/receive)

`send_message(fd, request_id, opcode, status, prefix_vec, suffix_ptr,
suffix_size, creds)` builds the 32-byte header on the stack and writes header +
prefix + suffix with a single `writev` (up to 3 iovecs, collapsed when
prefix/suffix are empty). This lets bulk writes keep the caller's payload buffer
zero-copy as the "suffix". Total payload > `kMaxPayloadSize`, or a non-null
suffix size with a null pointer, throws before any I/O.

`send_messages(fd, vector<OutboundMessageView>)` batches many replies into one
`writev`: a stack path for <= 32 messages (`kStackSendMessages`), a heap path
above. Each `OutboundMessageView` is `{request_id, opcode, status,
payload_data, payload_size, credentials}`; it contributes a header iovec plus,
if payload_size>0, a payload iovec. Empty vector is a no-op.

`_writev_fully` returns `void` (no value to discard). It loops over partial
writes, advancing/trimming iovecs, honoring `IOV_MAX`, retrying on `EINTR`,
treating a zero-length writev as an immediate no-op return, throwing
`SocketStallError(Send)` on EAGAIN/EWOULDBLOCK (the connection is failed
because bytes already on the wire make the framing position unrecoverable)
and `throw_errno("writev")` (`std::system_error` with `generic_category()`)
on other errors.

`read_fully(fd, buf, size)` uses `recv(..., MSG_WAITALL)` looping on `EINTR`;
returns `false` on EOF - including a mid-read EOF, which leaves the buffer
partially filled (already-consumed bytes are not rolled back) - `true` on full
read, throws on transport error. Callers treat any `false` as graceful close.
`size==0` returns `true` with no syscall.

`BufferedSocketReader` wraps a 64 KiB recv buffer: `read_exactly(dst,n)` copies
from the buffer, refills via `recv`, and bypasses the buffer entirely for reads
>= buffer size; `peek(n)` returns a pointer to n buffered bytes or `nullptr`
without issuing recv; `consume(n)` advances, clamped to available bytes (a
defensive guard so a contract violation can't wrap the cursor).

### 4.6 Serialization of fixed structures

**`struct stat` - 96 bytes** (`serialize_stat`/`deserialize_stat`), big-endian,
in this order:

| off | width | field | off | width | field |
|---|---|---|---|---|---|
| 0 | u64 | st_ino | 48 | i64 | st_ctim.tv_sec |
| 8 | u64 | st_size | 56 | u32 | st_atim.tv_nsec |
| 16 | u32 | st_mode | 60 | u32 | st_mtim.tv_nsec |
| 20 | u32 | st_nlink | 64 | u32 | st_ctim.tv_nsec |
| 24 | u32 | st_uid | 68 | u64 | st_blocks |
| 28 | u32 | st_gid | 76 | u32 | st_blksize |
| 32 | i64 | st_atim.tv_sec | 80 | u64 | st_rdev |
| 40 | i64 | st_mtim.tv_sec | 88 | u64 | st_dev |

Note the three `tv_sec` fields are grouped, then the three `tv_nsec` fields
(not interleaved). `st_rdev` and (since v17) `st_dev` are on the wire.

**`struct statvfs` - 72 bytes** (nine u64s, in order): `f_bsize, f_frsize,
f_blocks, f_bfree, f_bavail, f_files, f_ffree, f_favail, f_namemax`. `f_namemax`
is a full u64 regardless of platform width.

**`StatxData` - 126 bytes**. `mode` is the sole u16 and shifts alignment for all
subsequent fields:

| off | width | field | off | width | field |
|---|---|---|---|---|---|
| 0 | u32 | mask | 54 | u64 | attributes_mask |
| 4 | u32 | blksize | 62 | i64+u32 | atime (sec@62,nsec@70) |
| 8 | u64 | attributes | 74 | i64+u32 | btime |
| 16 | u32 | nlink | 86 | i64+u32 | ctime |
| 20 | u32 | uid | 98 | i64+u32 | mtime |
| 24 | u32 | gid | 110 | u32 | rdev_major |
| 28 | **u16** | mode | 114 | u32 | rdev_minor |
| 30 | u64 | ino | 118 | u32 | dev_major |
| 38 | u64 | size | 122 | u32 | dev_minor |
| 46 | u64 | blocks | | | |

`StatxTimestamp` is `{ int64 tv_sec; uint32 tv_nsec }` serialized as `i64` then
`u32`. Timestamp order on the wire is atime, btime, ctime, mtime.

**Timespec pair** (utimens/futimens): two timespecs, each as `i64 tv_sec` then
`i64 tv_nsec` -> 4 x i64 = 32 bytes. (The client widens `tv_nsec` to i64 on the
wire; the server reads i64 for both.)

### 4.7 Directory page format

`readdir`, `readdir_plus`, and their handle-based variants stream directory
contents in **bounded pages** (each page's payload must fit in
`kMaxPayloadSize`). The server continues a listing from a `telldir` cookie.

**Non-plus page:**
```
count       : u32
count x { name: string(u32 len + bytes), ino: u64, mode: u32 }
next_cookie : i64   (telldir cookie to resume from; 0 when done)
has_more    : u32   (1 if truncated mid-directory, else 0)
```

**Plus page:**
```
count       : u32
count x { name: string, stat: 96 bytes }
next_cookie : i64
has_more    : u32
```

Server side: both serializers walk `readdir(3)`. The **non-plus** serializer
uses `d_ino`/`DTTOIF(d_type)` when the dirent provides them and falls back to
`fstatat(..., AT_SYMLINK_NOFOLLOW)` when it does not; the **plus** serializer
calls `fstatat(AT_SYMLINK_NOFOLLOW)` for *every* entry unconditionally because
it must fill the 96-byte stat. In both, an entry whose `fstatat` fails is
silently skipped. Before each entry the serializer checks
`directory_entry_fits` (invariant: `writer.size() + entry_wire_size <=
kMaxPayloadSize - 12`, reserving the 12-byte trailer `i64 cookie + u32
has_more`; fixed per-entry wire overhead is 16 B non-plus = `4 len + 8 ino +
4 mode` and 100 B plus = `4 len + 96 stat`; the writer is pre-reserved to
4096 B / 16384 B respectively). If a full page would overflow it `seekdir`s
back to the entry, writes the accumulated `count`, the resume cookie, and
`has_more=1`. A single entry too large for an empty page throws `RpcError
EOVERFLOW`; a cookie outside `long` range throws `EINVAL` ("invalid directory
continuation cookie"); a `count` reaching `UINT32_MAX` throws plain
`std::runtime_error` ("too many directory entries for protocol"). Non-plus
carries `mode` per entry; plus carries the 96-byte stat.

Client side (`read_directory_pages`): loops requesting pages, feeding each into
the FUSE dirent buffer, stopping when `has_more==0`; guards against
non-advancing cookies (checked from the second page on), rejects a `has_more`
page with `count==0` ("invalid directory continuation"), and caps the walk at a
hard 1,048,576 pages ("directory pagination exceeded maximum page count"). The
client materializes one listing buffer per open directory (doubling from an
initial 32 KiB) capped at **1 GiB** (`kClientDirectoryBufferMaxBytes`),
returning `EOVERFLOW` beyond that.

READDIRPLUS delivery: each plus record also pushes its backend `st_dev` to
the buffer's `devs` sidecar (the kernel record has no device field). The
vendored lib fills the buffer at offset 0 and, when delivering each window,
links its records exactly as a LOOKUP would (`translate_entry_locked`: one
lookup reference per record, keyed by `(st_dev,st_ino)`, hardlinked regular
files sharing one node), so the kernel instantiates the dentries with their
attributes and `ls -l`-style stats need no per-entry LOOKUP. A record goes
out unlinked (nodeid 0, the kernel looks the name up on first use) when the
buffer was filled before the reply of any request that may change a binding
or attribute (the lowlevel `fuse_mutation_epoch` advances before every reply
except LOOKUP, GETATTR, READ, OPEN without negotiated atomic_o_trunc,
FLUSH, FSYNC, RELEASE and the other read-only opcodes), when its entry or
attr validity, shrunk by the buffer's age, has run out, or when its name is
not a plain component. A failed reply returns the window's references.
Only a regular file joins an existing node by identity; another object
carrying a matching `(st_dev,st_ino)` is a reused inode number.

### 4.8 Opcodes

`enum class Opcode : uint16_t`. Values are the wire contract and must not be
reordered. `Opcode::_Count` is a trailing sentinel = 49; there are 48 real
opcodes (1..48; Lock/GetLock added in v10; OpenReadFH added in v13).
`opcode_name` returns a stable string literal per opcode
(index 0 = `"Unknown"`).

| # | Opcode | # | Opcode | # | Opcode |
|---|---|---|---|---|---|
| 1 | Hello | 16 | GetXattr | 31 | Link |
| 2 | GetAttr | 17 | ListXattr | 32 | Mknod |
| 3 | ReadDir | 18 | RemoveXattr | 33 | FSync |
| 4 | Read | 19 | Release | 34 | FSyncDir |
| 5 | ReadLink | 20 | FGetAttr | 35 | FAllocate |
| 6 | StatFs | 21 | FTruncate | 36 | SyncFs |
| 7 | Mkdir | 22 | ReadFH | 37 | CopyFileRange |
| 8 | Unlink | 23 | WriteFH | 38 | StatX |
| 9 | Rmdir | 24 | Chmod | 39 | StatXFH |
| 10 | Rename | 25 | FChmod | 40 | ReadDirFH |
| 11 | Truncate | 26 | Chown | 41 | ReadDirPlus |
| 12 | Open | 27 | FChown | 42 | ReadDirPlusFH |
| 13 | Create | 28 | Utimens | 43 | Flock |
| 14 | Write | 29 | FUTimens | 44 | BenchmarkSink |
| 15 | SetXattr | 30 | Symlink | 45 | BenchmarkSource |
| 46  | Lock             | 47    | GetLock     | 48    | OpenReadFH        |
| 49  | _Count (sentinel) |       |             |       |                   |

### 4.9 Per-opcode payloads

Requests carry forwarded uid/gid in the header, but the **current server
ignores them for every opcode** - there is no `requires_credentials` table, no
credential-validity check, and no `EPROTO` rejection anywhere server-side
(`EPROTO` appears only as a transient accept-loop errno). The client still
populates uid/gid from the FUSE request context via `RequestCredentialsScope`
(a null context maps to both fields = `kInvalidCredentialID`). Handle security
is instead the owner check: every handle is scoped to the connecting
`client_instance_id`, and a wrong owner gets `EBADF`. Server **responses**
leave credentials unset: `uid = gid = kInvalidCredentialID = 0xFFFFFFFF`.

`string` = u32 length + bytes. `stat` = 96 B, `statx` = 126 B, `statvfs` = 72 B.
"empty" = zero-length payload.

| Opcode | Request payload | Response payload |
|---|---|---|
| Hello | empty | `string` version = `"vbaurfs/" + VBAURFS_VERSION` (this release: `"vbaurfs/3.0.0"`, independent of wire protocol 18) |
| GetAttr | `path:string` | `stat` |
| ReadDir | `path:string, cookie:i64` | non-plus dir page |
| Read | `path:string, offset:u64, size:u32` | raw file bytes (<= clamped size) |
| ReadLink | `path:string` | `target:string` |
| StatFs | `path:string` | `statvfs` |
| Mkdir | `path:string, mode:u32` | empty |
| Unlink | `path:string` | empty |
| Rmdir | `path:string` | empty |
| Rename | `from:string, to:string, flags:u32` | empty |
| Truncate | `path:string, size:i64` | empty |
| Open | `path:string, flags:i32` | `handle:u64` |
| OpenReadFH | `path:string, flags:i32` | `handle:u64, prefetch_available:u32, prefetch_bytes:u32, initial_data:bytes` |
| Create | `path:string, mode:u32, flags:i32` | `handle:u64, attributes:stat` |
| Write | `path:string, flags:i32, offset:i64, size:u32, data[size]` | `wrote:u32` |
| SetXattr | `path:string, name:string, size:u32, value[size], flags:i32` | empty |
| GetXattr | `path:string, name:string` | raw value bytes |
| ListXattr | `path:string` | NUL-separated names (restricted namespaces filtered out) |
| RemoveXattr | `path:string, name:string` | empty |
| Release | `handle:u64` | empty |
| FGetAttr | `handle:u64` | `stat` |
| FTruncate | `handle:u64, size:i64` | empty |
| ReadFH | `handle:u64, offset:i64, size:u32` | raw file bytes |
| WriteFH | `handle:u64, offset:i64, size:u32, append_tx_id:u64, logical_size:u64, tx_flags:u32, data[size]` | `wrote:u32, retry_before_write:u32` |
| Chmod | `path:string, mode:u32` | `stat` of the changed entry |
| FChmod | `handle:u64, mode:u32` | `stat` of the changed entry |
| Chown | `path:string, uid:u32, gid:u32` | empty |
| FChown | `handle:u64, uid:u32, gid:u32` | empty |
| Utimens | `path:string, timespec_pair(4xi64)` | empty |
| FUTimens | `handle:u64, timespec_pair(4xi64)` | empty |
| Symlink | `target:string, path:string` | `stat` of new entry |
| Link | `from:string, to:string` | `stat` of new entry |
| Mknod | `path:string, mode:u32, rdev:u64` | `stat` of new entry |
| FSync | `handle:u64, datasync:i32` | empty |
| FSyncDir | `path:string, datasync:i32` | empty |
| FAllocate | `handle:u64, mode:i32, offset:i64, length:i64` | empty |
| SyncFs | empty | empty |
| CopyFileRange | `src_fh:u64, src_off:i64, dst_fh:u64, dst_off:i64, length:u64, flags:u32` | `copied:u64` |
| StatX | `path:string, flags:u32, mask:u32` | `statx` |
| StatXFH | `handle:u64, flags:u32, mask:u32` | `statx` |
| ReadDirFH | `handle:u64, cookie:i64` | non-plus dir page |
| ReadDirPlus | `path:string, cookie:i64` | plus dir page |
| ReadDirPlusFH | `handle:u64, cookie:i64` | plus dir page |
| Flock | `handle:u64, op:i32` | empty |
| Lock | `handle:u64, type:i32, start:i64, len:i64, lock_owner:u64, pid:u32` | empty |
| GetLock | `handle:u64, type:i32, start:i64, len:i64, lock_owner:u64, pid:u32` | `type:i32, pid:u32, start:i64, end:i64` (type==F_UNLCK means free; start/end inclusive; end==~0 when the contender spans `len==0`/whole-file; a mirrored vbaurfs conflict returns that owner's stored requester PID, otherwise the backend kernel PID is preserved) |
| BenchmarkSink | arbitrary bytes (consumed) | empty |
| BenchmarkSource | `size:u32` | `size` zero bytes |

Notes:
- Protocol 15 appends `attributes` to a successful Create response. The value
  is the entry's actual `stat` collected during server-side creation. The
  client uses it for libfuse's create-entry attributes, avoiding the former
  `FGetAttr` request against the same retained handle.
- OpenReadFH always returns a valid retained handle on success, including
  when `prefetch_available` is zero (non-regular or otherwise ineligible
  input). For an eligible read-only regular-file mount path, zero
  `prefetch_bytes` represents a valid empty read, including a zero-length
  file. The auxiliary read is at most `kOpenReadPrefetchSize`; failure closes
  the just-created handle before returning the error. The client satisfies
  the original read from offset zero and resumes at the returned byte count;
  no reply is counted as file data unless its availability flag proves that
  the auxiliary read completed. An unknown opcode or broken connection is a
  transport failure, not permission to retry with a different protocol.
- For Chown/FChown, a uid/gid equal to `kInvalidCredentialID` (`0xFFFFFFFF`) maps to `-1` (leave unchanged), matching `chown(2)` semantics.
- `FSyncDir` is defined but the current client routes directory fsync through `FSync` using the directory's server handle; the path-based `FSyncDir` handler remains for completeness and **ignores the `datasync` flag** (always a full `fsync`).
- `chunk`ing: reads/writes larger than `kMaxReadRequestSize`/`kMaxWriteSize` are split by the client into multiple RPCs; the server also clamps read size to `kMaxReadRequestSize` and rejects write size > `kMaxWriteSize` with `EINVAL`.
- Hello response: the string `"vbaurfs/" + VBAURFS_VERSION` (this release: `"vbaurfs/3.0.0"`, independent of wire protocol 18).
- GetAttr uses an `O_PATH|O_NOFOLLOW` confined open + `fstat` (lstat semantics); ReadLink uses the **raw `SYS_readlinkat` syscall with `AT_EMPTY_PATH`** (the glibc wrapper drops flags), in a 256 B buffer doubled up to `PATH_MAX+1`; StatFs deliberately follows a leaf symlink (confined open **without** `O_NOFOLLOW`) and runs `statvfs` on the `/proc/self/fd/<fd>` path; Truncate similarly follows the leaf symlink (`O_WRONLY|O_CLOEXEC` + `ftruncate`).
- ReadDir (path) opens `O_RDONLY|O_DIRECTORY` + `fdopendir`, `seekdir(cookie)` only when `cookie != 0`; the FH variants `rewinddir` on cookie 0 and require a `DIR*` handle (`ENOTDIR` otherwise).
- Write (path) re-opens per request with `sanitize_existing_open_flags | O_NOFOLLOW | O_CLOEXEC`; `O_APPEND` selects `write()`, otherwise `pwrite()`. Ordinary and append-transaction WriteFH requests make the same choice from the flags stored on the handle at open; the v16 cached-writeback marker is the explicit positional exception described below.
- Ordinary non-append WriteFH positioned writes use zero `append_tx_id`, `logical_size`, and `tx_flags`. Protocol 16 cached writeback uses `kWriteCachePositional` (8) alone with zero `append_tx_id` and `logical_size`; combining it with any append-transaction field or flag is EINVAL. Marked writes are positional at the supplied offset on the same inode, participate in the existing per-inode exclusion with active append transactions, and require protocol 16 at both endpoints. Append `tx_flags` are BEGIN=1, END=2, ABORT=4; BEGIN|END is a one-RPC transaction, an interior chunk has neither bit, and ABORT is alone with no payload I/O. The client serializes each handle's append callback across all its synchronous chunks with nonzero transaction ids scoped by client instance and handle. The server gates by immutable backing `(st_dev,st_ino)`, validates ownership/flags/size/offsets, records the committed prefix, and never buffers the whole logical write. `retry_before_write` is 0 or 1 after `wrote`; 1 means contention was rejected before any byte was written and is the only busy outcome the client retries. It never replays an ambiguous transport failure. The gate covers all chunks of one FUSE append callback among cooperating clients of this server, not host-local or independent-server writers, and cannot reconstruct an application `write()` boundary already fragmented by Linux before `fuse_write_cb`.
- v18 sync writes: `kWriteSync` (16), optionally with `kWriteSyncData` (32), is valid only on a txless positioned write without `kWriteCachePositional`, on a handle not opened `O_APPEND`; any other combination is EINVAL. After a complete write the server runs `fsync`/`fdatasync` on the handle's fd before replying; a sync failure fails the RPC after the bytes were written. A split client write carries the bits only on its final chunk. Sync writes are never run inline on the receive thread. The client folds only when the buffer is nonempty and no older write error is latched, the handle is open and lacks `O_SYNC`/`O_DSYNC`, there is exactly one coalesced buffer, and nothing is in flight (`client.fsync.folded`). A short server write does not run the sync. With writes in flight, or after EBADF (nothing written), the client falls back to drain plus FSync. Any other failure is latched like a drain failure, the buffer is discarded, and the fsync reports it; the data is never replayed.
- Lock/GetLock `lock_owner` is the FUSE owner and `pid` is the actual calling context PID; both are scoped by the authenticated ClientInstanceID, not used as authorization credentials. The server retains an independent reopened backend OFD per `(ClientInstanceID, lock_owner, st_dev, st_ino)`, keyed by inode rather than a single vbaurfs handle, and performs nonblocking `F_OFD_SETLK`/`F_OFD_GETLK` under backend-kernel arbitration. Whole-file unlock closes/erases only the caller's owner context; a non-owner unlock is a no-op. Partial unlock updates that owner's range mirror and retains the context while ranges remain. Consequently independent descriptors from one process do not conflict, inherited-fd close by another owner does not erase the parent's locks, and GETLK can return a real stored PID. No EDEADLK detection exists, blocking wait/retry remains client-side, and locks are not recreated after server restart.
- CopyFileRange clamps `length` to `SSIZE_MAX` server-side and passes `flags` through unchecked.
- Rename (v11) validates the trailing `flags` mask server-side (server.cpp:3104): any bit outside `RENAME_NOREPLACE|RENAME_EXCHANGE` (`RENAME_WHITEOUT`, unknown bits) or both flags together is rejected with `EINVAL` before touching the filesystem; accepted requests run the raw `SYS_renameat2` syscall (the glibc wrapper is not used), so the final `EEXIST` on `NOREPLACE` onto an existing target and the cache-visible swap on `EXCHANGE` come from the export kernel.
- StatX (path) opens `O_PATH|O_CLOEXEC` (plus `O_NOFOLLOW` iff the caller set `AT_SYMLINK_NOFOLLOW`), then calls `statx` with `AT_SYMLINK_NOFOLLOW` cleared and `AT_EMPTY_PATH` added; StatXFH just adds `AT_EMPTY_PATH` to the caller flags.
- Flock forces `LOCK_NB` unconditionally (blocking semantics are the client's job).
- BenchmarkSink: payload consumed, empty response (metric only). BenchmarkSource: rejects `size > kMaxPayloadSize` with `EINVAL`; payload bytes come from one process-wide static zeroed 16 MiB buffer shared across responses.
- `clamp==0` (read of size 0 or empty file window) returns an empty response *before* any syscall.
- An **unknown in-range opcode** (decode accepts opcode 0 through `_Count-1`) dispatches to `default:` -> status `ENOSYS` with an empty payload; an **out-of-range** opcode (`>= _Count`) is rejected at header decode, which tears down the session without any error reply.

### 4.10 Error model

Handlers throw `RpcError(errno, message)`; the dispatcher turns it into a
response header with `status = errno` (a positive value) and an empty payload.
The full catch chain, in order: `RpcError` -> its errno; `std::invalid_argument`
-> `EINVAL`; any other `std::exception` -> `EIO`; and a final `catch(...)` ->
`EIO`. This includes `BufferReader` decode failures (plain `std::runtime_error`)
and `throw_errno` failures (`std::system_error`) - both land in the `EIO`
catch-all, so a malformed frame becomes an `EIO` reply rather than crashing a
worker. The client's reader thread reads `status`, and if non-zero, completes
the waiter with `RpcError(status, message)` where the message comes from
`strerror`-style formatting (`std::generic_category()`); FUSE callbacks map valid peer errno statuses 1..4095 to `-status`;
every other peer-authored status maps to `-EIO`.

---

## 5. Path Confinement and Security Model

### 5.1 Path normalization

`normalize_remote_path_into(out, remote_path)`:
- Rejects any embedded NUL (`std::invalid_argument`).
- Splits on `/`; drops empty and `.` segments; **rejects any segment that is exactly `..`** (`std::invalid_argument`). A segment merely containing `..` (e.g. `..foo`, `foo..bar`) is allowed.
- Collapses repeated slashes and drops ALL trailing slashes (every empty segment is dropped, so `"a/b///"` normalizes to the same path as `"a/b"`).
- Empty / `"/"` / all-dots map to `"."`.

`resolve_export_path_into(out, export_root, remote_path)` normalizes then joins
`export_root + "/" + relative` (or just `export_root` when the relative path is
`"."`). The export root is appended verbatim (no trailing-slash canonicalization
 -  the server canonicalizes the root once at startup with `realpath`).

### 5.2 Kernel-enforced confinement

Lexical normalization is defense-in-depth only. The real boundary is
`openat2(2)` relative to an `O_PATH|O_DIRECTORY|O_CLOEXEC` fd of the export
root, with `resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`
(`kConfinedResolveFlags`; **not** `RESOLVE_NO_SYMLINKS`). Precisely:
`RESOLVE_BENEATH` rejects `..`-above-root escapes, absolute paths, and any
symlink whose resolution would leave the export root - at **any** depth, not
just the leaf - while ordinary symlinks that resolve *inside* the export are
still followed; `RESOLVE_NO_MAGICLINKS` additionally rejects `/proc`-style
magic links at any component. `openat2` support is verified at startup with a
test `openat2(".")` against the root fd: `ENOSYS` is a fatal
`"Linux openat2 support is required for confined path resolution"` error;
`openat2` failure of the test open aborts startup with `RpcError(errno,
"openat2 export root")`.

`open_confined` masks the create mode with `~S_IFMT` before calling openat2
(the kernel rejects file-type bits in `how.mode`; FUSE sends `S_IFREG`), and
ORs in `O_NONBLOCK` for non-`O_PATH` opens (so opening a peerless FIFO/socket
returns immediately instead of hanging a worker), then restores blocking mode
after `fstat` **only for regular files and directories** - FIFOs and sockets
keep `O_NONBLOCK`. A failed `fstat` silently leaves the fd non-blocking.
`open_parent_dir(".")` on the export root duplicates the root fd rather than
re-resolving.

**Deep-path fallback.** The ordinary whole-path open is unchanged. When it
first fails with ENAMETOOLONG, the server retries component by component
(and likewise for a confined parent open), including when libfuse reconstructed
a hierarchy of `PATH_MAX` bytes or more from a deep dirfd parent and a short
child name. Each component call retains the current
`kConfinedResolveFlags = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS` mask.
Intermediate directories are opened with `O_PATH | O_DIRECTORY | O_CLOEXEC`;
the final component uses the original flags and stripped create mode. This
walks below the host's whole-path limit without weakening confinement; an
escaping symlink is still rejected (EXDEV for the beneath-root violation).
The wire-message bound and per-component NAME_MAX limit remain enforced.
A genuine overlong userspace pathname is rejected by the client kernel before
the FUSE request reaches the server. The fallback is reached only from
normalized raw relative paths, not from a pathname cache or an absolute
expanded server path.

### 5.3 Server-side hardening

- **setid stripping:** every mode-setting syscall (`open O_CREAT`, `chmod`, `fchmod`, `mkdir`, `mknod`) strips `S_ISUID|S_ISGID` (`sanitize_setid_bits`). A token holder asserting uid=0 otherwise could plant a setuid-root binary on the backing fs. This deliberate masking remains an intentional security policy and POSIX exception, not a repaired compatibility bug. When the FUSE mount advertises `FUSE_HANDLE_KILLPRIV_V2`, a mutex serializes the original permission snapshot with writes, truncates, fallocate, and copy-file-range; pre-existing setid bits are cleared first. Already-clear bits remain clear without changing unrelated permissions. The path-based chmod operation uses an `O_PATH` descriptor and the established `/proc/self/fd` method, so its permission snapshot remains meaningful even on older kernels without the newer `fchmodat(AT_EMPTY_PATH)` support.
- **mknod restriction:** only `S_IFREG`, `S_IFIFO`, `S_IFSOCK` allowed; block/char device nodes are rejected `EPERM` (a device node inside the export could otherwise be opened for raw device I/O, escaping the export). Baseline spe/status traces of mknod create/open inotify ordering remain historical evidence; no daemon-side repair is claimed because FUSE has no FUSE_CREATE notification for this operation and the ordering belongs to the kernel's hook behavior, so the daemon does not invent additional events.
- **Node and metadata alias invalidation:** the vendored FUSE layer records backend `(st_dev,st_ino)` identity on nodes and notifies every matching nodeid alias after link, unlink, rename/rename2, and setattr changes. Link records the new node's identity via `set_path_info` before the alias notification. `notify_inval_inode_aliases` targets metadata for the whole inode (length -1); it is not an explicit data-page eviction mechanism. In parallel, `invalidate_attr_cache_path` advances the client positive/negative metadata generation and clears the bounded positive L2 wholesale so in-flight replies cannot reinsert a stale hardlink alias, while negative metadata and xattr entries remain path-scoped. Alias read buffers are invalidated separately; no shared data-page cache is created.
- **xattr namespaces:** `security.*` and `trusted.*` (`xattr_namespace_restricted` in `common.hpp`, shared with the client) are rejected on get/set/remove (`EPERM`) and filtered out of `listxattr` results, so a client can't plant/read file capabilities or LSM labels, or enumerate them. (The client never sends a restricted-namespace get; it answers `ENODATA` locally, see sec. 7.2.) Names over `XATTR_NAME_MAX` (255) are rejected with `ENAMETOOLONG` *before* the namespace check; a set value over `XATTR_SIZE_MAX` (65536) fails early with `E2BIG`. All xattr operations run through the parent-dir fd via `/proc/self/fd/<fd>/<name>` `l*xattr` variants so a leaf symlink is never followed; `listxattr` compaction synthesizes a terminating NUL for a malformed unterminated final record.
- **open flags:** `sanitize_open_flags` allows conventional access-mode + behavior bits and two FUSE-forwarded internal bits: undocumented `0x8000` and `FMODE_EXEC` (`0x20`). The latter is required when the kernel opens a program for `execve` and is distinct from unsupported user-facing `O_EXEC`. Reject `O_PATH`, `O_TMPFILE`, unknown bits, and invalid access-mode combos (`EINVAL`). `sanitize_existing_open_flags` additionally rejects `O_CREAT`/`O_EXCL`. At the backend boundary, `open_confined_relative` clears only `FMODE_EXEC` from `how.flags`: native `openat2` rejects this internal marker (`EINVAL`), and the daemon opens the backing file for ordinary I/O rather than executing it.
- **symlink-safe metadata ops:** `chown`/`utimens` operate on the leaf via its parent dir with `AT_SYMLINK_NOFOLLOW` (lchown/lutimens semantics); `chmod` uses `O_PATH|O_NOFOLLOW` (there is no lchmod on Linux, so a symlink-final chmod safely fails `EOPNOTSUPP`).
- **umask(0):** the server clears its umask at startup because the FUSE kernel already applies the client's umask to create modes; a second application would over-restrict.

### 5.4 Credential handling: deliberately none server-side

The server runs **every request as its own identity** (the uid it was started
under, commonly root). It deliberately does NOT switch fsuid/fsgid or
supplementary groups to the forwarded uid/gid - there is no
`setfsuid`/`setfsgid`/`setgroups` call anywhere in the server (an earlier
revision had per-thread impersonation via `setfsuid`/`setfsgid` plus the raw
`setgroups` syscall with an NSS-derived group cache; it was removed). The
forwarded header credentials are decoded into `MessageHeader` and then ignored
(the only `kInvalidCredentialID` uses server-side are inside Chown/FChown
payload handling, sec. 4.9).

The rationale, as documented in the code: access control is the client
kernel's job (the FUSE client mounts with `default_permissions`, so the kernel
performs DAC checks before the client's FUSE callback ever sends an RPC), and
everyone holding the shared token is already trusted to the full extent of the
server process's privileges. Impersonation added per-request syscall and NSS
cost, threaded-identity complexity, and no real security - it was removed in
favor of the sec. 5.2 kernel confinement plus sec. 5.3 hardening.

Consequences a reimplementer must reproduce because they are observable:
uid/gid specific behavior never varies by forwarded credentials; the path
read cache keys on path alone (sec. 9.2); `chmod` on a symlink leaf fails
`EOPNOTSUPP`; and the trust boundary in sec. 5.5 is exactly "token holder ==
server privileges, confined to the export root". A cold cached write through
an `O_WRONLY` handle may require a `ReadFH` backfill. The server services
that regular-file read through a new `/proc/self/fd` descriptor with
`O_RDONLY|O_CLOEXEC|(entry.flags & O_NOATIME)`, checks backend dev/ino, and
reads that proxy rather than changing the live writer. The backend therefore
needs to grant the server identity read access; client-side `O_WRONLY`
authority does not create it. Without that authority (for example an
unprivileged server handling an owner-write-only 0200 file), cold partial
cached writes can fail `EACCES` instead of matching native `pwrite`. This is
a retained backend-authority incompatibility, not an O_RDWR upgrade,
zero-filled content fallback, or asymmetric direct-write cache policy.

### 5.5 Trust model

The auth token is a **cleartext** shared-secret connection gate over plain TCP.
It protects against casual scanning and accidental cross-connection, not an
active network attacker, and does **not** make untrusted clients safe: any token
holder can issue arbitrary protocol requests and is trusted to the extent of the
server process's privileges (bounded by export-root confinement and the
hardening above). There is no TLS and no per-user authorization. The server
defaults to loopback (`127.0.0.1:9900`) and refuses to start without a token
unless `--insecure-no-auth` is set.

---

## 6. Shared Utilities (`common.cpp`)

- **`RawByteBuffer`** (`raw_buffer.hpp`): a manually-managed byte buffer whose defining property is that `resize_uninitialized(n)` **never zero-fills** the exposed region (grow reallocs geometrically and memcpys existing bytes; shrink keeps capacity). `clear()` sets size 0 but preserves capacity and pointer. Move transfers ownership and resets the source to `{nullptr,0,0}`; `swap` exchanges all three fields; self-move and self-swap are safe. This zero-init-skipping behavior is load-bearing for the receive/prefetch hot paths.
- **`connect_tcp`**: `getaddrinfo` over `AF_UNSPEC` (`SOCK_STREAM`/`IPPROTO_TCP`); each candidate gets a `SOCK_CLOEXEC|SOCK_NONBLOCK` socket, **buffer sizes are applied before connect**, a non-blocking connect is driven by `EINTR`-retried `poll(POLLOUT)` against an absolute 10 s **monotonic-clock** deadline (`kConnectTimeoutMs`, so a black-holed endpoint fails fast instead of holding a pool slot for the kernel's ~2 min timeout), then `SO_ERROR` is checked and blocking mode restored - a failed `set_fd_blocking` rejects the candidate (`set_fd_blocking`); the full `tune_tcp_socket` runs only after a successful connect. Each candidate remembers its errno (a hard `poll` error keeps its real errno, poll timeout -> `ETIMEDOUT`, else `SO_ERROR`) and the last one is rethrown with `throw_errno("connect")` after all candidates fail; a `getaddrinfo` failure throws `std::runtime_error(gai_strerror(rv))`.
- **`listen_tcp`**: `getaddrinfo` with `AI_PASSIVE` (an empty host maps to a `nullptr` node = wildcard), `SO_REUSEADDR`, `bind`+`listen(backlog)`. The listener gets only the configured socket buffer sizes - not the `TCP_NODELAY`/keepalive tuning (that is applied per accepted/connected socket).
- **`tune_tcp_socket`**: `TCP_NODELAY`, `TCP_QUICKACK`, `TCP_NOTSENT_LOWAT`=256 KiB, `SO_KEEPALIVE` with idle=60s / intvl=10s / cnt=3 (dead-peer detection ~90s), and SO_SNDBUF/SO_RCVBUF from the configured sizes (0 = OS default; a size <= 0 skips the setsockopt). The QUICKACK/NOTSENT_LOWAT/KEEP* options are `#ifdef`-guarded. Buffer sizes are stored in process-global atomics set once at startup (`set_tcp_socket_buffer_sizes`, which rejects negative sizes with `std::invalid_argument`).
- **`parse_endpoint`**: splits on the last `:`; validates a non-empty host, a fully-numeric base-10 port <= 65535 (rejects whitespace, sign, hex, overflow); port 0 and leading zeros allowed. Throws `std::invalid_argument` otherwise.
- **`read_auth_token_file`**: opens `O_RDONLY|O_CLOEXEC|O_NOFOLLOW` (rejects a symlinked token), requires a regular file with no group/other permission bits (chmod 600), <= 64 KiB (`kMaxAuthTokenFileSize`); trims trailing whitespace/newlines (`\n`, `\r`, space, tab); rejects empty.
- **`redact_config_auth_token`**: replaces the value of an `auth-token=` line (single-line or triple-quoted; leading whitespace allowed) with `""`; leaves `auth-token-file=` and other keys untouched. Used by `--dump-config`.
- **`canonical_export_root`**: `realpath`.
- **`EncodedMessageHeaderView::from_buffer`** rejects both a null pointer and any size != 32 with `std::invalid_argument`.
- **`normalize_remote_path_into`/`resolve` callers** reuse function-local `thread_local std::string` scratch for the relative path, avoiding hot-path allocation.
- **`RawByteBuffer` growth policy**: `next_capacity = max(requested, max(16, capacity*2))` - 2x geometric with a 16-byte floor; copy operations are deleted; the move ctor is default-init + swap.

---

## 7. Client (`vbaurfs-client`)

### 7.1 Process model

`main` ordering, exactly: parse CLI/config -> `maybe_dump_config` (prints
redacted config and exits) -> auth-token-file load + `--auth-token` mutual
exclusion check -> config validation -> `set_tcp_socket_buffer_sizes` (**must
precede** `RemoteFilesystem` construction so warmup sockets are tuned) ->
ignore `SIGPIPE` -> `parse_endpoint` -> construct one `RemoteFilesystem`
(warms the pool to `min_connections` and sends `Hello`) -> if `--benchmark`,
run the synthetic transfer, print the CSV, and `return 0` **without ever
touching FUSE state** -> mountpoint presence check -> install in global `g_fs`,
copy mount-affecting options into globals -> populate the vendored libfuse
`fuse_cfg` -> build argv `[argv0, mountpoint, "-o", opts, "-f"]` -> `fuse_main`
(the vendored 3-arg mergerfs signature). The client **always** runs FUSE in
the foreground (`-f` is appended unconditionally): the pool's reader/sender
threads exist before `fuse_main`, and libfuse's daemonize `fork()` would not
carry them into the child.

`fuse_cfg` fields set from options, exactly eight: `max_pages`,
`max_background`, `congestion_threshold`, `read_thread_count`,
`process_thread_count`, `process_thread_queue_depth`, `clone_fd`,
`read_spin_ns` (vendored defaults are `32/0/0/0/-1/2/true/0`; the client
overrides them to `512/256/192/8/-1/2/true/50000`, `read_spin_ns` being
`--fuse-read-spin-us x 1000`). Vendored libfuse thread math for reference: a
thread-count field of `0` resolves to `min(8, nproc)`, `< 0` to
`max(1, nproc/|value|)`, `> 0` is used verbatim; a queue depth `<= 0` becomes
2 and is then multiplied by `abs(process_thread_count)`. A `0` for
max-background/congestion likewise means "libfuse default".

Read-worker spin (vendored `fuse_loop.cpp`, synchronous workers only, i.e.
`process_thread_count == -1`): after a worker finishes processing a request
it loops `poll({fd, POLLIN}, 1, 0)` on its own `/dev/fuse` fd until the fd is
readable or `read_spin_ns` of `CLOCK_MONOTONIC` time has elapsed, then enters
the normal blocking `read()`. The spin is skipped before a worker's first
request and when `read_spin_ns == 0`; cancellation is enabled only around
the blocking `read()`, as before, so the spin is not a cancellation point.
Rationale: the kernel hands each request to the longest-blocked reader, so
without the spin a synchronous stream wakes a cold thread per request.

Mount options passed to libfuse: `default_permissions,use_ino,auto_cache,
fsname=vbaurfs,max_read=<fuse_max_pages x page_size>` (page size from
`sysconf(_SC_PAGESIZE)`, so the default is 2 MiB on 4 KiB-page hosts). The
kernel session *also* wants the page cap through `fuse_cfg.max_pages` +
`FUSE_CAP_MAX_PAGES`; `-o max_read` alone is not sufficient.

`default_permissions` means the client kernel does DAC checks before issuing
RPCs; it is a client-side behavior, not a server boundary.

### 7.2 FUSE integration

The client implements the vendored mergerfs high-level `fuse_operations` table
(`build_fuse_ops`). Each callback is a thin wrapper via `fuse_guard` /
`fuse_guard_fh`, which: start a `MetricTimer`, run the body, and translate
exceptions (`RpcError`->`-errno`, `bad_alloc`->`-ENOMEM`, other->`-EIO`).
`fuse_guard_fh` resolves the `RemoteHandle*` from `ffi->fh` and returns `-EBADF`
if null.

Regular open/create and opendir allocate the `RemoteHandle` (and register it in
the global `_open_handles` registry) **before** issuing the Open/Create RPC,
unregistering again if the RPC throws; `fill_timeouts` fills only
`entry_timeout` and `attr_timeout` on entry/attr replies.

Callbacks map to `RemoteFilesystem` methods: getattr, readlink, mknod,
mkdir, unlink, rmdir, symlink, rename, link, chmod, fchmod, chown, fchown,
truncate, open, statfs, flush, release, fsync, opendir, readdir, readdir_plus,
releasedir, fsyncdir, init, destroy, create, ftruncate, fgetattr, utimens,
futimens, setxattr, getxattr, listxattr, removexattr, bmap (ENOSYS),
ioctl (ENOTTY), poll (ENOSYS, but zeroes `*reventsp` first), lock,
flock, fallocate, copy_file_range, syncfs, statx, statx_fh, write, read.
`init`, `destroy`, and the four fixed-answer stubs neither take credentials
nor emit a `MetricTimer`; `copy_file_range` is wrapped in plain `fuse_guard`
and null-checks BOTH handles itself (`-EBADF`) because `fuse_guard_fh`'s
single-handle shape does not fit. `fsyncdir` simply reuses `fsync_fh` on the
directory's server handle; `releasedir` is `release_fh` applied to a directory
handle. `getxattr` answers a name in a restricted namespace
(`xattr_namespace_restricted`: `security.*`, `trusted.*`) with `-ENODATA`
before opening a credentials scope or sending an RPC (counter
`client.xattr.restricted_local`); the server would reject it with `EPERM`
anyway. `setxattr`/`removexattr` still go to the server and fail `EPERM`.

**Dangling open descriptors.** After unlink, the kernel can issue
FGETATTR/statx_fh/FCHMOD/FCHOWN/FUTIMENS/FTRUNCATE with `fh == 0` and the
unlinked nodeid. `with_metadata_handle` scans the registered open handles,
selects a same-nodeid handle, and pins it with `settle_holds` until the
operation finishes; absence of a match is EBADF. It then uses the selected
handle's existing server-fd path (opening that handle lazily only if its own
lease requires it), never a removed-pathname reopen or the server path-read
cache. The server executes `fstat`, `statx(AT_EMPTY_PATH)`, `fchmod`,
`fchown`, `futimens(fd,...)`, or `ftruncate` on that still-open descriptor,
so data lifetime and metadata visibility survive removal of the last name.
The lock callback forwards owner-keyed POSIX operations as described in
sec. 4.9 rather than returning ENOSYS.

`RequestCredentialsScope` mechanics: it swaps a thread-local
`RequestCredentials` from `fuse_get_req()->ctx` (a null ctx clears it to
`{kInvalidCredentialID, kInvalidCredentialID}`) and restores on destruction;
the RPC layer reads that thread-local into each request header. Only
RPC-issuing callbacks open one.

`fuse_init_cb` requests kernel capabilities when advertised: `FUSE_CAP_MAX_PAGES`,
`FUSE_CAP_WRITEBACK_CACHE` (if `--kernel-writeback-cache`), `FUSE_CAP_PARALLEL_DIROPS`,
`FUSE_CAP_ASYNC_READ`, `FUSE_CAP_ASYNC_DIO`. `fuse_destroy_cb` dumps metrics.
The vendored libfuse `fuse_lib_read` obtains its page-aligned reply buffer via
`msgbuf_alloc_page_aligned_local()` (a `thread_local` single-slot cache; a
buffer whose size no longer matches `bufsize - pagesize` is freed and
reallocated; the slot is freed at thread exit) and returns it via
`msgbuf_free_local()` (fills the empty slot, else the shared pool).

**Cache flags per open** (`configure_file_info_cache_flags`):
- Write-only handle + `--direct-write` (default on, except for the coherent old-kernel fallback below) -> `direct_io=1, parallel_direct_writes=1` (bypasses the per-mount BDI writeback serialization so concurrent writers scale). Small writes are still coalesced client-side. Exception: when `fuse_init_cb` finds no `FUSE_CAP_DIRECT_IO_ALLOW_MMAP` and readable handles use the page cache (default `--direct-read` fallback, or `--no-direct-read`), those kernels (before Linux 6.6) never drop cached pages on direct writes. With explicit `--fast-write-only`, write-only handles stay direct (metric `client.fuse.direct_write_mixed_by_request`), accepting stale or zero-filled cached reads. Otherwise `g_direct_write_disabled_for_coherence` is set mount-wide and write-only handles remain page-cached alongside readers (metric `client.fuse.direct_write_disabled_for_coherence`). This coherent default adds no per-inode open-mode arbitration or extra identity RPC. The decision assumes upstream's pairing of the mmap capability with direct-write invalidation (both 6.6).
- Writable `O_APPEND` handle + active negotiated kernel writeback -> `direct_io=1, parallel_direct_writes=1`, including O_RDWR, so ordinary callbacks retain synchronous server-side append transactions instead of using independent cached EOFs on different mounts. Only a cached writepage dispatched through such a handle uses the v16 positional marker. On kernels without `FUSE_CAP_DIRECT_IO_ALLOW_MMAP`, mmap on these direct handles retains the ENODEV limitation. The append flag is an open-time snapshot; later flag-only `F_SETFL` changes do not reconfigure this behavior.
- Else read-capable handle + direct network reads (default on): if `fuse_init_cb` found `FUSE_CAP_DIRECT_IO_ALLOW_MMAP`, or the user explicitly passed `--direct-read`, set `direct_io=1`. If the capability is absent and the option was left at its default, leave `direct_io=0` so mmap and ELF exec work on old kernels. This cap-less default disables only FOPEN_DIRECT_IO; it does not disable the direct network `ReadFH` receive path.
- Else if `--keep-cache` -> `keep_cache=1` (retain page cache across close/open).
- `opendir` sets `cache_readdir=1` when `--readdir-cache` is on. `fuse_init_cb` requests `FUSE_CAP_DIRECT_IO_ALLOW_MMAP` when offered and records `client.fuse.direct_io_disabled_for_mmap` when the cap-less default applies. Explicit `--direct-read` deliberately preserves the legacy old-kernel mmap limitation.

Every regular-file open/create allocates a persistent server handle immediately
(the `RemoteHandle` records `remote_fh`), so repeated reads/writes reuse it.
Directory opens also allocate a server handle so handle-based readdir works.

### 7.3 RemoteFilesystem

The client-side facade owning the `ConnectionPool`, the request-id generator,
and the metadata caches. Methods serialize a request payload, dispatch via
`request()` / `request_async()` / `request_into()`, and parse the response.

`request()` - synchronous: allocate id, dispatch, `wait()` for the owning
`RawByteBuffer` response (it is `request_async().wait()`). `request_into()` -
synchronous, response written directly into a caller sink buffer (returns the
byte count via `wait_size()`; used by direct-read and benchmark download).
`request_async()` - returns a `ClientRequest` handle to `wait()`/`wait_size()`
later; six overloads support either a zero-copy payload suffix (bulk write
body) or a response sink (prefetch/direct-read) - **never both on one
request**. Calling `wait()` consumes the `ClientRequest` (moves out its
shared pointers). Request ids come from a relaxed atomic counter starting at
1; u64 wraparound is not handled.

### 7.4 RemoteHandle and concurrency scopes

One `RemoteHandle` per open file/dir holds: `path`, open `flags`, `remote_fh` +
`remote_fh_open`, a mutex + condition variable, and per-handle transient state:
read buffer + spare buffer + current `read_offset` + generation counter,
a deque of in-flight read prefetches + a small free-buffer pool, sequential-read
confidence (`read_sequential_hits`, `read_prefetch_depth`, `read_sequence_*`),
and write state (coalesce buffer, `write_offset`, credentials, a deque of
in-flight async writes).

Buffering is strictly **per handle** - there is no shared page cache or
cross-handle coherence. `remote_fh_open` (a bool) is authoritative, so server
handle id 0 is a legal value. Handles are tracked in a global `_open_handles`
set (`unordered_set<RemoteHandle*>` behind a mutex) so a mutation through one
handle can invalidate aliasing read buffers on others
(`invalidate_all_alias_read_buffers_except`).

Access is serialized by three RAII scopes on the handle mutex/cv; all wait
predicates also exit with `EBADF` ("file handle closing") when the handle is
`closing`:
- **SharedHandleScope** - concurrent shared ops OK; waits until no exclusive op is pending and `active_writers==0`; increments `active_shared_ops`.
- **WriterHandleScope** - for `write_fh`; waits until no shared/exclusive/other-writer op is active, then increments `active_writers` (writers exclude each other AND shared readers; the mutex may be dropped during memcpy/RPC while the count stays held).
- **ExclusiveHandleScope** - for truncate/release/fallocate/copy_file_range/ensure_remote_fh; waits until fully quiescent; sets `exclusive_pending`.
Shared/Writer destructors re-lock if needed, decrement, and `notify_all` only
on drain-to-zero; the Exclusive destructor clears `exclusive_pending` and
always notifies. `ensure_remote_fh_locked` lazily (re)opens the server handle
by path - dropping the handle mutex during the open RPC - while concurrent
openers park on the cv until `opening_remote_fh` flips; the public
`ensure_remote_fh` wraps it in an ExclusiveHandleScope.

Write-side details the scopes protect: the coalesce buffer's capacity is
pre-reserved to `write_coalesce_size`; **credential equality is part of
coalesce contiguity** (a write under a different uid/gid than the buffered
stream breaks buffering); in-flight async writes carry `{offset, size,
ClientRequest}` and are waited front-first, with `wrote==size` verified
(short remote write -> `RpcError(EIO, "short remote write")`); flushing from
the read path also invalidates the metadata cache for the handle's path.

### 7.5 Read path

`read_fh` first flushes pending writes and waits for any cross-handle read-cache
mutation to drain. First and nonsequential calls use the direct sink path when
`--direct-read` is active; exactly sequential continuations use the shared
buffered/prefetch loop, even in the default direct-read configuration:

- **Direct read** (`--direct-read`, default): on a first or nonsequential call, invalidate the per-handle read buffer, then issue `ReadFH` chunks (<= `kMaxReadRequestSize`) whose replies are written straight into the FUSE output buffer via `request_into` / a sink, stopping at the first short read. Each chunk snapshots the read-cache generation and the mutation-pending counter first and **retries the chunk** if either changed mid-flight. Requests of 512 KiB or less retain the serial loop. Larger requests use independent 512 KiB sinks with at most four chunks in flight, drain every issued request before retiring results in offset order, and preserve one reopen+retry for an `EBADF` or `EIO` result. A generation change discards that window's results rather than returning stale bytes.
- **Buffered/prefetch loop** (always selected by `--no-direct-read`, and by sequential continuations in default direct-read mode): serve from the per-handle read buffer when the offset is in range; otherwise fetch a chunk. Sequential detection: after `kClientReadAheadSequentialHits` (2) contiguous hits it computes the refill quantum as the explicit `read_ahead_size` when nonzero, otherwise `clamp(current_callback_size, 512 KiB, 1 MiB)`, and issues **asynchronous prefetch windows** (`request_async` with a sink) up to `read_prefetch_depth`. Each queued window uses the `request_size` computed for that submission, so automatic-mode windows can have different sizes. Outstanding prefetch bytes are capped at 64 MiB by limiting the queue to `min(read_prefetch_depth, 64 MiB / max_quantum)` windows, where `max_quantum` is the explicit fixed size or 1 MiB in automatic mode. A read landing exactly on a queued prefetch consumes it (`wait_size`). Adaptation rules: `read_sequential_hits` grows as `min(hits+1, depth*2)`; depth grows only when a prefetch is consumed, as `min(max_depth, 1 + hits/2)`; a window is only queued when the fetch returned a FULL chunk and hits >= 2; an EOF short read (0 bytes) resets sequential state. A queued prefetch carrying a stale generation is dropped and the prefetch state cleared; a queued window behind the requested offset is popped and recycled, one ahead of it clears the whole queue. Concurrent access (`active_shared_ops > 1`) or non-contiguous reads clear prefetches and reset depth to 1. Prefetch is fully disabled while writes are buffered or `read_prefetch_depth == 0`. Prefetch buffers are recycled through a small per-handle free pool (<= 8) guarded by `use_count()`.

### 7.6 Write path

`write_fh` (non-append) first rethrows (and clears) any latched asynchronous
write error on the handle, then coalesces contiguous writes into a per-handle
buffer up to `write_coalesce_size` (1 MiB default), then either starts an
**asynchronous** `WriteFH` (if the request-count and optional byte budgets and
outstanding-range checks admit it) or flushes synchronously. The async gate is
exact: append mode -> never async; unbuffered -> never async;
`inflights >= write_max_in_flight` (default 128) -> wait. A nonzero
`write_max_in_flight_bytes` also waits when the outstanding bytes plus the
buffered payload would exceed that per-handle budget, except that an empty
window always admits one request so an oversized buffer can drain. Otherwise
async admission requires an ordered or nonoverlapping byte range; every overlap
with an outstanding write preserves RPC ordering. When the window is full
(or the buffer cannot go async) the call retires only the OLDEST inflight
(`advance_write_window_locked`); with no inflight, or in append mode, it does
a full throwing drain. Append-mode writes bypass the ordinary deferred
async window and take `append_write_fh`: a per-handle append mutex remains
held across the callback's synchronous chunks, whose BEGIN/INTERIOR/END
transaction fields implement sec. 4.9's inode gate. Active transactions
count as pending write data; error/short-write paths issue ABORT when safe,
and transport-ambiguous chunks are never replayed. Release/disconnect
cleanup aborts unfinished matching server gates without waiting on a normal
mutex across RPCs.

**No-drain window (non-append).** At the end of `write_fh`, inflights that
have already completed (`ClientRequest::ready()`) are reaped front-first (a
failure among them is thrown to this call), a buffer that is exactly full is
started async, and whatever is still buffered or in flight is LEFT pending:
the handle sets `write_deferred` and bumps a deferred-write generation
(under the read-cache-mutation mutex, then `notify_all`). If nothing is
pending, the read-cache gate is finished normally. Async dispatch moves the
buffer's `shared_ptr` owner into the request as the zero-copy suffix
(sec. 8.1). A write marks "read-cache mutation pending" and invalidates this
handle's and all aliasing handles' read buffers so a subsequent read cannot
serve stale data.

**Gate scope.** Each handle carries a gate key: the backend `(st_dev,st_ino)`
published from its reopen identity right after its remote open succeeds and
before the kernel learns the fh (`publish_gate_identity`), or "unknown"
(mount-wide) when no identity was seeded. A write epoch is counted under its
handle's key (a per-inode map plus an unkeyed count, all under the
read-cache-mutation mutex, with a global atomic fast path). Two keys interact
when either is unknown or both name the same inode; hardlinked names share
one inode, so aliases always interact. Read-path gate checks and waits, the
settle that a handle-based callback runs, and alias read-buffer invalidation
all use the handle's key: a pending window on one file never holds a read or
fstat-class op on another known file. A path truncate (no handle) waits for
and invalidates everything.

**Settling.** Every FUSE callback except write, flush, release and releasedir
first settles pending write windows. Path-based callbacks use the mount-wide
`settle_pending_writes()` because their `ctx->nodeid` names the parent
directory, not the object they observe. Handle-based callbacks
(`fuse_guard_fh`) settle only windows whose key interacts with their
handle's. A settle pass snapshots registry handles with `write_deferred`
in scope (incrementing their `settle_holds` under the registry mutex), and
for each one takes the handle mutex and, ONLY if
`!closing && !exclusive_pending && active_writers == 0`, takes a shared scope
and drains it. Busy handles are skipped, never waited on (blocking admission
could deadlock against an exclusive op waiting on the caller's own shared
scope); their owner drains them. Holds are decremented afterwards and
`unregister_handle` waits for `settle_holds == 0` before release frees the
handle. `wait_for_read_cache_mutations_drained(scope)` loops: snapshot the
generation, settle the scope, then wait until no interacting epoch remains or
the generation changes. Clearing a handle's gate bit also clears
`write_deferred`, bumps the generation and always notifies.

**Latched errors.** Drains run on behalf of an earlier, already-returned
`write()` (settle, reads, stat-family ops, exclusive ops) never throw the
write failure to their own caller: the first error is stored in
`write_error`, the remaining buffer is discarded and the gate aborted. The
error is reported by the writer's next `write_fh` (cleared), `fsync_fh`
(cleared), `flush_fh` (reported but NOT cleared, because FLUSH also fires
for a fork child's close of an inherited fd copy), or `release_fh`
(prepended to the collected release errors). Reads and durability ops
flush the handle's own pending writes first.

`release_fh` sets `closing` and notifies, then drains every pending/in-flight
write **collecting every distinct error** - including an async->synchronous
retry path that may record both - sends the `Release` RPC only when the server
handle was actually open, and coalesces failures into one thrown `RpcError`
(the first error; later ones appended as `"(release also collected: ...)"`;
non-`RpcError`-only failures surface as plain `std::runtime_error`).

### 7.7 Metadata caches (optional L2)

Behind the kernel FUSE attr/entry/readdir caches sits an optional vbaurfs L2,
controlled by `--metadata-cache-timeout SECONDS` (default **0 = disabled**).
Three caches, each a `TtlLruCache<Key,Value,Hash>` (unordered_map + LRU list +
mutex + a shared generation atomic):

- **Positive metadata cache** (`(path,uid,gid) -> struct stat`, <= 256 entries): populated by `getattr`, `fgetattr`, `symlink`, `link`, and eligible `readdir_plus` pages (only when the page's entry count <= 256, else the insert is skipped with a `readdir_plus_skips` metric); consulted by `getattr`/`getattr_fh`.
- **Negative metadata cache** (`(path,uid,gid) -> errno`, <= 256, 250 ms TTL): caches `ENOENT`/`ENOTDIR`/`EACCES`; consulted by `getattr`/`readlink`/`readdir`/`readdirplus`/`statx`; recorded by `getattr`/`readlink`/`statx`/`readdir*` error paths. A hit throws `RpcError(errnum, "cached <op>")`.
- **Xattr negative cache** (`(op,path,name,uid,gid) -> errno`, `op in {Get,List}`, <= 256, 250 ms TTL): caches `ENODATA`/`ENOATTR` (Get only) and `ENOTSUP`/`EOPNOTSUPP` (both ops); consulted by `getxattr`/`listxattr`.

Keyed by forwarded (uid,gid) so one user's result is never reused for another.
The positive and negative caches share a generation domain; the xattr cache
has its own. `invalidate_attr_cache_path` advances the positive/negative
metadata generation and clears the positive cache wholesale before applying
path-scoped negative invalidation, preventing an in-flight reply from
reinserting stale metadata under a hardlink alias. Namespace and metadata
mutations therefore do not need to enumerate every path alias. A successful
`open()` alone invalidates only the path's negative entry.
Both **plain `readdir` and `readdir_plus`** invalidate negative entries for
every listed child (the listed-child set is capped at `min(count, 256)`,
excluding `.` and `..`). Every insert first prunes expired entries at `now`,
and is dropped if the generation moved between consult and insert
(stale-insert protection). Lookups and inserts reuse thread-local probe keys
to avoid per-call key allocation.

### 7.8 Client CLI options, env vars, defaults

Every option has an `envname`; config files use CLI11's INI/TOML format via
`--config`/`VBAURFS_CLIENT_CONFIG`. `--dump-config` prints the resolved config
(auth token redacted). Defaults capture from `ClientConfig`.

| Option | Env | Default | Meaning |
|---|---|---|---|
| `--server HOST:PORT` (required) | `VBAURFS_CLIENT_SERVER` | - | server endpoint |
| `--mount PATH` | `VBAURFS_CLIENT_MOUNT` | - | mountpoint (required unless `--benchmark`) |
| `--auth-token TOKEN` | `VBAURFS_CLIENT_AUTH_TOKEN` | "" | shared secret (visible in argv) |
| `--auth-token-file PATH` | `VBAURFS_CLIENT_AUTH_TOKEN_FILE` | "" | 0600 token file (mutually exclusive with `--auth-token`) |
| `--read-only / --read-write` | `VBAURFS_CLIENT_READ_ONLY` | false | mount with FUSE `ro`; the kernel blocks all mutations locally (docs/posix.md P-15) |
| `--min-connections N` | `..._MIN_CONNECTIONS` | 16 | warm connections; the unset default is reduced to an explicitly smaller maximum; an explicit minimum greater than the maximum remains invalid |
| `--max-connections N` | `..._MAX_CONNECTIONS` | 16 | max connections |
| `--idle-connection-timeout S` | `..._IDLE_CONNECTION_TIMEOUT` | 60 | idle prune timeout; 0 disables pruning |
| `--request-deadline-ms MS` | `..._REQUEST_DEADLINE_MS` | 0 | fail a steady-state RPC with EIO after MS ms; 0 waits indefinitely |
| `--io-timeout-ms MS` | `..._IO_TIMEOUT_MS` | 0 | fixed SO_RCVTIMEO/SO_SNDTIMEO armed once per connection after the handshake; a stall while any request is outstanding (mid read or blocked send) fails the connection (EIO), only a fully idle header wait retries; also bounds response latency; 0 disables (unbounded blocking) |
| `--tcp-send-buffer BYTES` | `..._TCP_SEND_BUFFER` | 4 MiB | SO_SNDBUF; 0 = OS default |
| `--tcp-recv-buffer BYTES` | `..._TCP_RECV_BUFFER` | 4 MiB | SO_RCVBUF; 0 = OS default |
| `--attr-timeout S` | `..._ATTR_TIMEOUT` | 1 | FUSE attr cache seconds |
| `--eof-trust-timeout S` | `..._EOF_TRUST_TIMEOUT` | sentinel: follows `--attr-timeout` unless set; 0 disables memoization entirely | seconds a short server read may be remembered as EOF |
| `--entry-timeout S` | `..._ENTRY_TIMEOUT` | 1 | FUSE entry cache seconds |
| `--readdir-cache BOOL` | `..._READDIR_CACHE` | true | kernel cache_readdir |
| `--metadata-cache-timeout S` | `..._METADATA_CACHE_TIMEOUT` | 0 | vbaurfs L2 TTL; 0 disables |
| `--read-ahead-size BYTES` | `..._READ_AHEAD_SIZE` | 0 (automatic) | sequential buffered refill: callback size clamped to 512 KiB..1 MiB; an explicit positive value selects a fixed read-ahead quantum (1 byte..8 MiB) |
| `--read-prefetch-depth N` | `..._READ_PREFETCH_DEPTH` | 2 | async prefetch windows (0..64) |
| `--write-coalesce-size BYTES` | `..._WRITE_COALESCE_SIZE` | 1 MiB | max coalesced write (1..8 MiB) |
| `--write-max-in-flight N` | `..._WRITE_MAX_IN_FLIGHT` | 128 | async writes per handle (1..1024) |
| `--write-max-in-flight-bytes BYTES` | `..._WRITE_MAX_IN_FLIGHT_BYTES` | 16 MiB | per-handle outstanding positioned-write byte budget; 0 uses only the request-count limit, and one request always fits |
| `--fuse-max-pages PAGES` | `..._FUSE_MAX_PAGES` | 512 | FUSE max_pages (max_pagesxpage_size <= 8 MiB) |
| `--fuse-max-background N` | `..._FUSE_MAX_BACKGROUND` | 256 | kernel max_background; 0 = libfuse default |
| `--fuse-congestion-threshold N` | `..._FUSE_CONGESTION_THRESHOLD` | 192 | kernel congestion threshold |
| `--fuse-read-threads N` | `..._FUSE_READ_THREADS` | 8 | FUSE reader threads |
| `--fuse-read-spin-us US` | `..._FUSE_READ_SPIN_US` | 50 | reader poll window after each request before sleeping; 0 disables; must be <= 1000000 |
| `--fuse-process-threads N` | `..._FUSE_PROCESS_THREADS` | -1 | FUSE worker threads; -1 = libfuse default |
| `--fuse-process-thread-queue-depth N` | `..._FUSE_PROCESS_THREAD_QUEUE_DEPTH` | 2 | per-thread queue depth |
| `--[no-]keep-cache` | `..._KEEP_CACHE` | false | retain page cache across close/open |
| `--[no-]direct-read` | `..._DIRECT_READ` | true | receive reads into FUSE buffer |
| `--[no-]direct-write` | `..._DIRECT_WRITE` | true | write-only direct-IO + parallel writes |
| `--[no-]fast-write-only` | `..._FAST_WRITE_ONLY` | false | on kernels without `DIRECT_IO_ALLOW_MMAP`, override the coherent cached-write-only default when readable handles use the page cache, accepting stale or zero-filled already-open cached readers |
| `--[no-]buffered-append` | `..._BUFFERED_APPEND` | false | accept ordinary `O_APPEND` callbacks up to 256 KiB locally; ordered per-handle server-EOF delivery, one 256 KiB staging group plus one flight, at most 16 workers; `O_SYNC`/`O_DSYNC`/`O_DIRECT`/oversize stay strict; fsync/close drain and report. Any other op on the mount runs `settle_deferred_writes`, which holds the handle's next append until the server answers |
| `--[no-]kernel-writeback-cache` | `..._KERNEL_WRITEBACK_CACHE` | true | request FUSE writeback cache; default direct-write auto-disables this request unless explicitly supplied, and activation requires kernel capability negotiation |
| `--[no-]clone-fd` | `..._CLONE_FD` | true | clone /dev/fuse per read thread |
| `--[no-]foreground` | `VBAURFS_CLIENT_FOREGROUND` | true (no-op) | deprecated; the client always runs foreground, daemon mode unsupported |
| `--benchmark MODE` | `..._BENCHMARK` | "" | synthetic RPC benchmark: upload/download |
| `--benchmark-mib MIB` | `..._BENCHMARK_MIB` | 256 | benchmark transfer size |
| `--benchmark-chunk BYTES` | `..._BENCHMARK_CHUNK` | 8 MiB | bytes per benchmark RPC |

Semantics not visible in the defaults column:
- `--fuse-read-threads 0` = libfuse auto (`min(8, nproc)`); `--fuse-process-threads -1` = the libfuse default split (`max(1, nproc)`); queue depth must be > 0. `--fuse-max-background 0` and `--fuse-congestion-threshold 0` mean "libfuse default".
- `--mount` is validated with CLI11's `ExistingDirectory` check. `--readdir-cache` is a bool VALUE option (`--readdir-cache true|false`, no `--no-` variant); the boolean toggles above are `--x` / `--no-x` flag pairs. `--dump-config` is not configurable via env/config.
- `fuse_read_threads` defaults to 8; together with the sequential direct-read fall-through to the prefetch path and prefetch depth 2 it took cross-host single-stream reads from 1.58 to 2.83 GB/s (see CHANGELOG).
- The 2 MiB tail profile is a workload configuration, not a default change. The QD32 write profile explicitly uses `--write-max-in-flight 32` and `--fuse-read-threads 4`: 32 asynchronous RPCs per handle and four FUSE readers for that profile, not the global defaults of 128 and 8.
- `--fuse-read-spin-us` defaults to 50; values above 1000000 are rejected with `std::invalid_argument`. With 8 reader threads it keeps a synchronous single stream on one hot reader (see sec. 7 `fuse_cfg` notes and CHANGELOG for the measured effect).

### 7.9 Synthetic benchmark mode

`--benchmark upload|download` (the only accepted modes) skips FUSE and server
filesystem syscalls but uses the full connection pool, framing, scheduler, and
response path; it runs AFTER `RemoteFilesystem` construction (pool warmed,
Hello exchanged) and exits before any FUSE state is touched. `--benchmark-mib`
becomes `bytes = mib * 1048576` (overflow-guarded), split ceil-wise into
`--benchmark-chunk` RPCs (`1 <= chunk <= min(kMaxPayloadSize, UINT32_MAX)`;
default 8 MiB). Upload sends `BenchmarkSink` RPCs with an *uninitialized*
`RawByteBuffer` as the zero-copy suffix (the server discards the payload after
a metric count). Download sends `BenchmarkSource{size}` and receives into a
sink via `request_into`, asserting `received == chunk` per RPC (short reply ->
`RpcError(EIO)`); the server serves bytes from one static zeroed 16 MiB
buffer shared process-wide. It prints a header line and one CSV data line
`mode,bytes,chunk_bytes,seconds,mib_per_second` (seconds `%.6f`,
MiB/s `%.3f`; a zero-duration transfer reports `0.0`).

---

## 8. Connection Pool (`connection_pool.cpp`)

### 8.1 ClientConnection

Each pooled TCP connection owns: the fd; a reader thread; a sender thread; a
`_pending` vector of `(request_id, state)` behind `_pending_mutex`; an
`_outbox` vector of queued `OutboundRequest`s behind `_outbox_mutex` +
`_outbox_cv`; atomic `_in_flight` and `_reserved` counters; a
`_last_used_ns` timestamp; a `_track_last_used` gate (set from
`idle_timeout_ns != 0` at connect; idle pruning relies on it); a `_broken`
flag; and a `_sending` flag that claims active send ownership. `load() = _in_flight + _reserved`.
`_pending` and `_outbox` start reserved at 64 and grow in +16 steps.
`OutboundRequest` carries no status field - the sender passes literal 0. The
constructor spawns the reader THEN the sender with a guarded join/shutdown/
close on throw; the destructor runs `fail_transport(EIO, "connection
closed")`, joins both threads, and closes the fd.

**start_request_impl** throws `RpcError(EIO, "connection unavailable")`
immediately if the connection is broken (still decrementing the caller's
`_reserved` reservation). Otherwise it creates a shared `ClientRequestState`
(response buffer or caller sink + sink owner, done flag, cv, status/errnum,
metrics start time), appends it to `_pending` (bumping `_in_flight`,
saturating-decrementing `_reserved`), then sends. If the request has a
payload suffix of at most 64 KiB, `_outbox` is empty and `_sending` is false,
the caller claims `_sending` under `_outbox_mutex` and writes its own frame.
For a non-empty suffix it additionally requires `_in_flight == 1` on this
connection; because the current request was already counted, this excludes any
other outstanding request on that connection. Zero-payload requests retain the
original direct path. A non-empty suffix with another outstanding request on the
same connection is queued to the sender. Each queued request with a separate
suffix is sent as a standalone scatter/gather send; other requests may be batched. This
in-flight test is only a send heuristic: the sending claim and outbox ordering,
not that predicate, enforce wire order.
The direct caller writes its frame
with one non-blocking `sendmsg(MSG_DONTWAIT|MSG_NOSIGNAL)`
(`try_send_message`), using the scatter/gather form for a non-empty suffix, so
a full socket buffer never blocks the direct send. The suffix bound limits
the copy that a short write can require on the caller thread; larger requests
stay on the sender. Afterwards, under the lock, it clears
`_sending`; if nothing was written it inserts the request at the FRONT of
`_outbox` (requests queued while it held `_sending` were started after it),
and if only part of the frame was written it inserts an owned copy of the
unsent bytes there as a raw `frame_tail` entry, which must be the next bytes
on the wire and does not retain the caller's suffix buffer. It then
wakes the sender if `_outbox` is non-empty. Counters:
`transport.send.direct` (whole frame written) and
`transport.send.direct_deferred` (left to the sender). A write error runs
`fail_transport` (the waiter then reports the error) exactly as a
sender-thread failure would. Otherwise it enqueues an `OutboundRequest` on
`_outbox` and notifies the sender only on an empty->non-empty transition. An
outbox failure runs `fail_transport(EIO, "send enqueue failed")`.
`fail_transport` clears `_outbox` and always `notify_all`s `_outbox_cv`.

**sender_loop** releases `_sending` only if it claimed it for its previous
batch (on its first pass a caller may already hold it for a direct write on
the fresh connection), waits until `_outbox` is non-empty and no direct write
holds `_sending` (or the connection is broken), claims `_sending`, swaps out a
batch, and for each request: a `frame_tail` entry (always the first) is
written raw with a blocking writev;
plain requests are accumulated into `OutboundMessageView`s and flushed with one
`send_messages` (batched writev); a request carrying a zero-copy payload suffix
(only async/sync **WriteFH** bodies and **BenchmarkSink** payloads use this -
ReadFH's bulk is on the *response* side, direct-to-sink) first flushes the
accumulated views, then goes out alone via `send_message` to preserve
zero-copy, after which the suffix owner is released. Batch storage capacity is
retained across iterations (`reserve(64)` up front).

**reader_loop** reads a header, finds the matching pending entry by request_id
(scan + swap-with-back erase), refreshes `last_used` **before** decrementing
`_in_flight`, then reads the payload - directly into the caller's sink if one
was installed and it fits (`direct_to_sink`), else into an owned
`RawByteBuffer` (`resize_uninitialized`). A response larger than the sink is
fully drained in 64 KiB stack chunks (`kDiscardChunk`, to keep the stream in
sync) and only THEN completed with `EOVERFLOW` ("response payload exceeded
direct buffer"). Error taxonomy: unknown request_id -> waiter untouched,
`fail_transport(EPROTO)`; response opcode != request opcode -> waiter `EPROTO`
+ `fail_transport(EPROTO)`; mid-payload disconnect -> waiter `EIO` +
`fail_transport(EIO)`. A clean EOF at a header boundary calls
`fail_transport(EIO, "server disconnected")`, completing pending waiters with
`EIO`.

**fail_transport** (idempotent): sets `_broken`, `shutdown(SHUT_RDWR)`, drains
`_outbox`, and completes every pending request with the given errno. Waiters are
woken before metrics are emitted.

Request completion (`_wait_for_request_completion`) spins ~128 times checking
the done flag before falling back to the mutex/cv wait, then throws
`RpcError(errnum or status, message)` on failure.

### 8.2 ConnectionPool

Configured by host/port, min/max connections, idle timeout (seconds -> ns,
overflow-checked with `std::invalid_argument` on wrap), and auth token; the
constructor validates `max_connections > 0` and `min <= max`, and generates
the 128-bit client instance id once (`getrandom(2)`, retried until nonzero -
valid means `high != 0 || low != 0`; it is reused verbatim on every pooled
connection). `warmup()` loops: prune broken connections -> return once
`slots >= min_connections` -> otherwise connect+handshake and push. Warmup
deliberately does not populate the thread-local connection cache and does not
count `_connecting`. Every `acquire()` outcome is metered
(`transport.acquire.tl_reuse|idle|new_connection|multiplexed`, plus
`mutex_wait_ns`/`wait_ns` summaries), and the thread-local fast path
unconditionally refreshes the connection's `_track_last_used`.

**acquire()** - the request dispatch entry point:
1. **Thread-local fast path:** reuse the calling thread's last connection (a `weak_ptr` + a pool-identity check) without taking the pool mutex, if it is live, non-broken, and `load() < 4` (`kThreadLocalConnectionMaxLoad`). This is the dominant path for back-to-back RPCs from one FUSE worker.
2. Otherwise take the pool mutex and prune (cadence and mechanics below).
3. Scan slots (skipping broken): the first `load()==0` connection is returned immediately; otherwise track the least-loaded.
4. If below `max_connections` (counting in-flight connects), open a new connection (outside the mutex), push it, and return it.
5. Else return the least-loaded existing connection (multiplexing).
6. Else park on a cv until a slot frees or there is room to connect. (The predicate deliberately excludes `_connecting>0` to avoid a busy-spin deadlock under a server outage; the connect-failure path notifies under the lock while the connect-success path notifies after unlocking.)

`reserve_slot()` bumps `_reserved` and marks the connection used BEFORE it is
given out, so a concurrent acquirer sees the load; every slow-path return
updates the thread-local cache. Idle pruning early-outs when the timeout is 0
(pruning disabled) or `slots <= min`, evicts only connections above min with
`load()==0` idle past the timeout, and is clock-backward safe; broken pruning
runs on every acquire, idle pruning only every 64th (`counter & 63 == 0`); both
drop the doomed `ClientConnection`s **outside** the pool mutex so their
destructors (which join the reader/sender threads) never run under it.

---

## 9. Server (`vbaurfs-server`)

### 9.1 Process model

`main`: parse CLI/config; optional `--dump-config` (prints the resolved
INI-style config with the raw `auth-token` value redacted to `""`, then
exits); reject `--auth-token` + `--auth-token-file` together (mutually
exclusive, `std::invalid_argument`) and load the token file if given;
parse+validate config; set TCP buffer sizes; register a `SIGINT`/`SIGTERM`
handler that sets a shutdown flag, and an `atexit` metrics dump (server side
only; the client dumps from `fuse_destroy_cb` instead); ignore `SIGPIPE`;
`umask(0)`; `realpath`-canonicalize the export root and require it to be a
directory (`S_ISDIR`, else `std::invalid_argument`); construct `ServerState`,
a `RequestExecutor` (worker pool), and a listening socket (backlog 128).

**Accept loop:** each iteration first reaps finished session threads
(`ThreadTracker`), then `poll`s the listen fd (200 ms) and accepts with
`accept4(SOCK_CLOEXEC)`. Transient accept errors
(`EMFILE`/`ENFILE`/`ENOMEM`/`ECONNABORTED`/`EPROTO`/`EPERM`) sleep
10 ms and continue rather than crash. A new socket is refused (closed) when the
authenticated-session set is at `max_sessions`, or when the pending-handshake
counter (a CAS-guarded slot decremented once the handshake resolves) is at
`max_pending_handshakes`. Each accepted socket is tuned and handed to a
**dedicated thread** which reads the handshake (per sec. 4.3: 5 s `SO_RCVTIMEO`
set before and cleared after), registers the client owner, adds the fd to the live
set (re-checking shutdown after taking its mutex), and runs `serve_client`. On
shutdown the loop closes the listen fd, `shutdown(SHUT_RDWR)`s every live
client fd (unblocking both recv and writev) and joins all threads.

The server uses **one receive thread and one sender thread per session** (not an
epoll/io_uring reactor); request execution is offloaded to a shared worker pool.

### 9.2 ServerState

Owns: canonical export root + its `O_PATH` fd; an atomic `_next_handle` and a
random `_handle_secret`; a sharded open-handle table; a sharded per-owner
handle-count map; a per-owner connection-count map; the path read cache; and the
syncfs coalescing state.

**Handle table:** 16 shards keyed by `Fibonacci-hash(handle) >> 60`
(`handle * 11400714819323198485 >> 60`), each a `shared_mutex` +
`unordered_map<u64, shared_ptr<HandleEntry>>` (shard maps pre-reserve 64
entries). Handle ids are `splitmix64(counter + secret)` (counter starts at 1,
results looped while 0; unguessable). A `HandleEntry` holds the fd (or a
`DIR*` for directories), the **original unsanitized client flags** (they
drive the `O_APPEND` write-vs-pwrite choice in writes), the owning client instance id,
and a packed atomic `state` = `closing bit (1<<63) | active_ops (low 63)`.
`create_handle_impl` forces `O_NOFOLLOW|O_CLOEXEC` on the confined open,
turns directories into `DIR*` via `fdopendir`, applies
`posix_fadvise(SEQUENTIAL)` to non-directory non-`O_WRONLY` opens, and reuses
`open_confined`'s `fstat` rather than statting twice.

**Leases:** `acquire_handle_lease` looks up the entry (owner-checked; wrong owner
or missing -> `EBADF`) and CAS-increments `active_ops` unless the closing bit is
set. The lease destructor decrements and, only if it drained the last op with
the closing bit set, wakes the closer. `release_handle` checks ownership,
**erases the entry from the map first** (so no new leases can form), then sets
the closing bit under the entry mutex, waits for `active_ops==0`, closes the
fd/DIR (no `posix_fadvise` at close: dirty-page writeback is left to the
kernel or an explicit fsync), and only LAST decrements the per-owner handle counter. The
disconnect sweep instead walks all 16 shards closing each of the owner's
entries and destroys the owner's counter outright (a zero connection count
guarantees no racers). `register_client_owner` has `bad_alloc` rollback that
keeps the connection count and the handle-slot counter consistent. This design
lets the hot path avoid a per-handle mutex while guaranteeing an fd is never
closed under an in-flight op.

**Per-owner handle cap** (`--max-handles-per-session`, default 4096, 0 disables):
a sharded per-owner counter is incremented before opening an fd (over-cap ->
`EMFILE` without consuming a descriptor) and decremented on release, guarded by
an RAII slot guard on the open path.

**Owner lifecycle:** connection count is tracked per client instance id; the
last disconnect for an owner sweeps and closes all its remaining handles (so a
crashed client can't leak server fds) and destroys its counter. POSIX lock
owner contexts are separately retained per `(ClientInstanceID, lock_owner,
st_dev, st_ino)` and swept for that client on final disconnect. They hold
independent proc-fd-reopened backend descriptions under the same per-owner
handle-slot cap, with identity checks and a nonoverlapping range mirror for
partial unlock and GETLK PID attribution. Closing the last ordinary handle
does not erase another open description's owner locks. Server restart loses
all contexts; locks are never remade automatically.

**Append gate lifecycle:** a mutex-protected map keyed by immutable backend
`(st_dev,st_ino)` records the active `{ClientInstanceID,handle,txid}`, original
offset, committed prefix, declared total, and in-flight state. The mutex is
not held while backend writes run or while another worker waits: contenders
receive `retry_before_write=1`. Partial backend writes advance only the actual
committed prefix. Release and final disconnect abort only matching unfinished
transactions; an in-flight operation must finish recording before its gate is
released, so cleanup cannot let a competing writer enter early.

**Path read cache:** for path-based `Read`, cached read-only fds keyed by the
resolved **local path alone** - the server runs as one identity, so per-path
permission state is credential-independent and no `(uid,gid)` component is
needed. 16 shards; capacity is enforced **per shard** (16 entries each, 256
total) with LRU eviction from the list front while at cap; TTL is 2 s **fixed
at insert** (not sliding). A miss opens `O_RDONLY|O_NOFOLLOW|O_CLOEXEC` plus
`posix_fadvise(SEQUENTIAL)`. A process-global generation counter is bumped by
mutating opcodes (`invalidate_path_read_cache`); a shard lazily clears itself
when it observes a newer generation. The generation is checked **twice** on
the miss path - before and after the open: a new fd opened across a mutation
is used for the request but NOT cached (`generation_races` metric); a cached
entry that raced a mutation is still reused unless TTL-stale. Cache hits skip
re-opening the path; the TTL bounds staleness from out-of-band
rename/unlink/replace of the path.

The exact invalidating opcode set (21): Mkdir, Unlink, Rmdir, Rename,
Truncate, Create, Write, WriteFH, SetXattr, RemoveXattr, Chmod, FChmod,
Chown, FChown, Utimens, FUTimens, Symlink, Link, Mknod, FAllocate,
CopyFileRange. Notably NOT included: `FTruncate` (same inode, safe), FSync,
FSyncDir, SyncFs, Flock, Release.
Opcodes absent from the table default to `{invalidates_cache=false,
class=Normal}` (value-initialized table entries; only an out-of-range
opcode index - already rejected by decode_message_header before dispatch -
would take the `{true,Normal}` fallback).

**syncfs coalescing:** `sync_export` uses a ticketed group-commit - at most one
`syncfs` runs at a time and all requests that arrived before it are satisfied by
that run, collapsing a burst of K concurrent SyncFs RPCs into ~1-2 syscalls
without weakening durability. Each completed run publishes its
`(covering-upto, errno)` into a 16-entry ring of recent completions; a waiter
reads the errno of the run covering *its* ticket (the entry with the smallest
`upto >= my_ticket`), so a later run's result never overwrites the errno a
covered waiter is about to read.

### 9.3 Read buffer pool

Read responses (`Read`/`ReadFH`) allocate from a global `ReadBufferPool` of
bucketed free lists (bucket sizes strictly ascending: 64 KiB, 256 KiB,
1 MiB+64 KiB, `kMaxReadRequestSize` = 8 MiB, `kMaxWriteSize+64KiB` =
8.0625 MiB; <= 128 buffers/bucket, ordering pinned by a `static_assert`) with
**first-size-fits** routing. Reads are capped at exactly 8 MiB and land in
the `kMaxReadRequestSize` bucket; only a max-size write payload (8 MiB data
plus its ~20 request fields) reaches the 8.0625 MiB tier. The 1 MiB tier
carries the same 64 KiB headroom so the default 1 MiB coalesced WriteFH frame
fits it rather than taking an 8 MiB buffer. Buffers are
single-owner `unique_ptr`s returned to the pool on destruction, threaded
through `ResponsePayload` -> `ResponseItem` -> the sender; oversized
requests allocate directly (with metric counters).
`PooledByteBuffer` serves **inbound request payloads** (the receive
loop/WorkItem): a 128-byte inline buffer covers small metadata requests
before falling back to the pool; response payloads never pass through it.

### 9.4 Request scheduling

`RequestExecutor` splits work across shards: `shard_count = max(4,
worker_count/8)`, each shard a `RequestExecutorShard` with its own worker
threads, a single bounded FIFO `WorkQueue`, and a per-session admission map. A
session is routed to a shard by `hash(session_ptr) % shard_count`.

Requests are classified for **admission control only** (not priority dequeue) via
a compile-time table:
- **Latency:** Hello, GetAttr, ReadLink, StatFs, Open, Create, Release, FGetAttr, StatX, StatXFH.
- **Bulk:** Read, ReadDir, ReadDirPlus, ReadDirFH, ReadDirPlusFH, Write, ReadFH, WriteFH, CopyFileRange, BenchmarkSink, BenchmarkSource.
- **Normal:** everything else (including unknown opcodes, which default to `{invalidates_cache=false, class=Normal}`).

Derived scheduler geometry: `per_shard_workers = max(1, workers/shards)`,
`per_shard_queue = max(1, max_queue_depth/shards)`, `per_shard_bulk =
max(1, (max_queue_depth*3/4)/shards)`, `session_depth = max(8,
max_queue_depth/8)`, and the receive loop's max submit batch =
`max(1, min(per_shard_queue, per_shard_bulk, session_depth))`.

Admission gates (spin 64 rounds then yield, repeated until admitted): total
queue depth < `per_shard_queue`; per-session depth < `session_depth`; and for
Bulk, `bulk_queued < per_shard_bulk`. `submit_batch` admits atomically per
batch - `queue_size + items <= cap` AND `session + items <= session_depth`
AND `bulk + count <= per_shard_bulk` - while single-item submits admit
independently. A single FIFO per shard means classification only reserves
capacity - it never reorders - so a bulk burst always leaves room for
latency/normal work. The default `worker_count = min(16, max(4,
2xhardware_concurrency))` and `max_queue_depth = worker_count x 64`. Each
shard's `WorkQueue` sleeps on an `eventfd` created with `EFD_SEMAPHORE` (the
response queue's eventfd deliberately is not semaphore-mode).

Workers dequeue in batches of up to 32 (`kWorkerBatchSize`; an idle worker
spins 256 rounds before parking on the eventfd), and `serve_request_batch`
runs in this exact order: dispatch each request (`dispatch_request`) ->
release the scheduler slots -> attempt the direct path for each eligible
response and otherwise enqueue it (sec. 9.6) -> bulk-decrement the session's
`active_workers`. Worker completion is published only after each response is
directly sent (including saving a partial tail), queued, or intentionally
dropped during session close. The receive loop bumps
`active_workers` by the batch size BEFORE `submit_batch` (rolled back with a
notify on submit failure) and greedily batches already-buffered messages
(`_try_recv_message`) into one `submit_batch` to amortize queue locking.
Session queue map entries are erased deterministically at session teardown
via `erase_session` on the same shard the hash routes to. Worker shutdown:
set `_stopping`, notify in a loop until no waiting workers remain, join,
clear.

### 9.5 dispatch_request

Applies **no** credential step (see sec. 5.4 - forwarded uid/gid are ignored);
switches on opcode to the matching handler, and on success bumps the
path-read-cache generation for mutating opcodes (sec. 9.2's 21-opcode set).
Exceptions map to a status exactly as in sec. 4.10 (`RpcError` -> errno,
`invalid_argument` -> `EINVAL`, other `std::exception` -> `EIO`,
`catch(...)` -> `EIO`); an unknown in-range opcode returns status `ENOSYS`
with an empty payload. Returns a `ResponseItem` `{request_id, opcode, status,
payload}` that echoes the request id verbatim.

### 9.6 Response path

Each session has a bounded `ResponseQueue` (capacity `max_queued_responses + 1`,
byte budget 64 MiB - but an empty queue admits unconditionally so a single
oversized response can never deadlock) backed by an `eventfd` for sleep/wake
(plain mode, not `EFD_SEMAPHORE`), a dedicated sender thread
(`serve_responses`), and a shared response-sending claim that excludes all
other writes to that session's socket.

Before using the ordinary queue, a worker calls `try_direct_response` for a
response whose payload is at most `kMaxDirectPayloadBytes` = 64 KiB. Under the
queue mutex it checks that the queue is empty and no direct-response tail is
pending, and atomically acquires the claim. This makes queue state, tail state,
and ownership one coherent admission decision; the queue mutex is not held for
the socket send. The worker emits the unchanged frame and status with one
nonblocking vectored send, carrying zeroed credentials just like the legacy
path. A complete direct write bypasses both response-queue insertion and that
queue's sleep/wake dispatch.

If the initial send writes only a prefix, the remaining bytes, including any
unwritten header bytes, are moved into the session's one saved direct-response
tail before the worker releases the claim. The sender acquires the claim and
flushes that tail before dequeuing any later response. Thus a partial frame's
continuation cannot be interleaved with a later queued frame, including strict
32-byte-header/body boundaries. If the initial nonblocking send makes no
progress, it returns `WouldBlock`, no wire bytes were written, and the original
response proceeds unchanged through the ordinary bounded enqueue path,
including its 10-second deadline. A payload larger than 64 KiB, a nonempty
queue, a pending tail, or a contended claim likewise uses the ordinary path.
A direct-send transport exception closes the session through
`close_client_session(true)` as the legacy sender's send-error path does.

For ordinary queued responses, the sender greedily appends while `count <
max_send_batch_messages` AND `bytes < max_send_batch_payload_bytes` - the byte
check happens BEFORE the append, so a batch may overshoot the byte cap by at
most one message - and emits the batch with one `send_messages` (batched
writev). It holds the claim over its owned local response and the empty-queue
recheck, so that response cannot race a direct worker. Before parking, it sets
the sleep state while claimed, releases the claim, waits on the eventfd, and
cancels the sleep state on wakeup; a second claimed dequeue closes the
pre-release enqueue window. Worker completion is published only after every
response is directly sent (including saving its partial tail), queued, or
intentionally dropped during close.

`close_client_session` remains idempotent (closing-flag exchange), always wakes
the eventfd, and `shutdown(SHUT_RDWR)`s the socket only when asked.
`serve_client` waits for `active_workers==0` before joining the sender (via
`close_and_join(false)`, which lets queued responses and any saved tail drain
to a half-closed reader); an errored receive path logs "client session ended:
..." to stderr. The protocol version, frame encoding, response status,
credential fields, queue limits, and deadline behavior are unchanged.

### 9.7 Server CLI options, env vars, defaults

| Option | Env | Default | Meaning |
|---|---|---|---|
| `--export PATH` (required) | `VBAURFS_SERVER_EXPORT` | - | directory to export (must exist) |
| `--listen HOST:PORT` | `VBAURFS_SERVER_LISTEN` | 127.0.0.1:9900 | listen endpoint |
| `--workers COUNT` | `VBAURFS_SERVER_WORKERS` | min(16,max(4,2*ncpu)) | worker threads |
| `--read-only / --read-write` | `VBAURFS_SERVER_READ_ONLY` | false | reject every mutating opcode server-side with EROFS (docs/posix.md P-15) |
| `--tcp-send-buffer BYTES` | `..._TCP_SEND_BUFFER` | 4 MiB | SO_SNDBUF; 0 = OS default |
| `--tcp-recv-buffer BYTES` | `..._TCP_RECV_BUFFER` | 4 MiB | SO_RCVBUF; 0 = OS default |
| `--max-queued-responses COUNT` | `..._MAX_QUEUED_RESPONSES` | 512 | per-session response queue cap (<= 1,048,576) |
| `--max-send-batch-messages COUNT` | `..._MAX_SEND_BATCH_MESSAGES` | 32 | responses per socket batch (<= 65,536) |
| `--max-send-batch-payload-bytes BYTES` | `..._MAX_SEND_BATCH_PAYLOAD_BYTES` | 8 MiB | batch payload target |
| `--max-pending-handshakes COUNT` | `..._MAX_PENDING_HANDSHAKES` | 128 | unauthenticated sockets awaiting handshake |
| `--max-sessions COUNT` | `..._MAX_SESSIONS` | 4096 | concurrent authenticated sessions |
| `--max-handles-per-session COUNT` | `..._MAX_HANDLES_PER_SESSION` | 4096 | open handles per owner; 0 disables |
| `--auth-token TOKEN` | `VBAURFS_SERVER_AUTH_TOKEN` | "" | required token (visible in argv) |
| `--auth-token-file PATH` | `VBAURFS_SERVER_AUTH_TOKEN_FILE` | "" | 0600 token file |
| `--insecure-no-auth` | `VBAURFS_SERVER_INSECURE_NO_AUTH` | false | allow no token (trusted env only) |
| `--config PATH` | `VBAURFS_SERVER_CONFIG` | - | INI/TOML config |
| `--dump-config` | - | - | print resolved config (token redacted) and exit |

Validation rejects: 0 workers, negative buffer sizes, queue/batch values that
are 0 or over their documented caps (`--max-queued-responses` <= 1,048,576,
`--max-send-batch-messages` <= 65,536; both also reject 0, as does
`--max-send-batch-payload-bytes`), and a missing token unless
`--insecure-no-auth`. **`--max-send-batch-payload-bytes` (beyond 0),
`--max-pending-handshakes`, `--max-sessions`, and `--max-handles-per-session`
have NO upper cap** (only > 0 / >= 0 as documented). The config file is INI
(`CLI::ConfigINI`), options `always_capture_default`, `--dump-config` prints
`config_to_str(true, false)` with `redact_config_auth_token` applied, and
CLI11 precedence is CLI > env > config file.

---

## 10. Metrics (`metrics.cpp`)

Opt-in, default-off observability. The hot path is header-inlined and gated on a
single read-only global bool `detail::g_metrics_enabled`; disabled, every entry
point is a predict-not-taken branch and a no-op.

**Enablement (env vars):**
- `VBAURFS_METRICS` - enabled only for an exact match of `1`, `true`, `TRUE`, `yes`, `YES`, `on`, `ON` (mixed case like `True` is not accepted). Read once at dynamic-init into the global const.
- `VBAURFS_METRICS_FILE` - if set, each snapshot is `fopen(path,"a")`-appended then closed; unset -> stderr. `fopen` failure prints a warning and skips (no stderr fallback).
- `VBAURFS_METRICS_INTERVAL_SECONDS` - parsed with `strtoull` base 10 requiring full-string consumption: empty/unset/garbage -> 0 = disabled, but `strtoull` still accepts leading whitespace and a `+`/`-` sign (`-1` wraps to `ULLONG_MAX`, which the code then clamps to the 86400-second maximum, so `-1` behaves as a 24-hour interval; overflow saturates to `ULLONG_MAX` and clamps the same way). >0 starts a background reporter thread (only when metrics are enabled) that dumps every interval; 0 (default) -> snapshots only at shutdown.

**Model:** a lazily-constructed `MetricRegistry` singleton with 32 shards
(`hash(name)%32`; `std::hash<string_view>`). Two metric kinds:
- **Counter** - a `uint64_t` accumulated with `fetch_add(relaxed)` (`metric_count`, default increment 1).
- **Summary** - `{count, total, min, max}` initialized to `0/0/UINT64_MAX/0`, updated lock-free (CAS loops for min/max, `fetch_add` for total, all relaxed, then a release `count.fetch_add(1)` last so a non-zero count seen by the dumper guarantees the other fields are merged). Mean is derived by consumers as `total/count`. There are **no percentiles/histograms** despite the name - and the dump's skip-`count==0` rule is what keeps the `UINT64_MAX` min sentinel out of output. `metric_observe` and `MetricTimer` (RAII latency, `steady_clock`) feed summaries.
- **Process rows** - each snapshot first samples `getrusage(RUSAGE_SELF)` and `/proc/self/status`. CPU time (`process.cpu.user_us`, `process.cpu.system_us`, microseconds) and context switches (`process.ctx_switches.voluntary`, `.involuntary`) are emitted as `counter` rows; `process.rss_bytes` (VmRSS), `process.rss_peak_bytes` (VmHWM) and `process.threads` are emitted as `gauge` rows with the same `count,total,min,max` shape (`1,v,v,v`). Each group is omitted if its source cannot be read. They are not registry metrics and cost nothing between dumps.

**Name registration** avoids repeated allocation and a global lock three ways:
each name string is allocated once (the shard map key is a `string_view`
aliasing the owned `RegisteredCounter/Summary::name`); 32 shard mutexes replace
one global lock; and 16-slot thread-local pointer caches (keyed by the string
literal's address, **round-robin eviction**) let hot literal callsites skip the
shard mutex entirely after first use - only the `const char*` overloads benefit;
the `std::string` overloads always take the shard-mutex path.
`metric_name_for_opcode(prefix, opcode, suffix)` is cached per (prefix,suffix)
pair in a thread-local `deque` (stable addresses) whose entry eagerly
precomputes names for ALL `Opcode::_Count` opcodes plus an `unknown` name (used
for out-of-range indices); match tests pointer-compare the captured literal
pointers first and fall back to full string compare.

**Reporter thread:** started only when metrics are enabled AND
`VBAURFS_METRICS_INTERVAL_SECONDS` > 0; it waits on a condition variable with a
`_stopping` predicate between dumps. `VBAURFS_METRICS_FILE` set-but-empty
behaves as unset (stderr). **Dump sites:** the client dumps only from
`fuse_destroy_cb` (there is no client `atexit`); the server registers `atexit`
dump on its graceful-shutdown path; the registry destructor also dumps, and the
public `metric_dump()` gates on the enabled flag and catches registry
exceptions itself (printing a message WITHOUT self-disabling). `dump()` holds
one `_dump_mutex` across the entire `fopen`/`fprintf`/`fclose` cycle (>=3
callsites can race) and holds each shard's mutex while snapshotting it, so
rows never tear.

On any exception, counter()/summary()/reporter paths disable the registry
once (CAS + a stderr message) so a metrics fault can never tear down a
healthy session; destructor dumps report separately.

Beyond the example families listed above, the code also emits:
`client.metadata_negative_cache.*`, `client.xattr_negative_cache.*`,
`client.fuse.{direct_write_handles,direct_io_handles}`,
`client.fuse.open_mode.{writer_cached,reader_direct,identity_fetched}`,
`client.rpc.<Op>.{request_bytes,direct_response_capacity}`,
`transport.{outbox,pending,pool,send,start_request}.*`,
`server.request.<Op>.worker_ns`, and `server.{benchmark,read,write,session}.*`.

Metric name surfaces (examples): `client.fuse.<op>.latency_ns`,
`client.rpc.<Op>.{requests,latency_ns,response_bytes,errors}`,
`client.read.*` / `client.write.*` / `client.metadata_cache.*`,
`transport.acquire.*` / `transport.request.<Op>.*` / `transport.sender.*`,
`server.dispatch.<Op>.{requests,latency_ns,response_bytes,errors}`,
`server.syscall.*`, `server.scheduler.*`, `server.response.*`,
`server.read_buffer_pool.*`, `server.path_read_cache.*`.

Direct client reads larger than 512 KiB use independent 512 KiB request sinks,
with at most four requests in flight. Requests drain in index order while
preserving the short-read, error/retry, and read-cache generation behavior.
`client.read.async_batches`, `client.read.async_requests`, and
`client.read.async_ready_before_wait` expose use of this path. For these calls,
`client.rpc.ReadFH.latency_ns` is issue-to-ordered-retirement latency: a
completed later reply can include time spent draining earlier siblings.
`transport.request.ReadFH.latency_ns` remains the transport reply-arrival time.

Each remote handle has a one-way read-engagement latch. It is set before any
cached file data is accepted or read/prefetch RPC is issued, and is never reset
during the handle lifetime. Alias invalidation may avoid locking a handle that
has never entered a read path; any handle that has read remains subject to the
full lock-and-invalidate behavior. The `client.write.alias_invalidation.scanned`
and `.handle_locks` summaries count invalidation calls and accumulate the
handles examined or locked, while the `client.write.alias_invalidation.never_read_skipped`
counter accumulates the handles skipped by this invariant.
`client.write.alias_invalidate_ns` records the invalidation duration.

The direct-response path adds these opt-in metrics. Initial frame counters are
per opcode; saved-tail completion is global because the sender owns a raw byte
tail, not the original `ResponseItem`.

| Metric | Meaning |
|---|---|
| `server.response.<Op>.direct_frames` | Initial nonblocking frame attempts classified `Sent` or `Partial`; `WouldBlock` and exceptions are not included. A partial frame counts here even if its peer subsequently disconnects. |
| `server.response.<Op>.direct_partial_frames` | Initial frame attempts classified `Partial`, including both later-drained and disconnected partial frames. |
| `server.response.<Op>.direct_would_block` | Initial sends that made no wire progress; the unchanged response uses the ordinary bounded queue. |
| `server.response.<Op>.direct_send_errors` | Exceptions on a direct attempt that closed the session. |
| `server.response.direct_send_ns` | Summary of the initial attempt and, when partial, capture of its saved tail. |
| `server.response.direct_tail_frames` | Successfully and fully flushed saved direct-response tails; this is not a count of all partial prefixes. |
| `server.response.direct_tail_ns` | Summary of saved-tail drain time in the dedicated sender. |

`server.response.enqueued` counts responses that complete the enqueue/deadline
checks without observing session close, excluding direct responses. A successful
insertion that races close before the closing-flag check may therefore be omitted.
Direct-send metrics distinguish the fast path rather than inflating or
substituting for the ordinary queued-response count.

---

## 11. Tools

Shared conventions across the shell tools:
- **Binary discovery:** `VBAURFS_BUILD_DIR` overrides; else `VBAURFS_BUILD`/`BUILD` (default `release`) selects `./build` vs `./build/<build>`; `VBAURFS_CLIENT` / `VBAURFS_SERVER`(`_BIN`) override full paths. The sweeps use relative `./build`.
- **Auth token:** `param-sweep.sh` takes `VBAURFS_TOKEN`/`--auth-token`; it auto-generates 16 random bytes as 32 hex chars (`od -An -N16 -tx1 /dev/urandom | tr -d ' \n'`) when neither is set. `concurrency-sweep.sh` NEVER generates - with no token it passes no `--auth-token` at all. `benchmark.sh` uses no token (already-mounted tree); `test-malformed-frame.sh` uses its own hardcoded token. Generated tokens go to the server via `VBAURFS_SERVER_AUTH_TOKEN` (env), to a mounting client via `VBAURFS_CLIENT_AUTH_TOKEN`, to a benchmark client via `--auth-token` (argv).
- **Output root:** `build/benchmarks/`: `benchmark.sh` defaults to `<ts>`; `param-sweep.sh` to `paramsweep-<ts>`; `concurrency-sweep.sh` to `sweep-<ts>`; `<ts>` is `date -u +%Y%m%dT%H%M%SZ`. Every run writes a `run-context.txt` (timestamp, `uname -a`, and tool-specific configuration/metadata, plus `git_commit` where supported). Param-sweep and concurrency-sweep include a `defaults=` line; benchmark.sh writes individual option values and CSV semantics.
- **Server readiness:** grep the server log for the `exporting` banner (the server prints it once listening).
- `require_positive_int` regex `^[1-9][0-9]*$`; validation errors exit 2, runtime failures exit 1 (or record failed rows).

### 11.1 `tcp-throughput` (C++, standalone)

Raw TCP bandwidth ceiling, independent of the vbaurfs protocol (re-implements its
own BE helpers, endpoint parse, and framing; links no vbaurfs objects; installed
to `$(PREFIX)/bin`). Its own 16-byte header, all big-endian: `u32 magic @0
(= 0x54435042 'TCPB')`, `u32 mode @4` (a four-byte field; 1=upload /
2=download), `u64 bytes @8`. Upload: client sends header + N bytes (buffer
pre-filled `0xa5`); server reads N (its buffer reads into `0x5a`-filled
memory) then replies an 8-byte BE ack = N, which the client verifies
("missing upload ack"/"bad upload ack"). Download: client sends header;
server writes N bytes; client reads them (no ack). Sets `TCP_NODELAY` +
4 MiB SO_SND/RCVBUF on the client-connected socket, listener, and each accepted socket; listen backlog
16 with `SO_REUSEADDR`; server loops forever and keeps accepting after a
failed client (logs "client failed: ..." to stderr). All I/O uses
EINTR-retried read_exact/write_exact helpers with EOF-vs-error distinction.
Client timing starts after sending the header and INCLUDES waiting for the
upload ack.

CLI: `--server|--client` (exactly one); `--listen|--connect HOST:PORT`;
`--mode upload|download` (client); `--bytes N` **or** `--mib N` (both may be
given - last one wins); `--chunk BYTES` (default 1 MiB); `-h/--help` (exit 0).
Ignores SIGPIPE. No env vars. Client prints a CSV header line plus one data
row `mode,bytes,seconds,mib_per_second` (`%.6f` seconds, `%.3f` MiB/s); the
server prints only one listening line to stderr. Exit 0 on success; exit 2
for exceptions raised after argument parsing (validation/sockets/transfer,
with usage); **argument-parse errors throw uncaught from the parse loop** and
terminate via `std::terminate`/abort.

### 11.2 `microbench` (C++, links common)

In-process CPU microbenchmark of the serialization/framing hot paths - no network
or filesystem beyond an `AF_UNIX` socketpair with an embedded echo thread. No CLI
args, no env vars; all iteration counts are compile-time. Eight sub-benchmarks in
order: `serialize_stat_roundtrip`, `serialize_statvfs_roundtrip`,
`serialize_statx_roundtrip`, `resolve_export_path`,
`buffer_writer_reader_string+ints` (each 10M iters);
`send_recv_header_roundtrip` (500k; the internal bench is named
`bench_send_recv_header_roundtrip` but deliberately bypasses ConnectionPool,
printing under this name), `send_messages_batch_8` (50k iters x 8 msgs =
400k total ops), `send_messages_batch_32` (20k x 32 = 640k). The socketpair
payloads are fixed literals - 8 bytes `{1..8}` for the roundtrip and 4 bytes
`{1,2,3,4}` per batched message; the batch benches construct their
`BufferedSocketReader`s once per socketpair outside the timed loop. The echo thread reads a 32-byte header
with `MSG_WAITALL` (`payload_size` at offset 20), drains the payload in
64 KiB chunks, echoes the header back with `MSG_NOSIGNAL`, and on a short
recv silently breaks and closes the fd. A socketpair setup
failure prints `perror` and records a `failed` row. CSV to stdout with header
`benchmark,seconds,ops_per_sec,total_ops,completed_ops,status`; row format
`%s,%.9f,%.0f,%.6f,%.6f,%s`. `status` is `ok`/`failed`; a sub-benchmark fails if
I/O fails or completed!=expected. `main` returns 0 iff nothing failed, else 1.

### 11.3 `benchmark.sh`

Repeatable filesystem workload suite over an **already-mounted** vbaurfs path
(does not start server/client), optionally also against a `--local` baseline.
`bash`, `set -euo pipefail`. Options: `--mount PATH` (required), `--local PATH`,
`--output DIR` (default timestamped), `--size-mb N` (256), `--small-files N`
(1000), `--random-reads N` (1024), `--concurrency N` (4), `--seed N` (time-based,
default `((date +%s%N) ^ $$) & 0x7fffffff`; accepts 0 via `^[0-9]+$`), `-h`/`--help`.
Requires GNU `stat` (probed with `stat --printf='' /`, falling back to
`/usr/bin/stat`, else exit 2). Workloads (per suite, in a scratch subdir
`<tree>/.vbaurfs-bench-$$-<suite>` INSIDE the tested tree, `rm -rf`ed via a
trap on EXIT): `sequential-write` (`dd bs=1M conv=fsync` + size verify),
`sequential-read`, `random-read-4k` (per-offset `dd bs=4096 count=1 skip=`),
`concurrent-read` (N parallel full reads), `small-file-create` (`file-%d.txt`
files containing `vbaurfs benchmark file %08d\n`, count-verified with `find
-maxdepth 1`), `small-file-stat`, `directory-scan`. Dependent workloads are
recorded `skipped` (zero-seconds rows) when a prerequisite fails.

Output `results.csv` header:
`suite,workload,bytes,items,seconds,mib_per_second,items_per_second,status,reason`.
Semantics: metadata/count workloads use `bytes=0` (judge by `items_per_second`);
an `ok` row with `bytes=0` records `mib_per_second=0` (not -1); failed/skipped
rows set rate fields to `-1` and fill `reason` (commas->semicolons,
newlines->spaces). `random-read` reports `bytes = random_reads x 4096`;
`concurrent-read` reports `file_bytes x concurrency`. Also writes
`run-context.txt` (timestamp, uname, all option values, CSV column legend and
semantics notes, `git_commit` + changed-path count). Exit 1 if any workload
failed, 2 on arg/precondition errors, else 0. Random offsets use `RANDOM`
seeded by `--seed`, `block = ((RANDOM<<16)^RANDOM) % max(1, file_bytes/4096)`.


### 11.4 `param-sweep.sh`

Sweeps client FUSE tunables. One persistent server exporting a per-run work dir; a
cold-read fixture created once server-side; per config x rep it mounts fresh ->
fsync'd sequential write -> cold sequential read -> unmount (remount-per-rep forces
cold reads). Phases: `factorial` (2^4 booleans: direct_read, direct_write,
kwb_cache, keep_cache) and `ofat` (one-factor-at-a-time over read_ahead, prefetch,
write_coalesce, write_inflight, max_pages, read_threads). It mirrors the client
defaults (`D_RA=0, D_PF=2, D_WC=1048576, D_WMIF=16, D_MP=512, D_RT=8`; booleans
`direct_read=1 direct_write=1 kwb_cache=1 keep_cache=0`) - these must match
`client.cpp`. Options: `--client`, `--server-bin`, `--listen` (default
`127.0.0.1:19920`), `--output`, `--size-mb` (128), `--reps` (3), `--phase`
(`factorial|ofat|both`), `--auth-token`, `-h`. Each config's client flags include
the boolean `--[no-]direct-read/-write/-kernel-writeback-cache/-keep-cache` plus
the six numeric knobs, `--server --mount --foreground`. Statuses per row:
`ok/write_failed/read_failed/mount_failed` (mount_failed rows record -1/-1).
The factorial phase nests the four booleans dr->dw->kwb->kc (label
`dr${dr}_dw${dw}_kwb${kwb}_kc${kc}`); OFAT level lists are: read_ahead =
0/512 KiB/1/2/4/8 MiB (with direct_read forced OFF), prefetch = 0 1 3 6 12 (also
direct_read OFF), write_coalesce = 1/4/8 MiB, write_inflight = 1 2 4 8
16 32, max_pages = 256 512 1024 2048, read_threads = 1 4 16 64 128 (the last
four with direct_read ON). The script deliberately uses `set -uo pipefail`
WITHOUT `set -e` so a bad config is recorded, not fatal. Waiting: server
readiness 60 x 0.25 s on the `exporting` banner; mount readiness 80 x 0.25 s
(`mount` grep + kill -0); client-exit 40 x 0.1 s then SIGKILL. The cold-read
fixture is `$export/seqread_fixture.bin` (dd bs=1M count=$size_mb + sync), the
write file is `write-$$.bin`, and rates are computed via awk `%.3f`. The
cleanup trap unmounts with a HARDCODED `fusermount3`, TERM/KILLs the server, and removes the work dir.

Output `results-raw.csv` header:
`phase,param,label,direct_read,direct_write,kwb_cache,keep_cache,read_ahead,
prefetch,write_coalesce,write_inflight,max_pages,read_threads,rep,write_mibps,
read_mibps,status`. OFAT read-related sweeps force `--no-direct-read`. Also writes
`run-context.txt` (incl. a full `defaults=` echo) and `sweep.log` (tee'd). This
CSV is the input to `analyze-param-sweep.py`.

### 11.5 `concurrency-sweep.sh`

Concurrency scale sweep of the client **`--benchmark`** RPC path (not the mount)
against an already-running server. For each level in `--levels` (default
`"1 2 4 8 16"`) and mode in `--modes` (default `"upload download"`), it launches N
parallel `vbaurfs-client --benchmark <mode> --benchmark-mib <N> --benchmark-chunk
<bytes>` processes (default levels `"1 2 4 8 16"`, modes `"upload download"`)
and computes per-client and aggregate MiB/s from the wall-clock span (first
launch -> last finish, `date +%s%N`). Options: `--server HOST:PORT` (required),
`--output`, `--per-client-mib` (128), `--chunk` (4194304), `--levels`,
`--modes`, `--client`, `--auth-token`, `-h`. Parses `tail -n 1` of each
client's stdout, requiring `mode,bytes,chunk_bytes,seconds,mib_per_second`
with the matching mode label. Each level runs in a tmp subdir
`.concurrency-<mode>-<conc>-$$` (name chars sanitized to `[A-Za-z0-9_.-]`)
with per-client `.out`/`.err` capture; failed clients' stderr is echoed with
an `    ERR ` prefix. Outputs `aggregate.csv`
(`mode,concurrency,per_client_mib,chunk_bytes,total_mib,wall_seconds,
aggregate_mib_per_second,status,completed_clients,completed_mib`) and
`per-client.csv`
(`mode,concurrency,client_index,mib,chunk_bytes,seconds,mib_per_second,status`;
failed rows = `mode,conc,idx,-1,chunk,-1,-1,<status>`), plus `run-context.txt`
(incl. a `defaults=` doc line). Aggregate throughput divides
`completed_mib` (successful clients x per_client_mib - NOT `total_mib`) by the
wall span; a level is `failed` if any client rc!=0 or `completed_clients !=
concurrency`. Exit 1 iff any level failed, 2 on validation.

### 11.6 `analyze-param-sweep.py`

Python 3 (stdlib only) post-processor for `param-sweep.sh`'s `results-raw.csv`.
One positional arg (CSV path, default `results-raw.csv`); no flags/env.
Validates the 16 required columns (every results-raw.csv column EXCEPT
`status`; missing -> stderr + exit 2). Drops rows with no valid metric (a
metric is valid only if it parses as a finite float >= 0); warns per-metric
with counts on partial rows; no valid rows -> prints "no rows with valid
metrics" to **stdout** and exits 1. An unreadable CSV raises an unhandled
traceback (exit 1) - no explicit open-error handling. For read and write
throughput separately (a `[READ]` section always precedes `[WRITE]`):
factorial boolean **main effects** (`mean(bit=1) - mean(bit=0)` over
per-config medians; skipped with a warning when a bit has configs on only one
side; a completeness self-check expects all 16 = 2^4 configs and warns with
up to 8 missing bitstrings) with best/worst combos; OFAT per-level **median
curves** (levels grouped as ints; non-numeric levels skipped with a warning)
and sensitivity `swing = max - min`; and a combined parameter rank by
|effect|/swing, tagged `(bool)`/`(numeric)` (`  1. direct_read
|delta|=  123.4 MiB/s   (bool)` style lines). Median across reps suppresses
outliers. Prints a banner-delimited (`=` x 64) human-readable report to
stdout; warnings to stderr.

### 11.7 `test-malformed-frame.sh`

Regression guard proving `dispatch_request`'s catch-chain turns a decode failure
into an `EIO` reply instead of crashing a worker. `bash`, `set -euo pipefail`,
invoked by `make test-malformed-frame`/`check`. Env: `VBAURFS_SERVER` (default
`./build/vbaurfs-server`), `VBAURFS_TEST_PORT` (default a free ephemeral port via
inline Python), `VBAURFS_TEST_ROOT` (default `.test-output`). Starts the server
with `--auth-token-file`, waits for `exporting`, then an inline Python client
implements the wire protocol by hand (`struct` formats: header `>IHHQiIII`,
handshake `>IHHQQI`, ack `>IHH`; magic `0x56424155`/`0x56424148`, version 18):
first three handshake-rejection probes on separate connections (version
mismatch -> ack status 1, wrong token -> ack status 2, bad magic ->
close-without-ack), then on the main connection handshake -> send a valid
`Hello` (expect status 0) -> send a `GetAttr` with **zero
payload** (too short to decode) and assert the reply status is **5 (EIO)** ->
sleep 0.5 s and confirm the server process is still alive (`kill -0`). The
token is the hardcoded string `malformed-frame-shared-secret` in a 0600 file;
the wire uid/gid are the real `id -u`/`id -g` of the invoking user; the client
uses a 5 s connect timeout then 2 s for everything else; the reply status is
read as a big-endian **int32** from header bytes `[16:20]`; the handshake ack
check asserts BOTH magic == `0x56424148` AND status == 0; the handshake uses a
fixed instance id (`0x0102030405060708` / `0x1112131415161718`). On early
server death before readiness the script dumps the FULL server log and exits 2.
Exit 0 = survived + EIO; 1 = died or wrong status (also any Python
RuntimeError via `set -e`); 2 = setup failure. The Python `struct` layouts
must track `common.hpp` exactly.


---

### 11.8 `test-client-preset-roundtrip.py`

Preset and actual-mount compatibility gate. It dumps a max-only
`--max-connections=4` preset, verifies that the secret is absent and that
serialized `min-connections` and `max-connections` are both 4, then reloads
that exact INI into a real FUSE mount. The mounted leg checks four live TCP
connections, performs a 4096-byte `O_DIRECT` write plus fsync, and verifies
exact backend readback. An explicit `min=16,max=4` configuration must be
rejected. The Makefile runs this as `test-client-preset-roundtrip`.

## 12. Tests (`tests/`)

The suite is a header-only harness in `tests/test_main.hpp` (see the end of
this section). Case counts are generated by test registration rather than
maintained in this document. Verification reports record the count for the
exact candidate being gated.

**Framework.** `TEST_CASE(name)` registers a captureless lambda at static-init
into a function-local `static std::vector<Case>` (avoiding static-init-order
issues); `main` runs them in registration order. Assertions: `CHECK(expr)`,
`CHECK_EQ(a,b)` (operands must be `operator<<`-streamable; prints lhs/rhs),
`CHECK_THROWS(expr, ExceptionType)` (a subclass counts as a match). The first
failure per test is recorded (kind, detail, file, line) and returns from the
body; an uncaught `std::exception` or non-std exception escaping the body is
also recorded as a failure with its own kind. PASS lines -> stdout, FAIL
blocks -> stderr, summary `<p> passed, <f> failed (<t> total)`, exit code 0
iff all pass. Note: test files define their own local `kWireHeaderSize = 32`
literal rather than referencing the production constant, so a header-size
change must be mirrored into `tests/` manually; and `kStackSendMessages = 32`
is pinned **behaviorally** (a 33-message test exercises the heap branch), not
by a direct constant check.

**Coverage / pinned invariants** (these are specifications, not just tests):
- Every wire integer is big-endian; encode and decode are pinned as raw bytes independently. Signed values are two's-complement.
- Fixed 32-byte header layout and field offsets (sec. 4.4); `decode_message_header` validates magic->version->payload_size->opcode-range **before** populating fields and rejects out-of-range opcodes (`_Count` and above); `recv_message_header` returns false (not throw) on clean EOF.
- Serialized sizes: stat 96, statvfs 72, statx 126, with exact per-field offsets (sec. 4.6). `st_rdev` and `st_dev` on the wire (v17). statx `mode` is the sole u16.
- String wire format = big-endian u32 length + raw bytes; embedded NUL supported; hostile length prefixes and short reads throw plain `std::runtime_error` (NOT `RpcError`).
- Protocol constants (magic `0x56424155`, version `18`, `kMaxPayloadSize` 16 MiB, `kMaxReadRequestSize`/`kMaxWriteSize` 8 MiB, handshake ack 8 bytes / codes 0/1/2, `kInvalidCredentialID` `UINT32_MAX`, `kStackSendMessages` 32).
- Opcode enum values 1..48 in fixed order (46 Lock, 47 GetLock added in v10; 48 OpenReadFH added in v13), `enum class : uint16_t`, `opcode_name` returns stable literals (`"Unknown"` for 0/unknown).
- Path normalization: literal `..` segments rejected anywhere; embedded NUL rejected; `.`/empty/double-slash collapsed; export root appended verbatim.
- `sanitize_open_flags` rejects `O_PATH`, `O_TMPFILE`, unknown bits, bad access modes; `sanitize_existing_open_flags` also rejects `O_CREAT`/`O_EXCL`.
- `send_message`/`send_messages`/`recv_message_header`/`read_fully` round-trips over a socketpair, including the <=32 stack batch vs. >32 heap batch paths, null-payload and oversize-payload rejection, and prefix-then-suffix byte order.
- `RawByteBuffer` never zero-fills `resize_uninitialized` regions and recycles storage across `clear()`/resize (stable pointer, preserved capacity), with safe self-move/self-swap.
- `parse_endpoint`, `EncodedMessageHeaderView::from_buffer` (wrong size -> `std::invalid_argument`), `redact_config_auth_token`, and `RequestCredentials::valid()` edge cases.

`make test-malformed-frame` additionally drives the built server with malformed
frames (a hardening/fuzz check; see sec. 11).

---

## 13. Concurrency and Memory-Safety Invariants

- **Multiplexing key:** `request_id` uniquely identifies an in-flight RPC on a connection; responses may arrive out of order and are matched by id.
- **Client handle discipline:** the per-handle shared/writer/exclusive scopes serialize file-handle operations; buffers are per-handle; a write invalidates aliasing read buffers via the global handle registry + a read-cache-mutation gate keyed by backend inode (mount-wide only for handles of unknown identity).
- **Server lease discipline:** an fd/DIR is never closed while `active_ops>0`; the closing bit + cv coordinate the closer with in-flight leases; wrong-owner access is `EBADF`.
- **Client instance id** scopes handle ownership so one client's handles are invisible/inaccessible to another and are swept on its last disconnect.
- **Lock-free-friendly hot paths:** thread-local connection reuse and metric pointer caches avoid pool/registry mutexes; metric updates use atomics; notifies are issued after unlocking to avoid wake-then-block.
- **`RawByteBuffer`/`PooledByteBuffer`/`ReadBufferPool`** skip zero-initialization and recycle storage; correctness depends on every exposed byte being fully overwritten before use.
- **Backpressure everywhere bounded:** connection count, per-session response queue (count + 64 MiB bytes), scheduler queue depth (global + per-session + bulk reservation), pending handshakes, sessions, and per-owner handles all have caps.
- **Graceful failure:** transport breaks fail all pending requests with an errno; a malformed frame becomes an `EIO` reply, never a crash; accept-loop resource exhaustion backs off instead of exiting; syncfs bursts coalesce.

---

## 14. Known Limitations

- No encryption and only a cleartext shared-secret gate; token holders are trusted (bounded by export confinement + hardening). No per-user authorization, no TLS, and no server-side UID/GID impersonation: the forwarded header credentials are decoded and ignored, so file ownership/permission outcomes under the export never vary by the FUSE caller's identity - DAC is enforced only by the client kernel's `default_permissions` check.
- No service discovery / control plane.
- No shared client data-page cache; per-handle data buffers are invalidated across aliases rather than shared. The vbaurfs metadata L2 defaults off. Nodeid aliases are invalidated by backend inode identity, while the positive L2 is cleared wholesale and negative metadata remains path-scoped; none of these is a cross-mount cache-coherence protocol.
- Append atomicity ends at the FUSE callback boundary. Protocol v12 keeps callback chunks contiguous only among cooperating clients of one server; it neither reconstructs a write already fragmented by the kernel before `fuse_write_cb` nor excludes host-local or independent-server writers from that inode.
- POSIX locks have no EDEADLK detection and are not recreated after server restart. Owner-keyed backend OFDs provide arbitration and range mechanics; the client still supplies blocking retry/EINTR behavior.
- Setuid/setgid masking is an intentional security exception to POSIX. Mknod inotify ordering remains kernel-hook behavior with no synthetic daemon repair.
- Most namespace metadata ops (`getattr`, `rename`, `mkdir`, xattrs, ...) are still path-based. FGETATTR/statx_fh/FCHMOD/FCHOWN/FUTIMENS/FTRUNCATE on an unlinked open node instead select a pinned matching handle when `fh == 0`; no removed-path reopen occurs and no pathname read cache is consulted.
- One receive + one sender thread per session (not an epoll/io_uring reactor); a worker blocked on a slow export-fd syscall can delay shutdown.
- Directory listings are paged on the wire but materialized into one client-side buffer per open directory, capped at 1 GiB (`EOVERFLOW` beyond).
- Linux-only by design.

---

## 15. Recreation Checklist

1. Implement `raw_buffer.hpp` and the big-endian primitives / `BufferReader` / `BufferWriter` exactly (sec. 4.1), matching the throw types the tests pin.
2. Implement the 32-byte header, handshake, framing (`send_message`/`send_messages`/`recv`), and the fixed-struct serializers at their exact sizes/offsets (sec. 4.3-4.6).
3. Reproduce the opcode enum values and the per-opcode payloads (sec. 4.8-4.9) and directory page format (sec. 4.7).
4. Build `common.cpp` helpers: socket tuning, connect/listen, endpoint parse, path normalization + `openat2` confinement, token file loading, config redaction (sec. 5-6).
5. Implement the client connection pool with per-connection reader/sender threads, request multiplexing, direct-into-sink responses, and the acquire/prune algorithm (sec. 8).
6. Implement the FUSE client: `RemoteFilesystem`, `RemoteHandle` + concurrency scopes, direct/buffered read with prefetch, coalesced/async write, optional metadata L2, credential forwarding, cache flags, and mount options (sec. 7).
7. Implement the server: `openat2`-confined `ServerState`, sharded leased handle table, per-owner caps, path read cache, per-opcode handlers with the hardening rules, the deliberate no-impersonation credential policy (sec. 5.4), the sharded worker pool with class-based admission control, and the per-session batched sender (sec. 9).
8. Add opt-in metrics (sec. 10), the test harness + wire tests (sec. 12), the build system (sec. 3), and the benchmarking tools (sec. 11).
9. Vendor a high-level `libfuse` providing the `fuse_operations` table and `fuse_cfg` knobs used in sec. 7.2/sec. 7.8.
