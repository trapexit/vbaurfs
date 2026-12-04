# vbaurfs Whitepaper

`vbaurfs` is a remote filesystem for Linux with `sshfs`-style ergonomics: one
program exports a directory over TCP, another mounts it locally through FUSE.
It exists to answer a narrow question: how far can a small, single-purpose
client/server pair go on boring infrastructure - plain TCP sockets, ordinary
Linux filesystems, no service mesh, no external dependencies - if the wire
protocol and the concurrency model are designed for throughput instead of
generality?

This paper explains what the system does, who it is for, and how it behaves,
at the level of a field manual rather than a source listing. It is
intentionally self-contained: everything needed to understand, deploy,
operate, benchmark, and reason about the system is in this document.

## 1. The problem

Mounting a remote directory should not require a storage platform. SSHFS
proved that two programs and a one-line command are enough, but it pays for
its simplicity in performance: a single serialized channel, chatty metadata
round trips, and little control over caching or concurrency.

`vbaurfs` keeps the sshfs operating model - "start a server here, mount it
there" - and rethinks everything underneath it around measurable performance:

- a purpose-built binary protocol over plain TCP instead of a general RPC
  framework,
- a client that carries many unanswered requests on one connection and grows
  to more connections only under load,
- server work spread over a bounded worker pool with explicit backpressure,
- reads and writes shaped for streaming throughput (read-ahead, write
  coalescing, batched replies),
- an observability and benchmarking story built in from the start, so claims
  about speed are checkable rather than asserted.

It is deliberately not a production network filesystem. There is no
encryption, no per-user authorization, no POSIX-exactness guarantee, and no
cluster semantics. The design spends its complexity budget on the data path.

## 2. The product in one paragraph

An administrator on host **A** runs `vbaurfs-server` against a local
directory. A user on host **B** runs `vbaurfs-client` pointing at that
server, and the export appears as an ordinary mounted directory. Programs on
**B** use normal file and directory system calls; the kernel routes them
through FUSE to the client; the client turns them into compact binary
requests, multiplexes them over a small pool of TCP connections, and the
server answers by operating on the exported directory locally. Unmounting
and shutting down degrade into ordinary errors rather than hangs or
corruption; a lost network does too, with the caveat that a server which
stays connected but stops responding is detected only when the operator
enables a time bound - the per-request deadline
(`--request-deadline-ms`) or the steady-state stall bound
(`--io-timeout-ms`); without one, an unresponsive server holds the
connection open indefinitely.

## 3. Who it is for

- **An operator** who wants a shared directory reachable from a handful of
  trusted hosts, with less ceremony than NFS and more speed than SSHFS.
- **A developer** running builds or tools against a working tree that lives
  on another machine.
- **A performance engineer** who wants a controlled environment for studying
  what each layer of a remote-filesystem stack costs - the project ships with
  the instrumentation needed to answer those questions precisely.

Every story below is written from one of those seats.

## 4. User stories

### Getting a server running

As an operator, I pick a directory to export, start the server **as root**,
and give it an address to listen on. Running as root is the intended posture:
the server must be able to read, write, chown, chmod, and create files of any
ownership inside the export on behalf of every legitimate caller, and only
root can do that uniformly (how entitlements are then enforced for each
caller is the client's kernel's job - see "Mounting the export" and the
security model below). Nothing else is required except proof that callers are
allowed in: the server refuses to start without a shared secret unless I
explicitly tell it I am in a fully trusted environment. The secret normally
lives in a file readable only by me; the server checks the file's permissions
rather than trusting me blindly, and refuses token files that are symlinks or
group-readable. By default the server listens only on the loopback interface,
so an export is private until I deliberately bind it more broadly.

One server exports exactly one directory tree. Everything the server does is
confined to that tree, enforced by the kernel itself rather than by string
checks: any request path that would resolve outside the export - through
"`..`", an absolute path, or a symlink that leads outside - is rejected by the
operating system before any file is touched. Ordinary symlinks that stay
inside the export keep working.

### Mounting the export

As a user, I point the client at the server's address and a local empty
directory, present the same shared secret, and the mount appears. From that
moment, file managers, shells, compilers, and scripts treat it like a local
filesystem. The client always runs in the foreground --- daemonizing is
unsupported, and the `--foreground` flag (on by default) exists only so
older invocations and saved presets keep working.

