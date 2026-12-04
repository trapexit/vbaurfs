# vbaurfs

`vbaurfs` is a Linux-only remote filesystem aimed at the same ---start a server here, mount it there--- ergonomics as `sshfs`: one `vbaurfs-server` exports a directory over TCP, one `vbaurfs-client` mounts it through FUSE on another host, and ordinary shells, file managers, and scripts treat the mount like local disk. A pooled, multiplexed connection layer keeps reads and metadata operations from serializing over a single socket, and an `openat2`-confined server keeps every request inside the exported directory.

For a high-level, user-story-style tour, see [`docs/whitepaper.md`](docs/whitepaper.md). For a deeper architecture walkthrough aimed at senior engineers, see [`docs/technical-overview.md`](docs/technical-overview.md). For a byte-exact recreation specification of the wire protocol, defaults, and runtime behavior, see [`docs/cleanroom-spec.md`](docs/cleanroom-spec.md).

What you get:

- `vbaurfs-server` exports one local directory over TCP, gated by a shared-secret token, running only where you point it (loopback by default).
- `vbaurfs-client` mounts that export through FUSE using the vendored `libfuse` copy from `mergerfs` --- no system libfuse dev packages needed.
- Broad Linux file-operation coverage (create/read/write, directories, symlinks, xattrs, `copy_file_range`, `statx`, flock; see the full list below).
- Opt-in metrics on both sides (`VBAURFS_METRICS=1`) and a benchmark harness (`tools/benchmark.sh`) for measuring real workloads.

## Requirements

- Linux with a kernel providing `openat2(2)` (Linux --- 5.6; the server
  hard-depends on `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS` for path
  confinement and exits at startup without it).
- FUSE support: `/dev/fuse` available on the client host and `fusermount3`
  (Debian/Ubuntu package `fuse3`, Fedora/RHEL package `fuse3`) installed.
  The libfuse implementation itself is vendored --- no system `-dev` package
  is needed to build.
- A C++17 compiler (GCC 11+ tested) and GNU `make`. `openssl` is handy for
  generating auth tokens (`openssl rand -hex 16`), but any 0600 file with
  random bytes works.
- `make check` additionally needs Python 3 (test fixtures).

## Build

```sh
make -j4
```

With the default `BUILD=release`, that builds:

- `build/vbaurfs-server`
- `build/vbaurfs-client`
- `build/tcp-throughput`, a minimal raw TCP transfer benchmark used to separate transport throughput from filesystem overhead
- `build/microbench`, in-process protocol/serialization microbenchmarks that emit CSV and exit non-zero on sub-benchmark failure
- `build/vbaurfs-tests`, the unit-test executable used by `make test`

The default `release` build avoids host-specific CPU flags for distributable binaries. Non-default builds use `build/<BUILD>/`; for example, `make BUILD=native-release -j4` writes the same artifact set under `build/native-release/`. Use `BUILD=native-release` only when you intentionally want binaries tuned for the build host.

`make pgo` builds a profile-guided flavor in two steps: it builds instrumented `BUILD=pgo-gen` products, trains them with the mounted `tools/test-loopback.sh` workload (profiles in `build/pgo-profile/`), then builds `BUILD=pgo-use`. The optimized binaries are `build/pgo-use/vbaurfs-server` and `build/pgo-use/vbaurfs-client`. The PGO flavor is not measured to be faster; check CPU and throughput with the scorecard before adopting it.

`make check` includes `make test-rpc-counts`, which runs a fixed single-threaded script (create, stat, a listing that stats every name after reading them all, `ls -l`, rename, unlink, fsync, append) on fresh loopback mounts and fails if any per-step `client.rpc.<Op>.requests` count exceeds its bound in `tools/rpc-counts.golden`, or a new RPC appears. When a change lowers a count, the test prints a `NOTE`; tighten the golden file to lock the gain in.

The run examples below use default release paths. If you built `BUILD=native-release`, replace `./build/...` with `./build/native-release/...`.

## Install

`make install` installs exactly three executables: `vbaurfs-server`,
`vbaurfs-client`, and `tcp-throughput`. `PREFIX` defaults to `/usr/local` and
`DESTDIR` defaults to empty, so the default installation is:

```sh
make -j4
make install
```

This places the three programs in `/usr/local/bin`. To stage the same layout
under a packaging root instead:

```sh
make DESTDIR="$PWD/pkgroot" PREFIX=/usr install
```

That creates `pkgroot/usr/bin/vbaurfs-server`,
`pkgroot/usr/bin/vbaurfs-client`, and `pkgroot/usr/bin/tcp-throughput`.
`DESTDIR` is a staging prefix, not part of the installed runtime path. When
installing a non-default build flavor, pass the same `BUILD` value used to
build it. The install target does not install `microbench`, the test binary,
packages, service units, man pages, or an uninstall tool.

The client still needs `/dev/fuse` and the `fusermount3` runtime helper.
Libfuse is vendored and linked into the client; a system libfuse development
package is not required.

## Run

On the server host:

```sh
umask 077
openssl rand -hex 16 > vbaurfs.token  # 0600; *.token is gitignored
./build/vbaurfs-server --export /srv/share --listen 127.0.0.1:9900 --auth-token-file ./vbaurfs.token
```

The server defaults to loopback-only, but still requires a shared secret unless `--insecure-no-auth` is explicitly set. Prefer `--auth-token-file` with a regular `0600` file; `--auth-token` and token environment variables are still supported for automation but can expose the secret through process metadata on multi-user hosts. The token is the normal connection gate; run the server only where every token holder is trusted.

```sh
# Require a shared auth token on every new connection
./build/vbaurfs-server --export /srv/share --listen 0.0.0.0:9900 --auth-token-file ./vbaurfs.token

# Insecure: no auth at all (only in fully trusted environments)
./build/vbaurfs-server --export /srv/share --listen 0.0.0.0:9900 --insecure-no-auth
```

On the client host, use the same shared secret:

```sh
mkdir -p /mnt/vbaurfs
./build/vbaurfs-client \
  --server server.example.com:9900 \
  --mount /mnt/vbaurfs \
  --auth-token-file ./vbaurfs.token \
  --min-connections 2 \
  --max-connections 8 \
  --idle-connection-timeout 60
```

You can also save either side as a reusable preset and relaunch it with one flag.

Create a server preset:

```sh
umask 077
openssl rand -hex 16 > vbaurfs.token

./build/vbaurfs-server \
  --export /srv/share \
  --listen 0.0.0.0:9900 \
  --auth-token-file ./vbaurfs.token \
  --workers 16 \
  --dump-config > server.ini
./build/vbaurfs-server --config server.ini
```

Create a client preset:

```sh
./build/vbaurfs-client \
  --server server.example.com:9900 \
  --mount /mnt/vbaurfs \
  --auth-token-file ./vbaurfs.token \
  --min-connections 2 \
  --max-connections 8 \
  --idle-connection-timeout 60 \
  --dump-config > client.ini
./build/vbaurfs-client --config client.ini
```

The config loader accepts CLI11's INI/TOML-style format, and the main options can also come from environment variables.

Unmount when finished:

```sh
fusermount3 -u /mnt/vbaurfs
```