Entitlements (who may do what) are managed on the **client side, by the
kernel**: the client always mounts with FUSE `default_permissions`, so before
any operation turns into a network request, the client's kernel performs the
ordinary permission check - caller's uid/gid against the file's owner, group,
and mode as reported by the filesystem. Because the server runs as root, the
attributes it reports are the true ones from the backing store and it can
actually execute whatever the kernel-approved request asks (chown to another
user, reading another user's file after the kernel allowed it, and so on).
The server itself performs no per-request identity switching: it acts as one
root-backed identity inside the export, trusting the client kernel's check.
One visibility note: the mount does not enable `allow_other`, so by default
only the mounting user (and root) can touch it. In plain terms: whoever can
connect with the token can do anything the server process itself could do
inside the export - which is why the server is run as root: the token gates
the connection, and `default_permissions` manages the entitlements. This is a
deliberate simplification, and it defines the trust model (section 6). Treat
the token file itself as the crown jewel: keep it at mode `0600`, and note
the server refuses to read a token file that is a symlink, so a swapped-in
link cannot redirect the read at protected bytes.

### Getting started, concretely

Building is a single `make` in the repository; it produces the two programs
plus the benchmark and test binaries. Minimal happy path:

```sh
# On the server host, as root:
umask 077
openssl rand -hex 16 > vbaurfs.token
./build/vbaurfs-server --export /srv/share --listen 0.0.0.0:9900 \
  --auth-token-file ./vbaurfs.token

# On the client host, with a copy of the same token file:
mkdir -p /mnt/share
./build/vbaurfs-client --server server.example.com:9900 --mount /mnt/share \
  --auth-token-file ./vbaurfs.token --foreground
```

From there `/mnt/share` behaves like a local directory. To stop, terminate
the client (it unmounts), then the server.

### Everyday file work

As a user of the mount, the filesystem supports the operations real workflows
actually use: browsing directories (with optional attribute-rich listings),
reading and writing files, creating and deleting files and directories,
renaming, hard and symbolic links, changing permissions, ownership, and
timestamps, extended attributes, file locking, hole preallocation,
file-to-file copying inside the export, filesystem statistics, and syncing.

Two usage notes matter in practice:

- Reads and writes ride on **opened file handles** rather than reopening
  paths per operation, so once a file is open the common path is short. When
  a handle-based operation is not available for something, the client falls
  back to a path-based form automatically; the user sees no difference except
  speed.
- Metadata is cached by the kernel for short, bounded periods (about a
  second for attributes and directory entries by default), and directory
  listings are remembered by the kernel too, so repeated `ls`/`stat` bursts
  against a warm mount cost no round trips. Users hunting exact staleness
  boundaries can lower these to zero.

### Saving a launch preset

As an operator, I do not want to retype fifteen flags next week. Both
programs accept a config file in a simple INI/TOML style, every setting
option has an environment-variable twin, and either program can print its
fully resolved configuration with one flag - with the raw shared secret
blanked out so the preset is safe to commit. Starting from a preset is then
a one-flag command line.

### Reading a large file quickly

As a performance-sensitive user, sequential scanning is the optimized case.
By default, the client asks the kernel to hand read answers directly to the
waiting reader without detouring through caches, and it sizes requests large
enough to keep the wire busy. Workloads that prefer warm kernel caching can
flip documented switches: the client then keeps a per-open-file read buffer,
detects sequential access after a couple of contiguous reads, and starts
asking the server for the *next* windows before the application requests
them, up to a tunable depth and a cap on outstanding prefetch memory per
open file (concurrent files each keep their own window).
Random access degrades gracefully: unused prefetch state dismantles itself
rather than polluting the stream.

### Writing a large file quickly

As a writer, small adjacent writes in a stream are gathered into larger
requests client-side, and - except in append mode, which stays deliberately
strict - the client allows several such requests to be in flight, in order,
before waiting for answers. A write that jumps to a non-contiguous offset
flushes the queue first, so ordering is never ambiguous. Closing the file
forces everything out and surfaces any accumulated error as one failure, not
a lost one.

### Safety when things break
As a user, I expect a dropped server to look like a clean I/O error, not a
wedged mount. Every request on a *broken* connection fails immediately with
a proper error; the pool later replaces dead connections up to the configured
limits. A connection that stays up but goes silent is bounded only if the
operator opts into a per-request time bound; otherwise the historical
trusted-server behavior (wait indefinitely) applies. Malformed or hostile
frames sent to the server produce error replies, never a crashed worker; an
independently driven fuzz-style check with hand-rolled bad frames is part of
the test suite to keep it that way. Handles are owned by connection identity,
so one client can never see or release another's open files, and a client that
vanishes has its server-side handles swept up automatically.

### Measuring instead of guessing

As a performance engineer, I get four telescopes of increasing magnification:

1. A **mounted workload suite** that runs ordinary jobs over the mount -
   sequential write and read, 4 KiB random reads, concurrent readers,
   small-file creation and stats, directory scans - and emits CSV rows that
   can be compared against the same jobs run on the server's local disk, so
   "remote overhead" has an explicit baseline.
2. A **synthetic client benchmark** that exercises the real client transport,
   framing, and server pipeline but replaces the server's disk work with
   memory - isolating protocol and runtime cost from filesystem behavior.
3. A **raw TCP throughput tool** that speaks a deliberately trivial protocol
   - isolating what the network and kernel alone can do, with no filesystem
   logic at all.
4. **In-process microbenchmarks** for the encoding and framing hot loops, so
   serializer regressions show up before any network is involved.

On top of that sit two sweep drivers: one that re-mounts the client under a
matrix of tuning flags (caching modes on/off; read-ahead, prefetch depth,
write coalescing, in-flight write caps, FUSE sizing one at a time) and one
that scales concurrent synthetic clients to map throughput against
parallelism. A small analyzer turns the sweep CSVs into ranked "which knob
matters most" reports.

Both programs can also emit **metrics snapshots**: cumulative counters and
latency summaries for FUSE callbacks, RPCs, transport choices, server
scheduling, queue pressure, buffer pools, and cache behavior. Metrics are
off by default and opt-in via environment, so the default hot path keeps
nothing but a single predictable branch; snapshots stream to stderr or a
CSV file at process exit, or fire periodically during a long run.

### Tuning within guardrails

As an operator under load, the documented knobs cover: pool size (warm and
maximum connections, idle trimming), TCP socket buffer sizes, kernel cache
timeouts, read-ahead window and prefetch depth, write coalescing and
in-flight limits, FUSE threading and request sizing, and on the server the
worker count, per-session queue depth, reply batching limits, pending
handshake and session caps, and per-client open-handle caps. Every knob has
a default chosen for a sane single mount on commodity hardware; validation
rejects nonsense values at startup rather than misbehaving later.

## 5. How it works, one level down

This section stays mechanical but file- and symbol-free; it is the mental
model a maintainer carries.

### Two programs, one conversation

The client and server speak a compact, fixed-endianness binary session
protocol. A connection opens with a short greeting that proves both sides
speak the same version of the protocol and that the client knows the shared
secret; the server answers with an explicit accept/reject reason so a
mismatch or bad token is a clear connect-time error instead of a mysterious
later failure. After that, every request and every answer travels in a small
fixed header that names the operation, ties answers to the request they
belong to, and declares the length of whatever data follows.

The operation set is intentionally Linux-flavored - it includes modern
filesystem calls and handle-based variants - because the project targets
Linux-to-Linux pragmatism rather than portability.

### Many errands, few envelopes

The client keeps a warm pool of connections and tracks, per connection, how
much work is unanswered. Callers are steered to idle or least-busy
connections; repeated calls from the same thread usually reuse the same
connection without any coordination cost at all; and only sustained demand
opens new connections, up to a cap. Connections that sit idle beyond the
minimum are reaped on a slow cadence. Because every request carries its own
identity, answers may arrive out of order; the client's per-connection reader
matches them to the threads waiting for them. A bulk data request can carry
its payload without an extra copy, and a bulk data answer can land directly
in the buffer the kernel provided - the two zero-copy paths that matter most.

### The server's day

Each accepted client session gets a dedicated pair of threads - one reading,
one sending - but actual filesystem work is delegated to a shared, bounded
pool of workers. Requests are *classified* (latency-sensitive control
operations, heavyweight data movement, or ordinary metadata) but the
classification only governs **admission**: queues are FIFO, capacities are
reserved per class so a flood of bulk I/O can never block out lock/stat
traffic, and every session gets a fair slice of queue space. Workers chew
requests in batches to amortize coordination, and finished answers pile onto
a per-session queue that a dedicated sending thread writes to the socket in
coalesced batches - so parallel workers never serialize on the socket.

Server-side file state centers on **handles** with explicit leases: a file or
directory descriptor is never closed while any operation still references it,
and every handle belongs to a specific client identity. A short-lived cache of
already-open read files lets repeated path-based reads skip re-opening, and it
is invalidated conservatively whenever anything mutates. Sync requests are
group-committed: a burst of concurrent "flush everything" calls collapses into
one or two actual syncs.

### Caching in layers

The client treats the kernel as the first cache (short-lived attribute and
name entries, kernel-remembered directory listings, optionally preserved file
page cache for trusted single-writer mounts). Behind that sits an optional,
off-by-default client-side metadata memoization layer keyed per calling
identity, which absorbs the common pattern of "list a directory, then stat
each child" without extra round trips, and expires and invalidates
aggressively to stay honest.

## 6. Security model, plainly

- The shared secret is a **connection gate**, not a security system: it is
  exchanged without encryption, so it deters casual connection attempts and
  misconfiguration, not an attacker on the wire.
- Everyone holding the token is **fully trusted**: trusted to issue any
  operation the protocol offers, with the privileges of the server process,
  inside the export.
- The real isolation boundary is the kernel-enforced confinement to the
  exported tree, plus a set of deliberate hygiene rules on the server: no
  setuid/setgid bits can ever be planted through the mount, device nodes
  cannot be created, privileged extended-attribute namespaces are refused,
  and flag combinations that would subvert the confinement are rejected.
- The intended deployment has the **server running as root** and the client
  mounted with FUSE **`default_permissions`**. Entitlement management is
  therefore a kernel function on the client: the kernel checks every caller
  against the owner/group/mode the filesystem reports (accurate, because the
  root server reports the backing store's real metadata) before any request
  goes on the wire. There is deliberately **no per-request identity
  switching** on the server: it operates as one root-backed identity and
  trusts that client-kernel check. Earlier revisions did switch identity per
  request; it was removed because it added cost and complexity without adding
  real isolation.

Practical consequence: deploy the server where every token holder would
anyway be allowed to act as the server's user on the exported tree - for
example loopback, a trusted LAN segment, or inside a VPN - and treat TLS and
user-level authorization as future work, not existing features.

## 7. Proving it works

The project carries its evidence with it:

- A dependency-free unit suite pins the wire contract (exact byte layouts,
  sizes, and orderings; error behavior on truncated or hostile input;
  transport round trips over local socket pairs; enum stability), so the
  protocol cannot silently drift.
- A scripted attack check runs a live server, feeds it a structurally broken
  request with hand-rolled framing, and asserts the server replies with the
  designated error and keeps running.
- The benchmark stack (section 4, "Measuring instead of guessing") doubles
  as a regression harness: results are CSV, keyed by both throughput and
  operation counts, with explicit failed/skipped states and recorded machine
  context.
- The standard build is a single plain `make` invocation producing the two
  programs, both benchmarks, and the test binary, with debug, sanitizer,
  native-tuned, and profile-guided variants available as named build modes.

## 8. Known limits

- Linux-only, deliberately; the feature set leans on Linux-specific syscalls.
- No encryption, no per-user authorization, no revocation; token holders are
  trusted peers.
- No shared data cache or coherence between separate opens on the client;
  the optional client metadata cache is off by default.
- Some metadata operations still work by path rather than by handle;
  `RENAME_NOREPLACE` and `RENAME_EXCHANGE` are supported, while
  `RENAME_WHITEOUT` is rejected with EINVAL.
- Directory listings stream across the wire in bounded pages but are
  materialized fully in client memory per open directory, with a hard
  generous bound past which listing fails cleanly instead of growing
  without limit.
- The server uses two threads per session rather than an evented reactor;
  that is a known scaling ceiling, and a worker stuck in a slow disk call
  can stretch shutdown.

## 9. Where it points next

The roadmap is data-driven rather than speculative: tune the existing knobs
from sweep evidence; push more metadata work onto handles where it removes
round trips; batch or vector large handle reads further if the framing
allows it; then consider the structural moves - TLS and real authentication,
a small control plane for discovery and presets, and an evented server core
- only when measurements say the current ceiling is the limit.