- Client: `VBAURFS_CLIENT_CONFIG`, `VBAURFS_CLIENT_SERVER`, `VBAURFS_CLIENT_MOUNT`, `VBAURFS_CLIENT_MIN_CONNECTIONS`, `VBAURFS_CLIENT_MAX_CONNECTIONS`, `VBAURFS_CLIENT_IDLE_CONNECTION_TIMEOUT`, `VBAURFS_CLIENT_REQUEST_DEADLINE_MS`, `VBAURFS_CLIENT_IO_TIMEOUT_MS`, `VBAURFS_CLIENT_TCP_SEND_BUFFER`, `VBAURFS_CLIENT_TCP_RECV_BUFFER`, `VBAURFS_CLIENT_ATTR_TIMEOUT`, `VBAURFS_CLIENT_ENTRY_TIMEOUT`, `VBAURFS_CLIENT_READDIR_CACHE`, `VBAURFS_CLIENT_METADATA_CACHE_TIMEOUT`, `VBAURFS_CLIENT_READ_AHEAD_SIZE`, `VBAURFS_CLIENT_READ_PREFETCH_DEPTH`, `VBAURFS_CLIENT_WRITE_COALESCE_SIZE`, `VBAURFS_CLIENT_WRITE_MAX_IN_FLIGHT`, `VBAURFS_CLIENT_WRITE_MAX_IN_FLIGHT_BYTES`, `VBAURFS_CLIENT_BUFFERED_APPEND`, `VBAURFS_CLIENT_FUSE_MAX_PAGES`, `VBAURFS_CLIENT_FUSE_MAX_BACKGROUND`, `VBAURFS_CLIENT_FUSE_CONGESTION_THRESHOLD`, `VBAURFS_CLIENT_FUSE_READ_THREADS`, `VBAURFS_CLIENT_FUSE_PROCESS_THREADS`, `VBAURFS_CLIENT_FUSE_PROCESS_THREAD_QUEUE_DEPTH`, `VBAURFS_CLIENT_BENCHMARK`, `VBAURFS_CLIENT_BENCHMARK_MIB`, `VBAURFS_CLIENT_BENCHMARK_CHUNK`, `VBAURFS_CLIENT_KEEP_CACHE`, `VBAURFS_CLIENT_DIRECT_READ`, `VBAURFS_CLIENT_DIRECT_WRITE`, `VBAURFS_CLIENT_FAST_WRITE_ONLY`, `VBAURFS_CLIENT_KERNEL_WRITEBACK_CACHE`, `VBAURFS_CLIENT_CLONE_FD`, `VBAURFS_CLIENT_FOREGROUND`
- Server: `VBAURFS_SERVER_CONFIG`, `VBAURFS_SERVER_EXPORT`, `VBAURFS_SERVER_LISTEN`, `VBAURFS_SERVER_WORKERS`, `VBAURFS_SERVER_TCP_SEND_BUFFER`, `VBAURFS_SERVER_TCP_RECV_BUFFER`, `VBAURFS_SERVER_MAX_QUEUED_RESPONSES`, `VBAURFS_SERVER_MAX_SEND_BATCH_MESSAGES`, `VBAURFS_SERVER_MAX_SEND_BATCH_PAYLOAD_BYTES`, `VBAURFS_SERVER_MAX_PENDING_HANDSHAKES`, `VBAURFS_SERVER_MAX_SESSIONS`, `VBAURFS_SERVER_MAX_HANDLES_PER_SESSION`, `VBAURFS_SERVER_AUTH_TOKEN`, `VBAURFS_SERVER_AUTH_TOKEN_FILE`, `VBAURFS_SERVER_INSECURE_NO_AUTH`
- Metrics: set `VBAURFS_METRICS=1` on either binary to collect opt-in cumulative metrics, `VBAURFS_METRICS_FILE=/path/to/metrics.csv` to append snapshots to a file instead of stderr, and `VBAURFS_METRICS_INTERVAL_SECONDS=N` to emit periodic snapshots for long-running servers. Every snapshot starts with process rows: cumulative `process.cpu.user_us`, `process.cpu.system_us` and voluntary/involuntary `process.ctx_switches.*` counters, plus `gauge` rows for `process.rss_bytes`, `process.rss_peak_bytes` (VmHWM) and `process.threads`.


## Design Notes

- Version 3.0.0 uses wire protocol 18. The handshake rejects peers running an
  older protocol, so upgrade both client and server together rather than
  attempting a mixed-version deployment.
- The build vendors `libfuse` from `mergerfs` under `vendored/libfuse`; it does not use system `libfuse2` or `libfuse3`. The vendored snapshot is a rewritten fuse3-era fork of the mergerfs-bundled libfuse, not an upstream libfuse release - no upstream version maps to it (the vendored tree itself is the authoritative source; see `vendored/libfuse/LICENSE-NOTES.md`).
- Command-line parsing uses vendored `CLI11` under `vendored/CLI11.hpp`.
- The transport is plain TCP for the initial MVP. ZeroMQ can still be evaluated later, but raw sockets keep the first protocol easy to debug and benchmark.
- The filesystem is intentionally not chasing full POSIX coverage yet. The current goal is a small, fast, easy-to-run base with the most useful Linux file operations first.
- The client defaults to short FUSE metadata caching (`--attr-timeout 1`, `--entry-timeout 1`) and kernel directory-entry caching for `readdir` results (`--readdir-cache true`). A cached listing is reused for at most `--attr-timeout` seconds after it was read, so changes made directly on the server show up within that window; changes made through the mount show up immediately. Set either timeout to `0` or `--readdir-cache false` when you need those kernel metadata caches disabled.
- Trusted single-writer mounts can opt into `--keep-cache` and `--no-direct-read` to preserve regular-file kernel page cache across close/open cycles for warmer rereads. A separate client-side metadata L2 cache remains available through `--metadata-cache-timeout SECONDS`, but it defaults to `0` so FUSE attr, entry, and readdir caches are the primary metadata cache layer.
- Reads that reach end of file are remembered: a server read that returned fewer bytes than requested proves the file ends there, so the kernel's follow-up EOF-probe read is answered locally without an RPC. The memo is trusted for at most `--eof-trust-timeout` seconds (default follows `--attr-timeout`; `0` disables) and is dropped immediately by any write or other buffer invalidation, so data written through the mount is visible right away. A file grown on the server side (or by another client) becomes visible when the trust window expires, exactly like the attribute cache. The memo is per-client: two clients each hold their own.
- The client asks the vendored mergerfs/libfuse layer for a 512-page request payload limit by default, which is a 2 MiB payload and a 2 MiB + 1 page FUSE message buffer on 4 KiB-page systems. `--fuse-max-pages`, FUSE worker/background options, TCP socket buffer options, read-ahead/writeback window options, and server response-batching options are tunable for workload-specific I/O experiments while preserving existing defaults. Reads use the direct network receive path by default, placing `ReadFH` replies directly into the FUSE read buffer. On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP`, the default leaves readable handles kernel-buffered so `mmap` and executable loading work while retaining that direct RPC path. An explicit `--direct-read` instead requests `direct_io` on readable handles and retains the legacy old-kernel mmap limitation; `--no-direct-read` selects the client buffered read-ahead/copy path.
- Buffered sequential reads use `--read-ahead-size 0` by default: after sequential detection, each refill is based on the callback size, clamped to 512 KiB..1 MiB. Positive explicit values select a fixed read-ahead quantum up to 8 MiB, while automatic prefetch submissions can have different sizes. Deferred positioned writes default to 128 RPCs and a 16 MiB per-handle outstanding-byte budget. Set `--write-max-in-flight-bytes=0` for count-only limiting; one request is always admitted. The default minimum connection pool warms 16 connections, reduced to a smaller explicitly requested `--max-connections`. The 2 MiB tail profile is a workload measurement, not a default change. QD32 write profiling uses `--write-max-in-flight 32 --fuse-read-threads 4` (32 RPCs per handle and four FUSE readers); the global defaults remain 128 RPCs and eight readers.
- `--buffered-append` (default off, `VBAURFS_CLIENT_BUFFERED_APPEND`) lets an ordinary `O_APPEND` `write()` of at most 256 KiB return once the client has accepted it, instead of after the server acknowledges it. The client still sends each handle's appends to the server's EOF in order, one flight at a time, with bounded memory (one 256 KiB staging group plus one flight per handle, at most 16 worker handles). `O_SYNC`, `O_DSYNC`, `O_DIRECT` and larger writes stay strict; `fsync` and close wait for delivery and report any delayed error. The early return is not unconditional: any path-based operation on the same mount (even a `stat` of an unrelated file) first settles deferred writes, and while that settlement waits for the server the writer's next append waits too. Reads and other operations on an already-open handle of a different file do not wait. A busy mount therefore still couples the writer to server latency; data is never lost or reordered by this. Use it for log-style writers that can tolerate losing accepted-but-undelivered appends if the client process crashes. See the [matched study](docs/benchmark-results/2026-11-26/hardlink-coherence/README.md#correctness).

## Known limitations (see docs/posix.md for the full ledger)

Kernel- or FUSE-ABI-bound items are listed with the reason they cannot
be fixed in the client/server; everything else is either fixed or
documented below with its workaround.

- On kernels without `FUSE_DIRECT_IO_ALLOW_MMAP` (upstream Linux 6.6+),
  an explicit `--direct-read` still makes `mmap(2)` on readable handles
  fail with ENODEV because direct-IO pages cannot be mapped without that
  capability. The default does not have this limitation: it leaves readable
  handles kernel-buffered for mmap and executable loading while keeping
  direct network `ReadFH` receives. Those kernels also never drop cached
  pages on a direct-I/O write, so the default keeps write-only handles on
  the same coherent page cache whenever readable handles use it. It does
  not place a direct writer beside a page-cached reader that could retain
  stale or zero bytes after a partial-page write. Same-file writers also
  serialize on the kernel inode lock. Linux 6.6+ and explicit
  `--direct-read` retain direct write-only handles and their throughput and
  latency tradeoffs. `--keep-cache` preserves cached pages across opens.
  The explicitly unsafe `--fast-write-only` override makes every write-only
  handle direct and accepts the stale-reader risk. Kernel writeback cache
  is off by default; `--no-direct-write` alone does not enable it. An
  explicit `--kernel-writeback-cache` retains the stale-mtime tradeoff.
  When kernel writeback is negotiated, writable `O_APPEND` handles must
  stay direct for atomic backend EOF placement, but Linux keeps mounted
  size and mtime mount-local. Concurrent cross-mount appends therefore do
  not provide an authoritative mounted `st_size`: each writer can retain
  only its local share after successful completion. Zero attribute
  timeouts and `syncfs` do not repair this. On these kernels mmap on direct
  append handles has the ENODEV limitation, and an already-cached partial
  last page may read as zeros after append until reopened. These explicit
  negotiated-writeback limitations remain documented, not fixed. Use
  `--no-direct-read` to select buffered client read-ahead explicitly.
- POSIX record locks (`fcntl` F_SETLK/F_SETLKW/F_GETLK, `lockf`) are
  forwarded to the server and enforced by the backing-kernel OFD lock
  arbitrator across clients and host-local users (Lock/GetLock opcodes,
  introduced in protocol v10; the current version is v18). Protocol v12
  carries the FUSE `lock_owner` and calling PID. The server retains a
  separate backend open file description per client instance, lock owner,
  and backing inode, rather than conflating independent descriptors from
  one process. This preserves same-process POSIX non-conflict, correct
  inherited-fd close behavior, and partial-unlock remainders. `F_GETLK`
  reports the stored real PID for a conflicting vbaurfs owner and preserves
  the kernel PID for host-local conflicts. Blocking `F_SETLKW` still uses
  client-side retry with 20 ms backoff, is interruptible with EINTR, and
  shares the 4-waiter cap with `flock` (overflow returns ENOLCK). There is
  no EDEADLK deadlock detection. A server restart drops held locks and the
  client does not recreate them automatically.
- BSD `flock` is forwarded too; blocking `flock` waits client-side
  with the same waiter cap (excess waiters get EWOULDBLOCK), and held
  flocks are likewise dropped by a server restart.
- `renameat2` is supported (protocol v11): `RENAME_NOREPLACE` fails
  with EEXIST when the target exists and leaves both files intact,
  succeeds to a new name; `RENAME_EXCHANGE` swaps the two names
  atomically. Plain `rename(2)` (including atomic overwrite) is
  unchanged. `RENAME_WHITEOUT` is rejected with EINVAL (needs
  CAP_SYS_ADMIN server-side, deliberately unsupported).
- `O_TMPFILE` opens fail with EOPNOTSUPP (the kernel sends the
  FUSE_TMPFILE opcode; the client's FUSE layer answers ENOSYS and the
  kernel then refuses O_TMPFILE locally for the rest of the
  connection - full support needs a new wire opcode plus server-side
  anonymous-inode handling). `O_PATH` works (the kernel completes it
  without contacting the client). `O_NOATIME` works, including on the
  internal read used for cached write backfill. Rare flags
  (`O_EXEC`/`O_SEARCH`, `O_TTY_INIT`) are rejected with EINVAL.
- A cached partial write through a write-only handle can require a
  read-for-write fill. The server performs that read against the backend
  with its own identity, so it needs backend read authority (commonly
  supplied by a privileged server). Client-side permission for
  `O_WRONLY` does not grant the backend a read permission it lacks. An
  unprivileged server without that authority can therefore return EACCES
  on a cold partial cached write to an owner-authorized 0200 file, while
  the same native write succeeds. This retained POSIX mismatch and its
  exact limitation regression are documented in `docs/posix.md` P-13;
  it is not silently converted into write success.
- `st_dev` differs for every mount of the same export (each FUSE
  mount owns its anonymous device; no FUSE ABI exists for the daemon
  to override it). `st_ino` IS the server's inode number and is
  stable across mounts and server restarts. Tools that compare the
  (st_dev, st_ino) PAIR across two mounts of one export therefore see
  one file as two; within a single mount all identity is consistent.
- POSIX ACLs cannot round-trip: `setxattr(system.posix_acl_*)`
  succeeds but `getxattr` returns ENODATA because the client does not
  negotiate `FUSE_POSIX_ACL`, and requesting it would silently change
  create-time umask behavior. Consequence: ACL-restricted files on
  the server are judged by mode bits only through the mount. This is
  a deliberate decision for the trusted-token threat model.
- `security.*` / `trusted.*` xattrs do not round-trip: `getxattr`
  returns ENODATA (answered locally in the client, no round trip),
  `setxattr`/`removexattr` return EPERM at the server, and
  `listxattr` never lists them - a deliberate boundary against
  planting capabilities/LSM labels through a trusted token.
- Ordinary `O_APPEND` writes use protocol-v12 per-inode transactions across all
  RPC chunks of one FUSE write callback. Cooperating clients of one server
  cannot interleave another append transaction inside those callback chunks.
  This boundary is not an original-application-`write()` guarantee if Linux
  fragments a write before the FUSE callback, and it provides no atomicity
  against host-local writers or writers through an independent server. Busy
  replies (`retry_before_write`) certify that no byte was written before the
  client retries; ambiguous transport failures are not replayed.
  Delayed kernel writeback uses the WriteFH positional marker introduced in
  protocol v16: `tx_flags=8` alone and zero `append_tx_id` and `logical_size`.
  Version 3.0.0 peers must both speak protocol 18; the client and server reject
  any protocol-version mismatch. Marked writes are positional at the supplied
  offset on the same inode, not EOF append transactions. Negotiated kernel
  writeback is distinct from ordinary per-append direct writes: writable append
  opens use direct-IO so normal callbacks retain server-side append
  transactions, and only a
  cached writepage dispatched through an append handle takes the marked
  positional path. `O_APPEND` is an open-time snapshot, so later flag-only
  `F_SETFL` changes do not reconfigure this behavior (an existing limitation).
- Concurrent `syncfs` calls coalesce server-side via group commit
  (one `syncfs(2)` covers concurrent callers); single `fsync`
  durability is unchanged - it maps straight to a per-handle
  `fsync(2)`/`fdatasync(2)` on the server with no coalescing.
- `mtime` semantics: kernel writeback cache is off by default. An explicit
  `--kernel-writeback-cache` enables it and accepts the stale-mtime
  tradeoff (historically measured at ~6% write-throughput cost on the
  cited comparison), plus the cross-mount append-metadata limitation
  described above.
- `--read-only` (server) rejects every mutation with EROFS at the
  server, including `O_TRUNC`-style open flags; `--read-only`
  (client) mounts with FUSE `ro`.
- Normalized remote paths are retried one component at a time only after
  the normal confined `openat2` returns ENAMETOOLONG, including reconstructed
  hierarchies of `PATH_MAX` bytes or more produced by deep dirfd-relative
  operations. Each step retains `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`;
  intermediates use `O_PATH | O_DIRECTORY | O_CLOEXEC`, and the final open
  retains its requested flags. Wire-message and per-component NAME_MAX bounds
  remain enforced, as does symlink confinement. A genuine overlong userspace
  pathname is still rejected by the kernel before it reaches the server. The
  ordinary fast path is unchanged.
- After its last name is unlinked, an open inode's FGETATTR/statx_fh,
  FCHMOD, FCHOWN, FUTIMENS, and FTRUNCATE operations select a still-open
  handle with the same nodeid. They do not reopen the removed pathname or
  use the pathname read cache. No matching open handle produces EBADF.
  Every name of one backing `(st_dev, st_ino)` regular file shares one FUSE
  nodeid (protocol 17 carries `st_dev`), so hardlinked names share one kernel
  page cache and a reader through one name sees writes through another.
  Namespace and metadata changes invalidate all matching nodeid aliases;
  the client also advances its metadata generation and clears the positive
  L2 wholesale. Link establishes the new node's identity before alias
  notification. Cross-mount page caches are still not coherent.
- Masking setuid/setgid on create, mkdir, mknod, chmod, and fchmod is an
  intentional security policy and POSIX exception, not a fixed defect.
  When the client successfully negotiates `FUSE_HANDLE_KILLPRIV_V2`, the
  server also clears pre-existing setuid/setgid bits before writes, truncates,
  fallocate, and copy-file-range; bits that are already clear are preserved
  as clear rather than disabling other mode bits.
  Without that kernel capability, ordinary backend write clearing retains its
  prior semantics. Baseline spe/status mknod create/open inotify ordering remains a
  kernel-hook behavior with no safe daemon-side repair: FUSE has no
  FUSE_CREATE notification for this path, and the daemon does not synthesize
  extra events or claim a fix.

## Everyday use: vbaurfs, SSHFS, NFS, or Samba?

For ordinary file browsing, editing, builds, backups, and sharing a working
tree, the best choice is usually determined by **who the users are, which
machines they use, and how the server is administered** before raw throughput.
The short version is:

- **vbaurfs:** a few trusted Linux hosts sharing an explicit directory through
  two small programs, with a data path designed for throughput and the
  filesystem operations those Linux workflows expect.
- **SSHFS:** convenient, encrypted access when users already have SSH accounts.
  It normally requires no new storage service, but it inherits SFTP's operation
  and locking boundaries and is not a high-availability filesystem.
- **NFS:** managed shared storage for many Linux/Unix clients. Once provisioned,
  it is largely invisible to users, but identity mapping, exports, security,
  caching, and availability are administrative responsibilities.
- **Samba/CIFS:** a central share for Windows, macOS, Linux, and NAS estates,
  normally with real per-user identities and share-level access control. Its
  interoperability benefits come with identity, ACL, dialect, and POSIX-mapping
  considerations for Linux applications.

These are operating-model choices, not an assertion that one protocol is always
fastest. The measured results and their limits follow in [Performance
Evaluation](#performance-evaluation).

### Setup, credentials, and multi-tenancy

| Concern | vbaurfs | SSHFS | NFS | Samba/CIFS |
|---|---|---|---|---|
| Normal access path | One custom server per export; a FUSE client per local mount | A FUSE client speaking to an existing SSH/SFTP server | Kernel NFS client talking to configured NFS exports | Kernel `cifs.ko` client talking to an SMB server |
| Server administration | Start the binary for a chosen directory and address; minimal platform configuration | Usually administer ordinary SSH accounts and service policy, not a separate storage daemon | Normally provision exports and supporting services centrally; client mounts may be prepared by an administrator or automounter | Configure users/groups, shares, authentication, authorization, and often domain or NAS integration |
| Credentials | One shared secret, preferably in a regular `0600` token file | The user's SSH credentials: commonly a key or agent, with other methods as allowed by SSH policy | `AUTH_SYS` trusts client-supplied numeric IDs; Kerberos gives real user authentication and optional integrity/privacy | Per-user SMB/Kerberos/domain credentials, often backed by Active Directory, LDAP, or a local account database |
| Transport protection | **No encryption and no authenticated TLS server identity. Use only a trusted network or a separately protected path.** | SSH authentication and encryption | Security depends on configuration: `AUTH_SYS`, `krb5`, `krb5i`, `krb5p`, and available TLS options are not equivalent | SMB signing and encryption are configurable policies; selecting SMB3 alone does not prove either is enforced |
| Per-user authorization | **No independent per-user identity on the server.** The token gates connections; the server acts with its own OS privileges | The remote SSH account's normal server-side permissions apply | Server/host/user identity and export policy, UID/GID mapping, and available NFSv4 ACLs | Share ACLs plus the backing filesystem's NT/SMB identity and ACL model; POSIX mapping depends on the deployment |
| Mutually untrusted users | **Not the intended model. Do not share a token among users who need isolation from one another.** | Separate SSH accounts can be isolated, subject to normal host and file permissions | Appropriate when identity and export policy are configured deliberately; `AUTH_SYS` is not strong user authentication | A core strength of a correctly configured central SMB service |
| Clients and servers | A small number of trusted clients mounting one export is the natural fit. Every client runs a mount process; this is not a multi-server storage fabric | One SSH service can host many accounts and mounts. Client connection options affect parallelism, not failover | Commonly many clients per export, with mature client caching and operational tooling; capacity and HA depend on the actual server/backend design | Commonly many users and client operating systems per service. Clustering requires additional design; multichannel alone is not failover |

Credential setup deserves a distinction from daily credential use:

- **vbaurfs is intentionally simple:** generate a random token and distribute it
  privately to the client machines. Use `--auth-token-file`, not a token in a
  command line or other process-visible metadata; do not put the raw token in a
  saved preset. There is no account provisioning, directory service, ticket
  renewal, or individual client revocation model. The same simplicity means
  that sharing the token delegates the same broad trust to every recipient.
- **SSHFS often has the lowest initial credential cost** when SSH already works:
  `ssh user@host` and the mount can use the same key, agent, aliases, and server
  policy. Each user can mount through a separate account and be constrained by
  normal remote permissions. Managing keys and host verification still matters;
  avoiding a password prompt is not the same as removing authentication.
- **NFS is easiest for users after the administrator has made identities and
  mounts consistent.** `ls` or an editor should not require a separate login.
  Behind that convenience, numeric UID/GID consistency, ID mapping, and (when
  required) Kerberos credentials and ticket lifetimes must be designed rather
  than assumed. NFSv4 ACLs and POSIX ACLs are not automatically the same model.
- **Samba can provide excellent per-user and group behavior** for domain-joined
  or centrally administered machines. For standalone Linux mounts, a protected
  credentials file is generally preferable to putting a password in mount
  options; for managed domains, Kerberos can provide single sign-on. Check both
  share permissions and filesystem ACLs, and explicitly require the desired
  signing/encryption policy rather than relying on a marketing name or default.

vbaurfs's `default_permissions` mount does not turn its shared token into a
server-side per-user security boundary. The server's `openat2` confinement is a
different and useful property: it confines requests to the exported directory
using the server's OS privileges. Also note that the default mount does not
enable `allow_other`, so ordinary users of a client host do not automatically
share one local mount. These details matter when translating a convenient demo
into a shared service.

### Performance and latency in casual usage

Network filesystems should be compared by workload, not by one throughput
number. For example, opening a project with thousands of source files behaves
differently from copying one large image, and `fsync` measures different work
from a buffered write returned to the page cache.

| What matters in practice | vbaurfs | SSHFS | NFS | Samba/CIFS |
|---|---|---|---|---|
| Large sequential transfers | Purpose-built request framing, read-ahead, write coalescing, and multiplexed sockets avoid a general SSH stack on the data path | Straightforward and usable, but protocol, cipher, connection, and implementation choices can dominate transfer cost | Mature kernel-client data and cache paths; bandwidth depends on the server backend, network, mount version/options, and competing clients | SMB credits, leases/oplocks, caching, optional multichannel, and backend/network performance all matter |
| Small files, `ls`, `find`, and application startup | Short kernel attr/entry caches and batched/concurrent plumbing help repeated work; a cold remote operation still costs a network exchange | Metadata operations can be round-trip-sensitive; SFTP extensions, cache settings, versions, and cache configuration affect behavior | Kernel caching, revalidation, and NFSv4 delegations can make repeated access efficient, with corresponding consistency/config considerations | Attribute caching and SMB leases can help, but identity/ACL checks and POSIX/dialect mapping also affect the application-visible path |
| One user with a mostly read-only or warm working set | Read-ahead and reusable preset/tuning controls are useful; warm caches can eliminate many network operations | Often simplest if the SSH account is already available; encrypted/reconnectable access may outweigh peak throughput | A warm, correctly configured NFS mount can feel very close to local storage for ordinary workloads | Often convenient for centrally shared documents and mixed-desktop access, not just bulk data movement |
| Concurrent readers and writers | Multiple outstanding data operations are a design goal. Lock forwarding exists, but global cache coherence and lock recovery have explicit limits | Concurrent data throughput depends on SSHFS version/options such as `max_conns`; there is no server-enforced SFTP byte-range lock protocol | Integrated lock/state mechanisms and client-cache delegation are designed for many-client sharing, not just one mount | Leases/oplocks coordinate client caching; SMB byte-range locks, POSIX locks, and mount options must be understood rather than conflated |
| Disconnections and server restarts | Use explicit request/stall timeouts when unbounded waiting is unacceptable. Locks are not recreated, and this is not a transparent failover service | SSHFS reconnect support exists, but application/open-file state and locks are not generally restored | Mature retry and session/recovery behavior depends on version and mount policy; no automatic universal HA follows from using NFSv4 | Durable/persistent handles and clustering are deployment features, not automatic properties of every Samba share |

Network round-trip time dominates sufficiently small synchronous operations at
any protocol layer. More connections or a large block size can improve parallel
throughput without making a serial `stat`-`close`-`fsync` chain faster. For
normal use, test the actual pattern: cold versus warm directory traversal,
editing and saving files, compiler/small-file workloads, sustained copies, the
required flush policy, and the number of simultaneous clients.

The repository's controlled two-host measurements show why vbaurfs can be a
better Linux choice for some of these workloads and why that is not a universal
ranking: vbaurfs has substantial advantages in some reading and metadata cases,
while other configurations and workloads favor SSHFS or local storage. There is
no equivalent mounted-Linux comparison here for Samba, and the measured NFS
mounts belong to different production deployments. Their protocol-client or
real-system observations must not be presented as fair throughput ratios
against vbaurfs. Use the linked benchmark evidence to select an experiment for
your own machines, not to predict a score for arbitrary storage.

### Clients, tenants, and service boundaries

For **one user or one trusted machine pair**, all four can present an ordinary
mounted directory, and administrative convenience plus the actual file pattern
should decide. vbaurfs's advantage is that it combines SSHFS-like explicit
startup with a protocol specialized for Linux file access and configurable
pooled I/O. It does not require setting up an NFS export, an SMB domain/share
suite, or a new SFTP service just to expose one directory.

For **a few cooperating Linux clients**, vbaurfs can be attractive when every
host is trusted and the export has a well-understood lifecycle. Applications
still must tolerate the documented time-limited metadata visibility,
interruption behavior, and lock boundaries. A shared token is not user-level
access control, and a successful copy is not proof of strong cross-client
coherence or durable group sharing.

For **many independent users or a long-lived central service**, NFS or Samba is
normally the more appropriate foundation. They offer established administrative
identity, mount, authorization, and client-management models. They also cost
more operational setup up front, and neither magically supplies replication,
zero-downtime failover, or identical behavior on every backend. A deployment
should test the expected client count, server CPU/backend limits, and failure
behavior rather than extrapolating from a single two-host benchmark.

For **mixed operating systems**, Samba usually has the practical advantage.
vbaurfs is Linux-only, and SSHFS is primarily a good choice when each client has
explicit SSH access. For a **home directory or departmental share**, real user
and group identities generally matter more than avoiding a little protocol
machinery. For a **private VM, container, or development-host export**, those
central identity features may be unnecessary complexity.

### Why a Linux user might choose vbaurfs

1. **It keeps ordinary Linux file semantics at the center.** Besides normal
   reads, writes, directories, and links, it supports ownership, modes,
   timestamps, `user.*` xattrs, `statx`, `copy_file_range`, and forwarded file
   locks with documented limits. That is a better fit for Linux working trees
   and tools than assuming a lowest-common-denominator remote-file interface.
   It is not a claim of complete POSIX or ACL parity.
2. **An export has a very small operating footprint.** One server exports one
   explicitly selected directory, the client mounts it through FUSE, and a
   saved, secret-redacted preset makes routine reuse predictable. It is useful
   when a user wants a storage mount without deploying a broader storage,
   domain, or login-service architecture.
3. **The data path is built for Linux file performance rather than merely SSH
   access.** Pooled request multiplexing, read-ahead, write coalescing, bounded
   server workers, and response batching make sense when transferring large
   files or running parallel I/O over a trusted LAN. The linked measurements
   demonstrate advantages for particular workloads, not an unconditional win.
4. **Path confinement is deliberate.** `openat2` rejects paths that escape the
   selected export through `..`, absolute paths, or symlinks at any component.
   This anchors the server to its export without exposing an interactive SSH
   shell. It complements, but does not replace, network protection and user
   authorization.
5. **Performance is observable and repeatable.** Both binaries expose opt-in
   metrics; `--dump-config` shows the resolved configuration while removing the
   raw token; the repository contains workload programs and raw benchmark
   receipts. Users can distinguish network, cache, serialization, queueing, and
   backend behavior instead of guessing from one transfer speed.

The right boundary is equally clear. **Do not choose vbaurfs as a general
replacement for a managed NFS or Samba service** when you need encrypted public
or untrusted-network transport, independent user identities, central ACLs and
quotas, many mutually untrusted tenants, Windows/macOS clients, cluster HA, or
transparent lock/state recovery. Its current compatibility limits are part of
the choice as well: see [Known
limitations](#known-limitations-see-docsposixmd-for-the-full-ledger) and the
[POSIX compatibility ledger](docs/posix.md).

**Bottom line:** choose vbaurfs for a **trusted, explicitly scoped, Linux-only
export** when you want SSHFS-like operational simplicity with a filesystem data
path designed for Linux workloads. Choose SSHFS when existing SSH credentials
and encrypted access are the priority, NFS for a managed Unix/Linux shared
storage service, and Samba when heterogeneous clients and per-user share
administration are central. vbaurfs is better where its narrower trust and
scale model is exactly what you need; it is not a universal network-storage
winner.

For protocol-specific preconditions and primary sources, see the detailed
[four-filesystem comparison](docs/network-filesystem-comparison.md#the-four-direct-rivals-at-a-glance).

## Performance Evaluation

### Network filesystem comparison

This section compares vbaurfs with SSHFS, NFS, SMB/Samba, and other network or
distributed filesystems without treating unlike measurements as one universal
throughput ranking. The complete methodology, ranges, feature matrices, protocol
qualifications, raw-evidence links, and primary sources are in [Network
Filesystems: Performance and Linux Filesystem
Semantics](docs/network-filesystem-comparison.md).

A [16 KiB buffered append experiment](docs/benchmark-results/2026-11-26/buffered-append/README.md)
beat cached SSHFS for a single writer even including final fsync and close,
but was first rejected because a previously cached hardlink on the same mount
could still return the old EOF. The [hardlink coherence
follow-up](docs/benchmark-results/2026-11-26/hardlink-coherence/README.md)
fixed that and two related stale-page causes, then reran the matched study on
the repaired protocol-17 binary. Buffered append was 3.87x/3.97x faster than
strict at 64/128 MiB and 1.18x/1.15x faster than cached SSHFS, with slower p99
writes and final fsync. It ships as opt-in `--buffered-append`; strict remote
acknowledgement remains the default.

The [current-tree scorecard](docs/benchmark-results/2026-11-27/scorecard/README.md)
runs one battery (sequential and random I/O, append, metadata, `ls -l`,
untar) against SSHFS 3.7.3 and 3.7.7 x4 on the lab pair, with added-RTT arms
(1, 5 and 20 ms) and a cold-cache, disk-backed read run. On the LAN vbaurfs
leads every cell except strict 16 KiB append (0.86x). With added RTT it
trails in QD32 random read, QD1 and QD32 random write and strict append,
each bounded by client-side concurrency or the strict acknowledgement
contract; the bundle gives the measured bounds. [READDIRPLUS record
linking](docs/benchmark-results/2026-11-27/readdirplus-linking/README.md)
made an `ls -l` of 2000 files 5.2x faster on loopback (2002 lookups to 2).
The historical [per-inode open-mode experiment](docs/benchmark-results/2026-11-28/per-inode-open-modes/README.md)
measured one 4 GiB write-only stream at 1.20x cross-host (9/9 rounds), but its
tail and client-resource costs prevented adoption as the default. Version
3.0.0 instead keeps coherent cached writes on pre-6.6 kernels. Those pinned
experiment measurements are retained as history, not as results for the final
3.0.0 candidate or substitutes for its gate.

A separate [source-bound private follow-up](docs/benchmark-results/2026-11-21/followup.md)
reports higher vbaurfs medians in 14 of 17 controlled comparisons, three
remaining lower medians, and a symmetric allocation counterfactual.

A subsequent [source-bound, tmpfs-backed direct-response
validation](docs/benchmark-results/2026-11-21/direct-response/tmpfs-validation/README.md)
recorded the candidate above the maximum cached-SSHFS median among all three
arms in both full legs for all 17 metrics, and above the stronger SSHFS
3.7.7-uncached median across those legs in all nine uncached metadata phases.
Independent tmpfs roots on the two hosts replaced the earlier shared-NFS
backend for this experiment. The baseline vbaurfs also led the same cached SSHFS
references in all 17 metrics, and the candidate trailed its own baseline in two sequential
1 MiB read medians. The full receipts, repetitions, selection rule, and backend
limits apply; this is not a universal 17/17 ranking or a shared-NFS result.

The original comparison below remains an immutable point-in-time result.

A later [seven-workload protocol closeout](docs/benchmark-results/2026-11-21/protocol-closeout/README.md)
keeps its original three-repetition measurements separate. Those timings precede
the verified pending-write overlap correction and are not a post-fix performance
A/B. Bounded protocol controls are retained separately.

A subsequent [current-client validation](docs/benchmark-results/2026-11-21/current-client-validation/README.md)
repeats the byte-identical workload definition with the rebuilt overlap-corrected
client and a hash-matching server. In that separate three-repetition run, three
median comparisons favor SSHFS (append and QD1 and QD32 4 KiB random write)
and four favor vbaurfs (append-reopen, mmap read, synchronous write, and warm
reread). The full report retains every trial and the wide QD32 reference range.
It is an observational follow-up, not a tightly paired A/B that isolates the
ordering correction's performance effect, and it does not replace any other
experiment's scope or limitations.

The subsequent [paired write-path study](docs/benchmark-results/2026-11-21/write-path-paired/README.md)
uses nine adjacent candidate/frozen-baseline comparisons plus nine
placebo/baseline comparisons, with alternating execution order. Its
QD1 direct-write candidate has a 4.965x median per-repetition speedup over the
frozen baseline, faster in all nine pairs. The same study does not demonstrate
an improvement in its separate 64 MiB append, terminal-sync, and close workload.

A [separate three-arm QD1 comparison](docs/benchmark-results/2026-11-21/write-path-reference/README.md)
uses the exact same final candidate against two SSHFS 3.7.7 configurations,
with nine trials per arm and all 27 raw records validated:

| SSHFS 3.7.7 reference | Median vbaurfs/reference per-repetition ratio | vbaurfs faster | Minimum observed ratio |
|---|---:|---:|---:|
| Default cache settings | 1.224x | 9/9 | 1.010x |
| Uncached metadata configuration | 1.299x | 9/9 | 1.031x |

These are bounded LAN/tmpfs observations, not universal performance rankings,
confidence intervals, or proofs about disk-durable writes. The archived candidate
`src/client.cpp` is SHA-256 `f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999`;
its presence is a measurement pin, not a claim about source-version equality
with this documentation commit. Earlier comparison tables and the append limits
remain intact.

A separate [full and selective pinned-source comparison](docs/network-filesystem-comparison.md#pinned-source-full-and-selective-matrix-at-2206802f)
uses commit `2206802faff498577bf7a0dddc5e817b6339a5db`. Under its controlled
LAN/tmpfs fixture, vbaurfs has the higher median against the strongest cached
SSHFS arm in 10 of 17 primary comparisons and in all nine separately uncached
metadata phases. Direct and parallel reads favor it, but buffered reads and
the measured large-transfer and random-write workloads favor SSHFS. In the
separate two-workload phase, vbaurfs's medians are 20.9 MiB/s (4 KiB QD1 random write) and 21.7 MiB/s
(QD32), versus 129.3 and 132.9 for default SSHFS 3.7.7. This result does not
merge with the older candidate QD1 study or imply a source-change regression;
its [raw receipts and validation/cleanup records](docs/benchmark-results/2026-11-21/2206802f-sshfs-W4035v/README.md)
are retained separately.

A later [small-suffix transport gate study](docs/benchmark-results/2026-11-22/small-suffix-loadgate/README.md)
uses adjacent-pair and placebo-controlled experiments to show a bounded append
improvement, not a broad QD1/QD32 random-write win. In its separate broader
matrix's original internal-bandwidth comparison, the candidate leads the
selected cached-SSHFS reference in all 17 primary
comparisons and the uncached SSHFS reference in all nine metadata comparisons,
but has only sequential 1 MiB buffered, fsync,
and four-job writes. It does not retest the random-write cases. The candidate
has a higher median than its own vbaurfs baseline in just one of 17 primary
comparisons; the chronological blocks neither establish a general transport
improvement nor prove sixteen source-caused regressions.

A subsequent [paired read-cache and allocation study](docs/benchmark-results/2026-11-22/read-cache-and-fallocate/README.md)
found no demonstrated gain from changing the default direct-read mode: nine
candidate pairs had a 1.022456x median gain but only five favorable outcomes,
inside the measured placebo range. Its four-job write study used five explicit
`fallocate=none`/default pairs per target to attribute the complete-trial
deficit to preallocation/setup, not to a speculative worker-count increase.
With that application choice, vbaurfs and four-connection SSHFS measured 1227.3
and 1217.9 MiB/s respectively. This is not permission to skip required
allocation reservations, and no product default was changed. The bundle keeps
the configs, payload/capability boundaries, rejected controls, raw receipts,
byte identities, post-capture guard replay, and offline verifier separate.

An earlier large-read pipeline study (reported as a 10.031% median paired
elapsed-time reduction for fixed 1 MiB warm-tmpfs reads) is no longer cited:
its evidence bundle was never committed and is absent from the tree, git
history, scratch storage and filesystem snapshots, so its figures cannot be
re-derived. Treat that result as unverified.

The later [bounded-worker wakeup experiment](docs/benchmark-results/2026-11-23/latency-optimization/README.md)
keeps the broader controlled baseline separate from a five-pair server-only
experiment. The candidate did not demonstrate a speedup: median
candidate/baseline ratios were 0.9883 for IOPS, 1.0164 for mean completion
latency, and 1.0510 for p95 completion latency. The bundle retains all ten
validated QD32 trials, the broader 240-trial comparison, binary/source
provenance, opt-in scheduler counters, and the complete `make check` result.
This negative trial is not an SSHFS comparison and does not rewrite any
earlier dated benchmark.

A separate [client FUSE reader-concurrency study](docs/benchmark-results/2026-11-23/reader-concurrency/README.md)
examines the existing `--fuse-read-threads` option, rather than server wakeups.
Its median paired direct-read QD32 gains were 67.308% for 8 to 16 readers and
26.316% for 16 to 32 readers, with all five pairs favorable to the larger
reader count. The separate QD1 result was 4.743% lower for 32 versus 16,
favorable in only one pair. This supports trying 32 readers for a matching
deep-read workload, not a universal default or a general filesystem ranking.
The report retains the A/A variability controls, SSHFS reference arms,
sequential and buffered controls, callback peaks, and frozen evidence.


A later [append and bounded response-publication study](docs/benchmark-results/2026-11-23/response-publication/README.md)
measures the remaining small-synchronous-I/O limitation with a source-pinned
client and server. Its first 16 KiB append baseline was 87.934 MiB/s, versus
359.466 MiB/s for the strongest SSHFS 3.7.7 arm. A private response-publication
candidate measured 87.736 MiB/s versus 88.493 MiB/s for the immediate control,
so it did not demonstrate an append improvement and was not promoted. Its
separate synthetic-delay protocol probe proved the limited early-publication
mechanism, not a user-workload speedup. All 36 clean trials, content hashes,
RPC counters, exact executables, source snapshots, and offline negative controls
are retained.

A later [bounded append-retry pacing study](docs/benchmark-results/2026-11-24/append-retry-boundary/README.md)
changes only the client's busy-append retry delay from 1 ms to 50 us; it does
not reopen the rejected ordered-pipeline or protocol-v16 prototype. Across nine
alternating two-mount, same-file 16 KiB append pairs, the candidate and baseline
have median rates of 147.516 and 124.691 MiB/s respectively (18.306% B/A gain),
with the candidate faster in all nine pairs. Its median paired gain of
23.007 MiB/s exceeds the baseline-versus-baseline placebo maximum absolute pair
delta of 11.081 MiB/s, but misses the predeclared 20% promotion threshold. It
was therefore not promoted as a fixed-delay-only change. The retained evidence
includes all trials and warmups, source/binary identities, payload negative
controls, an explicit startup-failure diagnosis, deferred-error coverage, and a
self-checking offline evidence verifier.

A subsequent [immediate-first append retry study](docs/benchmark-results/2026-11-24/append-immediate-retry/README.md)
is now the production behavior. On the first server-certified pre-write busy
response, an append RPC retries immediately; sustained contention then uses
50 us follow-up delays. A separate paired study measured 159.613 versus
127.011 MiB/s (25.668%), with nine favorable pairs out of nine, and met all
three predeclared adoption criteria. The working-tree client was byte-matched
to that measured candidate. Exact shared-file payloads and the existing
deferred-error/synchronous-I/O checks passed. These are contended two-mount
16 KiB append results, not universal single-client, WAN, disk-durability, or
network-filesystem rankings, and they are not an incremental comparison with
the older fixed-delay executable. No early response or ambiguous payload replay
was introduced.

A subsequent [bounded server append-wait study](docs/benchmark-results/2026-11-25/append-gate-wait/README.md)
tested a 250 us server-side gate wait against the then-current pinned client and
server. Its shared pooled medians were 183.115 and 179.868 MiB/s (+1.805%),
but only six of nine candidate pairs were favorable, and its +1.105 MiB/s
median pair delta did not exceed the 24.779 MiB/s largest absolute placebo
delta. Shared client busy retries fell from 506 to zero. The mechanism engaged,
but the predeclared adoption gates did not all pass, so the server candidate was
not promoted and no production source or default changed. This incremental
result is not additive with the older client-only gain. The report preserves
the complete paired data, source patch, executable identities, adversarial
offline verification, and cleanup receipts.

For FIO workloads, that original comparison sums FIO-internal per-job bandwidth
and expresses it in MiB/s. A separate [complete-trial derivation](docs/benchmark-results/2026-11-22/small-suffix-loadgate/complete-trial-comparison/comparison.md)
instead divides aggregate direction-specific `io_bytes` by each whole FIO
process wrapper interval, using the same 400 external trial values. Its cached
comparisons favor vbaurfs in 16 of 17 metrics (seven of eight FIO workloads plus
all nine cached metadata operations); unchanged metadata remains operations/s.
`multi-write-1m-x4` is the FIO exception. This is an offline reanalysis, not a
new measurement campaign, and the original 17/17 tables remain preserved.

The evidence remains deliberately separated:

- **Controlled mounts:** vbaurfs, SSHFS 3.7.3, SSHFS 3.7.7, and client-local
  tmpfs used the same two LAN hosts, network, binaries, workload order, and
  memory-backed exported data.
- **NFS production mounts:** NFSv3 and NFSv4.1 observations describe real but
  different servers, routes, security, backends, and mount options. They are not
  a protocol-version ranking or a controlled comparison with the FUSE mounts.
- **Rootless Samba:** authenticated `smbclient` transfers measure whole CLI
  protocol-transfer cost, not a `cifs.ko` mount or POSIX metadata workload.
- **Sourced feature analysis:** CephFS, Lustre, BeeGFS, Storage Scale, OpenAFS,
  9P, and the other alternatives are assessed by architecture and documented
  semantics, without invented cross-study performance numbers.

The controlled figures below are medians over **five measured repetitions** in
MiB/s. Local tmpfs is a reference, not another network protocol. The full report
contains the observed ranges, cache controls, validation rules, and raw trials.

| Workload | local tmpfs | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 |
|---|---:|---:|---:|---:|---:|
| `write-buffered-1m` | 1343.2 | 174.2 | 518.6 | 527.7 | 575.5 |
| `read-buffered-1m` | 1782.5 | 402.4 | 541.9 | 510.5 | 552.2 |
| `read-direct-1m` | 1825.4 | 941.8 | 371.5 | 389.8 | 379.0 |
| `write-fsync-1m` | 839.7 | 156.0 | 413.0 | 441.6 | 466.4 |
| `multi-read-1m-x4` | 2151.5 | 1281.7 | 735.8 | 828.6 | 762.2 |
| `multi-write-1m-x4` | 1817.5 | 307.0 | 676.8 | 692.5 | 1142.2 |

These rows expose workload-specific strengths rather than an aggregate winner:

- vbaurfs trailed SSHFS on buffered, fsync, and parallel writes in this study.
- vbaurfs led single-connection SSHFS 3.7.7 on direct reads and four-job reads;
  buffered reads favored SSHFS. Four SSHFS connections improved parallel writes
  substantially but did not improve four-job reads in this run.
- At 4 KiB QD1 random read, vbaurfs achieved 4755.7 reads/s versus 3160.0 for
  single-connection SSHFS 3.7.7. At QD32 their positions reversed: 5399.4 versus
  9072.0 reads/s. Local tmpfs was far faster at both depths, so neither network
  result establishes local-equivalent behavior.
- Default-cache metadata outcomes were mixed: vbaurfs led every SSHFS arm on
  `mkdir`, `create_write_close`, `stat`, `unlink`, and `rmdir`, but trailed every
  SSHFS arm on `open_read_close`, `chmod`, `rename`, and `readdir`.
  With the documented uncached options, vbaurfs exceeded SSHFS 3.7.7 in all nine
  metadata phases by 1.309x-1.524x. That does not prove stronger cross-client
  coherence, and it does not erase local tmpfs's large metadata advantage.

The separate NFS observations and signed/encrypted Samba transfers are useful
for understanding those deployments, but their server, security, cache, and
client differences preclude direct ratios against this table. The raw TCP
baseline is likewise a synthetic transport reference, not a filesystem score.

Selection should begin with required semantics and operating model:

| Requirement | Main candidate | Important qualification |
|---|---|---|
| Trusted-host throughput research and simple Linux exports | **vbaurfs** | Prototype security, coherence, locking, and failure boundaries apply. |
| Managed Unix/Linux multi-client storage | **NFSv4.1/v4.2** | Mature kernel integration; ACL, xattr, Kerberos, caching, and HA need deliberate configuration. |
| Windows, macOS, Linux, Samba, and NAS interoperability | **SMB3 / Samba** | Verify Unix Extensions, identity, ACL, locking, case, and symlink behavior. |
| Ad hoc encrypted access through an existing SSH account | **SSHFS** | Easy to deploy; no general ACL/xattr support or server-enforced byte-range locking. |
| Self-hosted replicated or erasure-coded distributed storage | **CephFS** | A full storage platform with MON/MGR/OSD/MDS operations, not a lightweight export. |
| Large managed HPC parallel-I/O clusters | **Lustre, BeeGFS, or Storage Scale** | Specialized architecture and administration; small two-host results are not representative. |
| Wide-area, mostly read-oriented distributed caching | **OpenAFS** | Cell/volume administration, AFS ACLs, callbacks, and close-centric writes differ from local POSIX. |
| Lightweight VM/host or explicit-dialect resource sharing | **9P / VirtFS** | Semantics depend on dialect, transport, cache mode, and server; VirtFS is not virtio-fs. |
| Object/blob workloads accessed by simple mount-based tools | **Object adapters such as s3fs/goofys** | Object stores do not become coherent POSIX filesystems; prefer the native object API when possible. |

The detailed report also covers GlusterFS, WebDAV/davfs2, OrangeFS, MooseFS,
LizardFS, shared-block GFS2/OCFS2, virtio-fs, and the primary-source references
for every feature claim.

vbaurfs's performance results do not relax its comparison boundary:

- It is a **trusted-host prototype** using plain TCP and a shared cleartext
  connection token, without TLS or independent per-user authentication.
- The server operates with its own OS privileges inside an `openat2`-confined
  export. This is server-privilege confinement, not user impersonation; every
  token holder must be trusted, and client-side `default_permissions` is not a
  server authorization boundary.
- Default attribute/entry caches are time-limited and per mount, so another mount
  can serve stale metadata until its caches expire. The optional metadata L2
  cache is disabled by default, and there is no server-recall cache protocol.
- Locks are forwarded and cross-client enforced, but deadlock detection is
  absent, blocking waiters are capped at four, and locks are not recreated after
  a server restart.
- There is no cluster failover, replication, or distributed cache coherence.
  POSIX ACLs and privileged xattrs do not round-trip, and other intentional
  compatibility restrictions remain.

See [`docs/posix.md`](docs/posix.md) and [Known
limitations](#known-limitations-see-docsposixmd-for-the-full-ledger) for the
full ledger. A measured performance advantage does **not** make vbaurfs a general
NFS or Samba replacement.

### Measurement and instrumentation

`vbaurfs` has opt-in metrics around the current hot paths: client FUSE/RPC latency, read-ahead and writeback behavior, metadata memoization, connection-pool request multiplexing, server dispatch latency, path read-cache behavior, scheduler queue pressure, response batching, server read-buffer pool reuse/allocation pressure, and selected filesystem syscalls.

Example measurement run:

```sh
umask 077
openssl rand -hex 16 > vbaurfs.token

VBAURFS_METRICS=1 VBAURFS_METRICS_FILE=/tmp/vbaurfs-server-metrics.csv \
  VBAURFS_METRICS_INTERVAL_SECONDS=5 \
  ./build/vbaurfs-server --export /srv/share --listen 0.0.0.0:9900 --auth-token-file ./vbaurfs.token

VBAURFS_METRICS=1 VBAURFS_METRICS_FILE=/tmp/vbaurfs-client-metrics.csv \
  ./build/vbaurfs-client --server server.example.com:9900 --mount /mnt/vbaurfs --auth-token-file ./vbaurfs.token

tools/benchmark.sh --mount /mnt/vbaurfs --local /srv/share --output build/benchmarks/latest
```

The benchmark helper expects the client to already be mounted. It writes `results.csv` and `run-context.txt` under the output directory, covering sequential I/O, random reads, concurrent reads, small-file creation, metadata stats, and directory scans. In `results.csv`, metadata/count workloads use `bytes=0`; compare them with `items` and `items_per_second` rather than MiB/s. `status` is `ok`, `failed`, or `skipped`; failed/skipped rows set rate fields to `-1` and explain the non-ok row in `reason`. Compare those results with the metrics snapshots to decide whether the next optimization should target TCP socket buffers, FUSE concurrency, read-ahead depth, direct-read bypass, write coalescing, metadata cache policy, scheduler pressure, response batching, read-buffer pool pressure, syscall cost, or round trips.

Benchmark scripts that launch binaries follow the same build-directory layout by default: `BUILD=release` uses `build/`, while `BUILD=native-release` uses `build/native-release/`. You can also set `VBAURFS_BUILD_DIR`, `VBAURFS_CLIENT`, or `VBAURFS_SERVER`/`VBAURFS_SERVER_BIN`, or pass explicit flags such as `tools/param-sweep.sh --client build/native-release/vbaurfs-client --server-bin build/native-release/vbaurfs-server`.

To isolate vbaurfs protocol/runtime overhead from FUSE and server filesystem syscalls, run the client in synthetic RPC benchmark mode against a normal server:

```sh
./build/vbaurfs-client --server server.example.com:9900 --auth-token-file ./vbaurfs.token --benchmark upload --benchmark-mib 256
./build/vbaurfs-client --server server.example.com:9900 --auth-token-file ./vbaurfs.token --benchmark download --benchmark-mib 256
```

This uses the vbaurfs connection pool, framing, server scheduler, and response path, but the benchmark opcodes only consume or generate memory-backed payloads.

For a raw TCP baseline without FUSE, filesystem syscalls, RPC dispatch, or serialization beyond a tiny header, run:

```sh
./build/tcp-throughput --server --listen 127.0.0.1:19931
./build/tcp-throughput --client --connect 127.0.0.1:19931 --mode upload --mib 256
./build/tcp-throughput --client --connect 127.0.0.1:19931 --mode download --mib 256
```

Use upload as the rough lower-bound comparison for vbaurfs sequential writes, and download for sequential reads. `--mib` sets the client transfer size in MiB; use `--bytes` when an exact byte count is needed.

For in-process protocol and serialization microbenchmarks, run `./build/microbench`; it emits CSV and exits non-zero if any sub-benchmark records `status=failed`.

## Current Protocol / FUSE Coverage

- hello / compatibility check
- `getattr`
- `readlink`
- `readdir` (path and handle-backed)
- `readdirplus` (path and handle-backed)
- `read` (including handle-backed reads)
- `mkdir`
- `unlink`
- `rmdir`
- `mknod`
- `symlink`
- `rename` (including `renameat2` `RENAME_NOREPLACE`/`RENAME_EXCHANGE`, protocol v11)
- `link`
- `truncate`
- `open`
- `create`
- `write` (including handle-backed writes)
- `setxattr`
- `getxattr`
- `listxattr`
- `removexattr`
- `chmod`
- `chown`
- `utimens`
- `release`
- `fsync`
- `fsyncdir`
- `fgetattr`
- `fchmod`
- `fchown`
- `ftruncate`
- `futimens`
- `fallocate`
- `copy_file_range`
- `statfs`
- `syncfs`
- `statx` (path and handle-backed)
- `flock`
- POSIX record locks (`fcntl`/`lockf`, wire opcodes Lock/GetLock, cross-client enforced)
- synthetic benchmark source/sink opcodes for protocol/runtime throughput testing

This is enough for basic browsing, file reads, and simple file creation / overwrite workflows.

## Limitations and Security Model

- Regular file I/O uses server-side handles. Directory opens also allocate remote handles so the FUSE daemon can set `cache_readdir` and use handle-based directory reads, with path-based fallbacks when a server-side directory-handle operation is unavailable.
- `copy_file_range` is handle-based, so it currently only covers opened regular files, matching the current open-handle model.
- The transport is still simple TCP, but the client now multiplexes in-flight requests over pooled sockets using request IDs, trims idle spike connections above the configured minimum, adapts multi-window sequential read-ahead per handle, relies on FUSE attr/entry/readdir caches first for metadata, can optionally enable a per-UID/GID metadata L2 cache, and pipelines ordered asynchronous writeback plus larger socket buffers and vectored frame writes to cut syscall overhead; there is still no shared page cache or cross-handle data cache sharing.
- The client always mounts with FUSE `default_permissions`; the server-side access boundary is the shared-secret token and the server process privileges. Anyone with the token can issue direct protocol requests, so every token holder must be trusted.
- Coherence is per mount, not global: metadata operations issued through one mount (e.g. a Truncate or WriteFH on mount A) do not invalidate other mounts' client-side attr/entry caches, so a second mount can serve stale size/mtime for up to its own `--attr-timeout`/`--entry-timeout` (plus `--metadata-cache-timeout` when that L2 cache is enabled). Mounts of the same export are also independent sessions for the server-side path-read cache; treat cross-mount staleness windows as an accepted tradeoff, and set those timeouts to 0 when tight cross-mount coherence matters.
- The server now feeds requests into a configurable bounded worker pool. Requests are classified latency/normal/bulk for *admission control* (a bulk-reservation cap and per-session queue-depth caps keep bulk bursts from starving latency work of queue space), and sessions are hash-routed across executor shards, each drained from its own FIFO by its workers in batches, with a dedicated batched sender queue per client session. The default worker cap was lowered to `min(16, max(4, 2xncpu))` (from `min(32, ...)`): a 2026-10-21 cross-host sweep measured the resolved-32 pool trailing 16 workers by +32.3% single-client sequential-write on a 256-core host (8 workers trailed it further, at +47.5%) while 8/16/32 ran indistinguishable under 4-client load; the cap change lands on hosts with more than 8 CPUs (9-15 CPUs resolve 2xncpu -> 16, 16+ CPUs 32 -> 16, 8 or fewer unchanged) and keeps `worker_count * 64 = 1024` admission queue slots where 8 would halve them.
- Speed/compatibility knobs (2026-10-20/21 full-options sweep, iml39->iml310, 25GbE): `--workers 16` (new default) is the single measured winner; overriding it to 32 loses ~32% single-client sequential-write throughput on high-core hosts (up to ~47% at 8), and to 8 costs half the admission queue depth for no measured gain on any phase. The two direct-I/O flags are compatibility knobs, not tuning knobs: `--no-direct-read` dropped the read phases by 55-63% versus the default path, and `--no-direct-write` alone or paired with `--kernel-writeback-cache` dropped the write phases by 50-72% with fsync losing 48-54% (the kernel writeback cache is auto-disabled while direct-write is on; see docs/posix.md P-13). `--read-ahead-size 1M` / `--read-prefetch-depth 0|8` variants that layer on `--no-direct-read` inherit those losses; the read-ahead and prefetch knobs at their shipped defaults were confirmed NO-DIFF against defaults. `--max-send-batch-messages 64` was a screening WIN that did not reproduce in the confirm battery (R_SEQ2 median -160.1 MiB/s vs the 273.8 MiB/s null floor, mixed signs) and is held as a false positive, not a default-change candidate.
- `rename2` (`RENAME_NOREPLACE`, `RENAME_EXCHANGE`) is implemented end-to-end (protocol v11: the Rename wire request carries the flags; the server calls `renameat2(2)` on its confined dir fds; `RENAME_WHITEOUT` is rejected with EINVAL).
- The server defaults to loopback-only and requires an auth token from `--auth-token-file`, `--auth-token`, or `VBAURFS_SERVER_AUTH_TOKEN` unless `--insecure-no-auth` is explicitly set. The auth token is sent in the clear on the wire (plain TCP), so it protects against casual scanning and accidental cross-connection but not against an active network attacker. It also does not make untrusted clients safe: a malicious token holder can send requests directly. TLS and stronger client authentication/authorization are not implemented yet.
- `--dump-config` clears raw `auth-token` values; prefer `auth-token-file` entries in saved presets.
- Open flags are sanitized: rare flags (`O_EXEC`/`O_SEARCH`, `O_TTY_INIT`) are rejected with EINVAL, and `O_TMPFILE` opens are refused with EOPNOTSUPP via the FUSE layer's ENOSYS guard (the kernel then answers O_TMPFILE locally for the connection lifetime), while `O_PATH` and `O_NOATIME` are accepted. Every path is resolved under the export root with `openat2` using `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`, so the kernel rejects any escape from the export root via `..`, absolute paths, or a symlink at any component (not just the leaf). `openat2` support is required.
- Directory entries are fetched from the server in bounded protocol pages, but the current FUSE layer still materializes one client-side listing buffer per open directory. The client caps that buffer at 1 GiB and returns `EOVERFLOW` beyond that instead of growing without bound.
- The focus is still ease of setup and simple performance wins before exact POSIX behavior.

## License

`vbaurfs` itself is released under GPL version 3 only
(`GPL-3.0-only`); see [LICENSE](LICENSE). Third-party components retain
their own licenses and are not relicensed by this choice; see below.

### Third-party components (vendored)

vbaurfs statically links and vendors the following third-party code. If you
redistribute vbaurfs binaries, your distribution must also satisfy these
licenses:

- **libfuse** (`vendored/libfuse/`): the FUSE implementation the client links.
  Licensed under LGPL-2.1 (`vendored/libfuse/COPYING.LIB`); `COPYING` carries
  GPL-2.0 text present in the upstream tree, and
  `include/fuse_kernel.h` is dual-licensed
  `(GPL-2.0 WITH Linux-syscall-note) OR BSD-2-Clause` (its SPDX line).
  Because the client links libfuse statically, the LGPL requires that you
  ship (or offer, on the LGPL's terms) the libfuse object files or source so
  the library can be relinked or replaced, and include the LGPL text and
  copyright notice. How to treat the GPL-2.0-flagged files in a combined
  distribution is a license-election decision for the distributor; this
  README states the licenses, it does not elect them.
  Note that the vendored snapshot is a fork (mergerfs lineage) and is not
  a specific upstream libfuse release; the vendored tree is the authoritative
  source. Many fork files carry no per-file license header;
  `vendored/libfuse/LICENSE-NOTES.md` states which license applies to each
  file class (LGPL-2.1 for the fork-authored/unnoted files; fuse_kernel.h
  dual as above).
  The vendored tree additionally contains two GPL-2.0-notice utilities
  (`vendored/libfuse/util/fusermount.cpp`,
  `vendored/libfuse/util/mount.mergerfs.cpp`); they are outside the LGPL
  blanket, are never linked into the vbaurfs client, and are no longer
  built by the vendored tree's default build nor installed setuid by its
  default `make install` [PR-012 review 2026-11-05]. Building
  (`make utils`) or installing the setuid root helper
  (`make install-utils`) there is an explicit deployer decision to satisfy
  GPL-2.0 obligations on their own.
- **CLI11** (`vendored/CLI11.hpp`): CLI 2.7.2, license in
  `vendored/CLI11.LICENSE` (3-clause BSD; keep the copyright notice).
- **fmt** (`vendored/fmt/`): version 12.2.1; the MIT notice (with an
  object-code exception) lives inside `vendored/fmt/format.h` (there is no
  separate LICENSE file in this vendored snapshot); keep that notice with
  the source files.
- **moodycamel concurrentqueue** (`vendored/moodycamel/`): dual-licensed,
  Simplified BSD (stated in the header comment) or Boost Software License
  (referenced `LICENSE.md` is not vendored); the election belongs to the
  recipient of the code, and the header comment carries the notice.
- **Jeff Preshing lightweight semaphore** (adapted in
  `vendored/moodycamel/lightweightsemaphore.h`, and used through the blocking
  queue and `vendored/libfuse/include/bounded_queue.hpp`): separate zlib
  terms, including `Copyright (c) 2015 Jeff Preshing` and the three license
  conditions, are preserved in that header. Cameron Desrochers' adaptation is
  identified there as well. The concurrentqueue BSD/Boost election does not
  replace this separate notice.
- **scope_guard** (`vendored/scope_guard/scope_guard.hpp`): version 0.10.0,
  MIT License, stated in the header (`SPDX-License-Identifier: MIT`); keep
  that notice with the header.

Redistributors should verify the current terms in the vendored trees before
shipping; the pointers above are a map, not a substitute for the license
texts.

