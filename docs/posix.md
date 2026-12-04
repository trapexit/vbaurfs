# POSIX compatibility ledger - vbaurfs

Status categories:
- CONFIRMED - reproduced by execution this campaign (session of
  2026-10-15, or the dedicated verification pass dated below).
- CODE-DERIVED - established by reading the code path, not yet
  executed.
- UNVERIFIED - plausible gap, needs a targeted test.

Each entry lists the relevant code path and the fix plan. Test evidence
references `tools/test-posix-compat.sh` (written alongside this
document; legs map 1:1 to the entries). Entries dated 2026-10-15/16 and
the gate evidence at the end are historical protocol-v11 baseline results,
not claims about a later integrated run. The "Current source behavior"
section below is separately CODE-DERIVED from the current tree;
naming a regression leg documents its coverage, not an observed result.

## Confirmed (historical protocol-v11 baseline)

### P-1. Historical: mmap() failed with ENODEV on direct-IO handles (then-default mount) - baseline GAP (kernel-bound)
- Evidence: 2026-10-15 POSIX suite; mmap of any file failed with
  errno 19 under default `--direct-read`; the same probe passed on a
  `--no-direct-read` remount (bytes reached the server, verified
  server-side). 2026-10-16: the client now requests
  FUSE_CAP_DIRECT_IO_ALLOW_MMAP best-effort; the lab kernel (5.14,
  RHEL 9.6) does NOT advertise the cap (metric
  `client.fuse.direct_io_allow_mmap_unsupported` = 1), so mmap stays
  ENODEV there. The request is correct and future-proof: on kernels
  with FUSE 7.39+ support (upstream Linux 6.6+) mmap works on the
  default mount with no further change.
- Code path: `configure_file_info_cache_flags` (client.cpp) sets
  `direct_io=1` on every readable handle by default; init now requests
  the cap when capable.
- Impact: every mmap consumer (compilers, editors, debuggers, sqlite
  WAL shm) hard-fails on the default mount on pre-6.6 kernels.
- Fix: cap request landed (best-effort). Remaining action is the README
  note: on kernels < 6.6, mmap users must mount with
  `--no-direct-read`.

### P-2. Historical POSIX record locks - baseline VERDICT: PARTIAL (forwarding + blocking F_SETLKW + EINTR fixed; originally handle-OFD-keyed, no EDEADLK, lost on server restart)
- Original gap: `fuse_lock_cb` returned -ENOSYS; locks were per-mount
  only (CONFIRMED cross-mount 2026-10-16 before the fix).
- Fix implemented 2026-10-16: `fuse_lock_cb` forwards via new wire
  opcodes Lock (46) / GetLock (47); the server maps them onto
  F_OFD_SETLK / F_OFD_GETLK on the handle's open file description, so
  inode identity, range arithmetic, split/merge, and lifetime (release
  or connection drop) are the kernel's, not ours.
- Semantics actually provided (documented divergences from classic
  POSIX, both inherent to remote lock serving):
  - F_SETLKW (blocking) BLOCKS: the client retries the Lock RPC on
    EAGAIN with a 20ms backoff until the lock is free (fixed
    2026-10-16, same pattern as flock). Verified live 2026-10-16:
    a contended F_SETLKW blocked >=2s, then acquired the lock after
    release (suite leg P02c measures elapsed >= 2.0s).
  - F_SETLKW is interruptible: the client tracks FUSE_INTERRUPT by
    the interrupted request's unique id and fails a blocked F_SETLKW
    with EINTR when a signal arrives (verified live by leg P02c:
    SIGALRM while blocked -> errno EINTR).
  - Concurrent blocking waiters are capped at 4 (shared counter with
    flock). The 5th concurrent waiter fails with ENOLCK (a POSIX-
    listed fcntl error; flock overflow stays EWOULDBLOCK).
  - There is NO deadlock detection: two waiters contending for each
    other's locks spin until one is interrupted, hits the waiter cap
    (ENOLCK), or the lock is released. POSIX allows EDEADLK but does
    not require it; documented here instead of implemented.
  - locks are keyed by open file description, not by process: two
    handles to the same file from one client DO conflict with each
    other. NOTE: this is a DESIGN CHOICE, not a FUSE limitation -
    fuse_lk_in carries the per-process lock_owner (and a pid), and
    the client already keys posix_lock_owners on it. The server maps
    every owner of a handle onto the handle's single OFD. The fix
    path (deferred) is one OFD per (handle, lock_owner) with an
    owner -> pid map for F_GETLK replies; cost: an fd per active
    lock owner per file, owner-lifetime management, and GetLock
    routing by owner.
  - F_GETLK reply reports pid 0 (OFD locks have no owner pid).
  - Server restart (or any EBADF reopen) drops every held lock: the
    lock lives in the server kernel on the handle fd, so after a
    restart the client's reopen gets a new OFD with no locks. Same
    consequence as flock today; NOT retried automatically.
- Verified cross-mount (two mounts of one export): exclusive record
  lock blocks the other mount (EAGAIN), disjoint ranges coexist, read
  locks coexist with read locks, partial unlock frees only the range,
  F_GETLK probe reports the conflicting lock; close/kill release legs
  in tools/test-posix-compat.sh.
  - Owner-set mechanics (client side): the set of lock_owners that have
    locked through a handle gates the flush-path F_UNLCK. The owner is
    erased only when the unlock covers the whole file (start 0, len 0);
    a partial unlock keeps the owner so the close-time flush still
    releases the remaining range server-side.
- Protocol bump: kProtocolVersion 9 -> 10 (v10 = Lock/GetLock); the
  same round's rename2 work further bumped 10 -> 11 (v11 = trailing
  flags field on the Rename request, see P-11). The cascade test
  tripwire was updated to 11.
- Client cap: FUSE_CAP_POSIX_LOCKS is now REQUESTED (was explicitly
  cleared pre-fix).

### P-3. BSD flock blocking requests returned EWOULDBLOCK instead of blocking - VERDICT: FIXED (client-side blocking retry)
- Clarification after re-read: blocking flock IS supported and
  coherent; the gap is narrower - see the code-derived note in P-2's
  neighborhood: server forces LOCK_NB and returns EWOULDBLOCK; the
  CLIENT does not translate this into a blocking wait, so
  `flock(fd, LOCK_EX)` (blocking, no LOCK_NB) on a contended file
  fails with EWOULDBLOCK immediately instead of blocking until the
  lock is free. POSIX/Linux flock(2) without LOCK_NB must block.
  (Checked in the verification suite leg; reclassified below if the
  client already retries.)
- Impact: applications using blocking flock (lock-file patterns,
  crontab-style serialization) get spurious EWOULDBLOCK.
- Fix: client-side blocking loop on EWOULDBLOCK for the duration of
  the request (bounded by a backoff; the kernel FUSE request is
  already async so this does not pin a server worker).

## Code-derived (historical protocol-v11 baseline unless updated below)

### P-4. Historical: O_APPEND atomicity was per-write-RPC, not per-write()-call - baseline VERDICT: OK-DOC (structural)
- Code path: O_APPEND writes are never coalesced/async'd client-side
  (write path forces sync flush for O_APPEND handles,
  client.cpp:3574/3626), and the server performs one write(2) per
  WriteFH RPC (server.cpp:1390-1397, kernel-atomic). Correct for a
  single writer; for MULTI-writer O_APPEND with records >1 MiB
  (FUSE caps each write at ~1 MiB), one logical write() arrives as
  several server write(2)s and another client's bytes can interleave
  between them. POSIX documents O_APPEND atomicity per write() call;
  at the FUSE protocol level the kernel splits large writes, so no
  implementation can provide whole-write() atomicity beyond the
  per-request granularity without out-of-band serialization.
- Verdict: structural limitation above the FUSE callback boundary, not a
  claim of whole-write() atomicity. Protocol v12 serializes one complete
  callback among cooperating clients of one server. It cannot reconstruct
  application syscall boundaries if the kernel has already fragmented them.
- Current runtime coverage: P04C verifies per-writer order, all 32 whole-record
  hashes, and exact size/EOF for 64 KiB writes through two mounts. P04B uses a
  complete two-cursor replay for 16 MiB writes: every physical byte must match
  the next byte of one of the two ordered logical streams, and both streams
  must be fully consumed. Thus valid kernel-fragment interleaving is accepted,
  but byte corruption and reordered records are rejected. Neither test claims
  whole-write() atomicity or coverage of host-local/independent-server writers.

### P-5. privileged xattr namespaces rejected (security.*, trusted.*)
- Code path: `xattr_namespace_restricted` (common.hpp:95); the server
  refuses get/set/remove with EPERM and filters listxattr. The client
  additionally answers security.*/trusted.* getxattr locally with
  ENODATA (client.cpp getxattr fast path).
- Impact: `setfattr -n trusted.foo`, file capabilities (setcap), and
  SELinux labels cannot round-trip. Local ext4 allows trusted.* for
  root and security.* to LSMs. On a multi-tenant server this is a
  deliberate security boundary (README states the token-holder trust
  model), so this is a documented incompatibility, NOT to be fixed;
  list it so the suite does not flag it as a bug.
- Action: none (documented restriction). The suite should assert
  EPERM/EACCES behavior is CONSISTENT (listxattr never lists them,
  getxattr ENODATA/EPERM, setxattr EPERM).

### P-6. open() flag allowlist drops O_PATH/O_TMPFILE/O_NOATIME and exotic flags - PARTIAL (O_NOATIME fixed; O_PATH works; O_TMPFILE clean EOPNOTSUPP, not implemented - deferred gap)
- Code path: `sanitize_open_flags` (common.cpp:968): allowed mask covers
  conventional flags, the kernel-internal 0x8000 bit, and O_NOATIME. Linux also
  forwards internal FMODE_EXEC bit 0x20 when opening a program for execve; that
  is distinct from unsupported user-facing O_EXEC. The server accepts it and
  strips only that bit before backend openat2, which rejects it with EINVAL.
  O_TMPFILE, O_EXEC/O_SEARCH, and O_TTY_INIT remain rejected with EINVAL.
- O_NOATIME: accepted in the open-flag allowlist and preserved on the internal
  read-only descriptor used for cached write backfill. The original flag
  acceptance leg remains in P06. `tools/test-open-modes.py` checks a readable,
  cold 0600 partial write through `O_WRONLY|O_NOATIME` against the old atime,
  a fresh sentinel mtime, and exact whole-file contents. This mounted control
  checks atime only if the kernel happened to request a page-fill read.
  Native plain-read and O_NOATIME-read controls preflight the backend's atime
  behavior, so a `noatime` backing filesystem cannot satisfy the test vacuously.
- Follow-up 2026-12-03/04: the call-scoped read-only descriptor preserves
  `O_NOATIME` from the original write-only open. A separate protocol-v18 control
  opens visible O_WRONLY handles and issues ReadFH directly. It checks exact
  backend bytes, an atime advance for a readable plain open, unchanged atime
  for O_NOATIME, and EACCES plus unchanged atime for an unreadable 0200 file
  handled by an unprivileged backend. It therefore exercises the real read
  dependency without assuming a particular cold-write kernel/cache policy.
  The retained separate write-permission/backend-read limitation is below.
- O_PATH: actually WORKS (probe 2026-10-16): the kernel completes an
  O_PATH open in the VFS with empty fops and never sends FUSE_OPEN, so
  the allowlist is bypassed entirely. Measured through the mount:
  open(O_PATH) ok, stat and fstat agree on the inode. No code change
  was needed; the earlier "rejected" reading was wrong.
- O_TMPFILE: the kernel sends the dedicated FUSE_TMPFILE opcode
  (not FUSE_OPEN with O_TMPFILE). Before the fix the vendored libfuse
  `fuse_lib_tmpfile` called the NULL `f.ops.tmpfile` and segfaulted
  (verified via kernel dmesg "segfault at ip 0"), killing the mount
  (subsequent ops: ECONNABORTED/ENOTCONN). Fixed 2026-10-16:
  `fuse_lib_tmpfile` now checks `f.ops.tmpfile` first and replies
  ENOSYS; the kernel caches the no-tmpfile result and answers
  EOPNOTSUPP locally for the rest of the connection lifetime (one
  round trip total). Probe 2026-10-16 shows errno 95 with the mount
  still serving (post-probe stat ok). Full O_TMPFILE support would
  need a new wire opcode, server-side openat2(O_TMPFILE) + linkat
  naming, and an anonymous-inode lifecycle: out of scope this round.
- Exotic flags (O_EXEC/O_SEARCH/O_TTY_INIT) still rejected: document.

### P-7. mknod only creates regular files (device nodes impossible)
- Code path: fuse_mknod_cb forwards mode+rdev; server handle_mknod
  calls mknod(2). Device nodes work IF the server runs as root; as
  non-root mknod of S_IFBLK/S_IFCHR fails with EPERM (correct
  behavior, matches local fs). S_IFIFO (FIFO) works.
- Impact: none for FIFO; device-node creation matches local
  permission semantics. Not a gap; suite should verify FIFO + EPERM
  for device nodes as non-root. (Note: the server runs requests as
  its own identity; if the server runs as root, a CLIENT user could
  create device nodes - that is a trust-model question already
  documented.)

### P-8. st_blocks/st_blksize reported by the server's local filesystem
- Code path: stat/attr serialization passes the server-side struct
  stat through. For sparse files created via truncate this matches
  local behavior (server ext4/XFS values), so `du` on the mount equals
  `du` on the server. Correct per POSIX (values are implementation
  defined). Not a gap.

## Linux extensions

### P-16. fallocate mode passthrough - VERDICT: OK
- Verified 2026-10-16 via ctypes fallocate syscall: FALLOC_FL_PUNCH_HOLE|
  KEEP_SIZE round-trips; st_blocks drops and the punched region reads as
  zeros. (Original harness used fcntl.fallocate, which does not exist in
  Python's fcntl module; rewritten with the raw syscall.)

### P-L2. copy_file_range (Linux ext, wire op exists) - VERDICT: OK (verified live 2026-10-16)
- Wire opcode CopyFileRange; both handles are server-side and the copy
  runs as SYS_copy_file_range on the server's export fds
  (server.cpp copy_file_range_handles); client dispatches via
  fuse_copy_file_range_cb (client.cpp:6336).
- Verified live 2026-10-16 (devin3 probe through a live mount):
  cross-file offset copy of 8 bytes src@4 -> dst@8 landed exactly;
  src untouched; src/dst inodes distinct with nlink 1 (no nlink/
  hardlink side effects); count beyond EOF clamped to the real byte count
  (asked 64, copied 16).
- Native comparison update (2026-12-02): the earlier same-file-overlap
  expectation was wrong. Both tmpfs and NFS references on Linux 5.14 rejected
  the tested overlap (src@2 -> dst@5, count=8) with EINVAL, whether sharing
  one descriptor or using separate source/destination descriptors. The mounted
  test therefore requires EINVAL and unchanged bytes for that request instead
  of memmove behavior. It still requires two successful cross-file copies to
  reach the transport; the overlap may yield one additional RPC depending on
  Linux pre-dispatch validation.
- The "mismatched filesystems" EOPNOTSUPP case cannot arise: both
  handles live on the one exported filesystem of the one connected
  server, so EXDEV is structurally impossible here.

### P-L3. ACLs (system.posix_acl_access / default) - Linux ext - GAP (documented, no fix)
- Probe (2026-10-16): setxattr(system.posix_acl_access) succeeds through
  the mount (the server does not restrict the system.* namespace), but
  getxattr immediately after returns ENODATA(61): the kernel FUSE layer
  strips/ignores the attribute on read because the client never requests
  FUSE_POSIX_ACL.
- Consequence: ACLs cannot round-trip; and with default_permissions (the
  client's mount mode), any ACL-restricted local file is judged ONLY by
  mode bits through the mount - a local-fs ACL that restricts access has
  no effect through the mount (potentially MORE accessible than local).
- Fix considered and REJECTED this round: requesting FUSE_CAP_POSIX_ACL
  makes the kernel stop applying umask on create/mkdir/mknod and pass
  ctx->umask to the fs; the server runs umask(0) with no ACL awareness,
  so the client would have to apply the mask AND skip it when the parent
  has a default ACL (kernel pre-folds default-ACL modes) - that check
  costs an extra round trip per create and needs server-side default-ACL
  knowledge. Not worth it for the lab-host threat model (single token
  holder = single trusted user); recorded here so nobody re-derives it.
- Verdict: GAP (set-ok/get-ENODATA); documented limitation.

### P-L4. mmap on direct-IO handles - see P-1 (FUSE_CAP_DIRECT_IO_ALLOW_MMAP).

### P-L5. syncfs/SyncFs group-commit (Linux ext) - VERDICT: OK (implemented; durability group-bounded)
- syncfs is implemented in server.cpp sync_export() with group-commit
  coalescing: concurrent syncfs requests merge onto one export flush;
  durability is bounded by the group-commit window. fsync is a plain
  per-handle ::fsync/::fdatasync with no coalescing. Documented; no
  fix needed.

## Verified (historical suite legs, 2026-10-16)

### P-9. fsync durability contract across server crash
- Question: does FSync per-file + SyncFs actually fsync(2)/syncfs(2)
  server-side, and does the client's flush path issue FSync on close?
  Suite leg: write, fsync, verify server-side file is complete
  (server-side content check via the export dir), and check the
  server's FSync handler maps to fsync(2) on the handle fd.
- VERDICT: OK - suite leg P09 (gate evidence above: "P09: OK" in the
  gated SUMMARY); FSync maps to fsync(2) on the handle fd server-side.

### P-10. unlink-open-fd semantics (POSIX: data lives until last close)
- Question: after unlink through the mount while an fd is open, does
  the server keep the inode alive until the handle is released
  (POSIX), or is the file's space reclaimed immediately / handles
  broken? Suite leg: open fd, unlink, read through fd must return the
  original content; write through fd must succeed (POSIX: writes to
  unlinked file succeed).
- Code note: server openat2-confined handles keep the fd; unlink
  removes the dentry; the fd keeps the inode referenced.
- VERDICT: OK - suite leg P10 proves it: read and write through the
  fd succeed after unlink, content intact.

### P-11. renameat2 RENAME_EXCHANGE / RENAME_NOREPLACE - VERDICT: FIXED (implemented end-to-end 2026-10-16)
- Implementation (2026-10-16): rename2 is now supported at every
  layer. The vendored libfuse `fuse_lib_rename2` decodes the
  FUSE_RENAME2 request (fuse_rename2_in: newdir + flags, then the
  two NUL-terminated path strings), calls the high-level
  `fuse_operations.rename2` handler, and keeps the kernel-visible
  node cache consistent: on RENAME_EXCHANGE it swaps the cached
  (dir, name) entries in place (rename_exchange_node) instead of
  using rename_node, which would drop the target's node.
- Wire: the existing Rename opcode (10) gained a trailing uint32
  flags field (protocol v10 -> v11, handshake-gated so mixed-version
  pairs never connect). The client sends from + to + flags; the
  server rejects unknown bits (and NOREPLACE|EXCHANGE combined) with
  EINVAL, then calls `::syscall(SYS_renameat2, ...)` on its
  confined dir fds with the raw flags (flags == 0 is plain-rename
  semantics, so the same opcode covers the old path).
- Verified live 2026-10-16 (suite leg P11, devin3): NOREPLACE onto
  an existing target fails EEXIST with both files intact; NOREPLACE
  onto a new name succeeds and moves the content; EXCHANGE swaps the
  contents of both files; plain os.rename() still works.
- Remaining caveats: RENAME_WHITEOUT is rejected (needs CAP_SYS_ADMIN
  server-side, deliberately unsupported); on a read-only server
  flagged renames return EROFS like plain renames.

### P-12. hardlink creation across export boundary and symlink following
- Question: link() and symlink() with absolute targets pointing
  outside the export: symlink is stored as text (fine); hardlink
  targets must be confined (openat2 semantics). Suite leg: link()
  targeting a path inside the export works; the server must reject
  escapes (openat2 confinement). Verify readlink/abs-symlink to
  /etc/hostname still resolves through the mount (it does - the kernel
  follows the symlink locally; only the final component resolution is
  server-side).
- VERDICT: OK - suite leg P12 (link inside export works, escapes
  rejected by openat2 confinement, symlink resolution correct).

### P-13. mtime did not advance on write through the default mount - VERDICT: FIXED (writeback cache auto-disabled with --direct-write)
- Evidence (four-point probe, iml310, 2026-10-16; mount
  vs server-export stat before/after a write):
  - default config: fstat(stale), stat-m(stale), stat-e(server: ADVANCED),
    after-close stat-m(stale). Server inode is correct; every
    kernel-visible stat is stale.
  - `--no-kernel-writeback-cache`: fstat ADVANCED, stat-m ADVANCED.
  - `--no-direct-write`: fstat ADVANCED, stat-m ADVANCED.
- Root cause: the default mount requests FUSE writeback cache AND marks
  write-only handles direct-IO (`--direct-write` default on). Under the
  writeback cache the kernel owns inode mtime for cached pages and does
  not adopt the server's attr on write replies; direct-IO writes bypass
  `file_update_time`, so no one updates the kernel-side mtime until the
  next full attr refresh. Disabling EITHER the writeback cache or
  direct-write restores POSIX mtime semantics.
- Impact: mtime-based polling (make, rsync, backup scans) sees stale
  mtimes indefinitely on the default config for written files.
- Fix options measured (A/B on iml310, same server, same-session
  alternating configs; RDWR sequential 1 GiB in 1 MiB writes, 4 KiB
  small writes, 8x32 MiB parallel write-only):
  | config | seqrw RDWR | small 4k | par 8x32 |
  |---|---|---|---|
  | default (wb+dw) | 2084 MB/s | 253 MB/s | 2728 MB/s |
  | --no-kernel-writeback-cache | 1937 MB/s | 264 MB/s | 2563 MB/s |
  | --no-direct-write | 2412 MB/s | 100 MB/s | 1738 MB/s |
  `--no-direct-write` costs 60% of small-write throughput (it drops
  the 1 MiB coalescing that direct-write bypasses the BDI for);
  `--no-kernel-writeback-cache` costs ~6% on the same legs. Fix
  chosen: (b) - do not request the writeback cache when direct-write
  is on, BUT scope it to explicit intent to avoid overriding a
  user-set flag: track whether `--kernel-writeback-cache` was passed
  (CLI11 `.configurable` count) and only auto-disable when the user
  did not set either flag; help text and README updated.
- Alternative rejected: FUSE_NOTIFY_INVAL_INODE after each write
  (extra kernel round trip per write; must be sent outside the op
  handler, adding cross-thread plumbing for a smaller win).
- ACTION taken 2026-10-16: scoped auto-disable implemented
  (inline in main, client.cpp ~6349-6356; explicit-flag check is
  app.count("--kernel-writeback-cache") at ~6267; only when
  --direct-write is on and the flag was not passed explicitly;
  metric client.fuse.writeback_cache_disabled_by_direct_write) +
  durable P13 suite leg (green across 3 runs).
  Stale behavior remains ONLY if the user explicitly requests the
  writeback cache; mtime then follows the cached-page flush timing.
- Follow-up fixed 2026-12-02: a partial-page cached write on a write-only
  handle failed with EBADF. The kernel issues a read-for-write FUSE_READ on
  that handle when its page is not already complete (reproduced by the
  fresh-mount, un-stated hardlink-alias case). The server was issuing pread
  on an O_WRONLY backend descriptor. `read_handle` now reopens that leased
  regular-file descriptor read-only through `/proc/self/fd`, verifies its
  inode identity, and uses the independent descriptor only for that call;
  the original writer and rename/unlink semantics are preserved. The
  preserved old server still returned EBADF under the same regression;
  the fixed release server accepted the write and returned the exact
  expected 8192-byte alias contents. Regression coverage is the
  `fresh_mount_unstated_alias` phase of `tools/test-hardlink-visibility.py`.
- RETAINED backend-read-authority incompatibility: a normal Linux owner can
  `pwrite` a 0200 file without read permission. For a partial cached write,
  the kernel/cache policy can request the old page through the server. When
  it does, the read-only reopen of the write-only backend descriptor creates
  a fresh backend DAC check; it does not inherit read access from the client's
  write authorization. An unprivileged backend without effective
  CAP_DAC_OVERRIDE or another lawful read capability therefore returns
  EACCES for an unreadable 0200 file and leaves the original bytes unchanged.
  On Linux 5.14, owner-UID/process controls with no capabilities, both native
  0200 controls (plain and O_NOATIME) wrote the exact 100-byte patch and left
  the proper atime behavior; the mounted plain and no-atime configurations
  returned EACCES and left all 8192 bytes unchanged. This establishes the
  authority difference when a read is required, not that every cold write
  requires a backend read.
  `--no-direct-write --no-direct-read` with zero metadata, attr and entry
  timeouts selects coherent cached IO; the kernel remains free to complete
  a write without soliciting a fill. The open-mode regression accepts EACCES
  only when this authority limitation applies, checks complete backend bytes
  for either success or that error, and requires a readable 0600 O_NOATIME
  write to leave atime unchanged. Native atime preflight plus direct ReadFH
  controls make the latter timestamp assertion non-vacuous without requiring
  a cold mounted write to cause any particular read or timestamp change.
  A privileged backend identity has different permission behavior; all three
  direct read controls must then succeed. No privileged impersonation,
  temporary-chmod workaround, O_RDWR upgrade, zero-fill substitution,
  direct-write invalidation, or other cache/coherence shortcut was adopted.

### P-14. utimensat UTIME_NOW/UTIME_OMIT + ns precision
- VERDICT: OK (verified 2026-10-16 via ctypes utimensat: exact ns
  round-trip beyond 2^31 seconds, UTIME_OMIT preserves atime,
  UTIME_NOW updates mtime).

### P-15. read-only mount enforcement - VERDICT: FIXED (server + client flags added)
- Confirmed 2026-10-16: no --read-only client or server flag existed
  (help output inspected).
- Fix implemented: `--read-only` on the SERVER (a dispatch-level guard
  rejects every mutating opcode with EROFS before any handler runs;
  reads, xattr reads, FSync/FSyncDir/SyncFs, Release and GetLock stay
  available) and `--read-only` on the CLIENT (mounts with FUSE `ro`).
  Server-side is the security boundary; client-side keeps the kernel
  from sending mutating requests at all. Open carries mutation intent
  in its flags, so `handle_open` additionally rejects
  O_WRONLY/O_RDWR/O_TRUNC/O_CREAT/O_APPEND with EROFS (a plain
  opcode-level allowlist would have let Open(O_TRUNC) truncate a
  read-only export - caught by the runtime leg).
- Verified (tools/test-posix-compat.sh P15 leg, fresh-port server with
  --read-only): open(O_RDONLY)/read/getxattr work; open-for-write,
  open(O_TRUNC), mkdir, unlink, chmod, rename, symlink all EROFS;
  close() clean; the export file is byte-identical afterwards.
- Suite leg P15 also proves the O_TRUNC hole the opcode guard alone
  would have missed.

### P-16. fallocate mode passthrough
- (Duplicate removed 2026-10-16; this is the original open-question
  copy. Verdict lives in the Linux-extensions section above: VERDICT OK,
  verified 2026-10-16 via ctypes fallocate syscall, PUNCH_HOLE|KEEP_SIZE
  round-trips, st_blocks drops, hole reads zero. P16 suite leg green.)

### P-17. st_dev differs per mount; st_ino is server-stable - VERDICT: OK-DOC (st_dev divergence unfixable; st_ino proven identical)
- Finding (probe 2026-10-16, two concurrent mounts of one export,
  iml310): st_ino IS the server's inode number on every mount - the
  client mounts with use_ino and passes st.st_ino through
  (client.cpp attr fill and dirent fill). Measured: ino1 == ino2 ==
  537923943, including hardlinks. Restart stability PROVEN live
  2026-10-16 (not just code-derived): killed the server, restarted it
  on the same port/export, remounted - stat st_ino was identical
  before, on the surviving mount, and after remount (537923934 in the
  restart probe; the two inode numbers are two DIFFERENT probe files,
  not an inconsistency). The value is the export fs inode.
  What differs per
  mount is st_dev (measured dev 62 vs 60): each FUSE mount gets its own
  anonymous device.
- Consequence: identity checks that compare the (st_dev, st_ino)
  PAIR across two mounts of the same export (rsync/cp hardlink
  detection across mounts, find -samefile, tar heuristics) report
  one file as two. Within a single mount everything is consistent
  (nlink correct, hardlinks detected), provided the export contains
  no server-side submounts (see the submount hazard below).
- Why st_dev cannot be unified: fuse_attr carries no device field -
  the kernel uses the mount's own superblock device for every attr,
  and there is no FUSE ABI for the daemon to override it. The
  original ledger claim that inode numbers differ per mount was
  WRONG (corrected 2026-10-16); the divergence is st_dev only.
- Suite leg P17 now asserts st_ino equality across mounts and
  records the st_dev difference.
- Submount hazard (documented 2026-10-16, code server.cpp:1024):
  path confinement uses RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS but
  NOT RESOLVE_NO_XDEV, so an export that CONTAINS server-side
  submounts exposes those filesystems through the mount. Since every
  file is reported under the single FUSE st_dev and st_ino is the
  server-side inode, two DIFFERENT files on two submounted
  filesystems that happen to share an inode number collide on the
  (st_dev, st_ino) pair inside one mount. Plain exports (the lab
  default) are unaffected. If this matters, either keep exports
  submount-free or set RESOLVE_NO_XDEV in kConfinedResolveFlags
  (which then makes submount paths unreachable instead).

### P-18. directory read-ahead / huge directories (readdir cookie stability)
- Question: cookies are server-side telldir positions; a directory
  mutated between readdir calls must not corrupt the stream. Suite leg
  exists in test-readdir-rewind.sh (PASS 2026-10-15, 90000 entries);
  The extra leg shipped in tools/test-posix-compat.sh (P18: create +
  delete during iteration, no dup/skip/EIO) and passes; the suite
  emits "P18: OK". VERDICT: OK.

## Current source behavior (CODE-DERIVED; notes span protocol v16 through protocol v18)

This section records the current implementation separately from the
historical diagnostics above. Version 3.0.0 uses wire protocol 18; the
handshake rejects older peers, so client and server must be upgraded together.
This section is not a substitute for the parent's runtime receipts.

### P-1. Default mmap/exec compatibility without dropping direct network reads
- The client still requests `FUSE_CAP_DIRECT_IO_ALLOW_MMAP` when the kernel
  offers it. When that capability is absent and `--direct-read` was left at
  its default, readable handles no longer set FOPEN_DIRECT_IO. They remain
  kernel-buffered so mmap and ELF executable loading can work on old
  kernels, while `ReadFH` replies still use the direct network receive path.
  Only FOPEN_DIRECT_IO is suppressed; server RPC reads are not converted to
  the buffered client read-ahead path.
- An explicit `--direct-read` retains the legacy behavior and its old-kernel
  mmap/ENODEV limitation. Without the capability, the kernel (before Linux
  6.6) also never drops cached pages on a direct-I/O write, so a page-cached
  reader could see stale or zero bytes after a partial-page write through a
  direct write-only handle (measured on 5.14 with an earlier client). The
  default therefore keeps write-only handles on the same coherent page cache
  whenever readable handles use it, rather than adopting the experimental
  per-inode direct-open policy. Same-file writers retain kernel inode-lock
  serialization. `--keep-cache` preserves cached pages across opens. The
  explicitly unsafe `--fast-write-only` override keeps every write-only
  handle direct and accepts stale cached readers. With the mmap capability,
  or with explicit `--direct-read`, write-only handles keep direct-IO and
  parallel direct writes. Strict and buffered arm coverage is provided by
  `tools/test-hardlink-visibility.py`; this source-derived description is not
  a current execution claim. When kernel writeback is negotiated, writable
  `O_APPEND` handles are also direct-IO so ordinary appends retain
  server-side EOF selection; on kernels without the mmap capability those
  handles have the same ENODEV limitation, and a reader that already cached
  the partial last page may read zeros there after a same-page append (known
  opt-in exception; `tools/test-hardlink-visibility.py --only writeback`).

- Execution requires a second boundary conversion: the server accepts the
  FUSE-forwarded internal FMODE_EXEC bit 0x20, then strips only that bit before
  backend openat2. A direct native control accepted flags 0x0 but rejected
  0x20 with EINVAL. With this conversion, a copied `/bin/true` executed with
  rc 0 through the mount and matched the backend's byte content exactly.
  The guard for unsupported user-facing O_EXEC/O_SEARCH flags is unchanged.

### P-L2. Mounted copy_file_range harness coverage (current candidate)
- `tools/test-posix-compat.sh` includes a mounted P-L2 verdict in addition to
  the historical targeted probe above. Its cases cover offset copies with an
  unchanged source, distinct and hardlinked-file identity/metadata rules,
  native rejection of the overlapping request above, and an EOF-clamped count.
  It exercises the actual FUSE-to-server `copy_file_range` path rather than
  inferring coverage from the opcode's presence.
- Execution receipt (2026-12-02): the protocol-18 run passed both valid
  transport cases and printed `CopyFileRange RPCs=2`. The kernel rejected the
  overlapping request with native EINVAL before dispatch, so no third RPC was
  expected. The corrected executable suite exited 0 and printed
  `SUMMARY: 22 ok, 2 gaps, 0 unverified`. The two documented gaps remain the
  explicit legacy-direct-read mmap case (P01) and the deliberate ACL
  non-round-trip (PL3).

### P-2. Owner-keyed POSIX locks (protocol v12)
- Lock and GetLock requests now encode, in source order,
  `handle:u64, type:i32, start:i64, len:i64, lock_owner:u64, pid:u32`.
  The client supplies FUSE `ffi->lock_owner` and actual `ctx->pid`.
  ClientInstanceID remains the scope that disambiguates owners; PID and
  lock_owner are identity metadata, not authorization credentials.
- The server retains an independent reopened backend open file description
  per `(ClientInstanceID, lock_owner, st_dev, st_ino)`, not per vbaurfs
  handle. `F_OFD_SETLK`/`F_OFD_GETLK` on those descriptions remain the
  backend kernel's arbitration, so independent opens/hardlinks share inode
  semantics and conflicts with host-local users retain backend semantics.
  Different descriptors belonging to one POSIX owner no longer conflict
  merely because they reached the server through different handles.
- Whole-file F_UNLCK closes/erases only the caller's owner context. Unlock
  by another owner is a no-op. Partial unlock is sent to the backend and
  subtracts only that owner's mirrored ranges; split/coalesced disjoint
  remainders keep the context alive. A fork child closing an inherited fd
  uses a different owner and therefore does not erase the parent's locks.
- F_GETLK uses the caller's own owner context, preserving the backend OFD
  rule that the caller's own ranges do not conflict. For a conflict matching
  a mirrored vbaurfs range the response supplies that owner's stored real
  PID. Otherwise it preserves the backend-returned PID (including
  host-local conflicts); pid 0 is no longer a blanket vbaurfs reply.
- The original client blocking retry, EINTR handling, four-waiter cap and
  ENOLCK overflow behavior remain. There is still no EDEADLK detector.
  Locks still disappear on server restart and are not remade after reopen.
- Regression coverage exists in `tools/test-posix-compat.sh` leg P02d for
  inherited-fd close, partial-unlock remainder, and cross-mount F_GETLK PID.
  This entry does not assert that the integrated leg has been run.

### P-4. O_APPEND callback-chunk transactions (protocol v12)
- WriteFH request fields are now, before payload bytes,
  `handle:u64, offset:i64, size:u32, append_tx_id:u64, logical_size:u64,
  tx_flags:u32`; the response is `wrote:u32, retry_before_write:u32`.
  BEGIN=1, END=2, ABORT=4. BEGIN|END supports a one-RPC transaction;
  interior chunks have neither endpoint bit; ABORT stands alone and performs
  no data I/O. Ordinary non-append positioned writes carry zero transaction fields.
- `kWriteCachePositional=8` was introduced in protocol v16 for delayed kernel
  writeback. The marker must be alone, with `append_tx_id=0` and
  `logical_size=0`. Version 3.0.0 peers must both speak protocol 18; the client
  and server reject any protocol-version mismatch. Marked writes are positional
  at the supplied offset on the same inode, not EOF append transactions, and
  retain the existing per-inode exclusion with active append transactions.
  Negotiated writeback forces writable append opens through direct-I/O for
  ordinary callbacks;
  only a cached writepage dispatched through an append handle takes the marked
  positional path. The open-time `O_APPEND` snapshot means later flag-only
  `F_SETFL` changes do not reconfigure append/direct-I/O behavior, an existing
  limitation.
- A per-handle client mutex covers all synchronous RPC chunks of one append
  callback. The server keys gate state by immutable backend `(st_dev,st_ino)`
  and records `{ClientInstanceID,handle,txid}`, original offset, committed
  prefix, declared total, and in-flight state. It validates transaction
  ownership, flags, sizes and monotonic offsets, and never buffers the full
  logical write. Other writers contending with the gate get
  `retry_before_write=1`, an explicit pre-write result distinct from backend
  EAGAIN. The client retries only that certified-unwritten RPC and never
  replays an ambiguous transport failure.
- Atomicity means that cooperating clients of this one server do not
  interleave another append inside the RPC chunks of one complete FUSE
  append callback. If Linux fragmented an application `write()` before
  `fuse_write_cb`, the transaction cannot reconstruct the original syscall
  boundary. There is no atomicity against host-local writers or writers
  using an independent server.
- Verified by `tools/test-posix-compat.sh` on 2026-11-19: leg P04C passes
  exact whole-record hashes, per-writer ordering, size and EOF for 32
  64 KiB appends across two mounts. Leg P04B passes exact two-stream
  fragment replay for 32 16 MiB appends: all physical bytes must be an
  interleaving of the expected ordered streams, with both streams fully
  consumed and exact size/EOF. The replay also rejects a corrupted byte and
  record-order inversion in independent negative controls. No whole-write()
  atomicity claim is made for kernel-fragmented calls.
- Follow-up on 2026-12-03: implicit negotiated writeback left both mounts
  reporting only their own writer's size contribution after 16 x 64 KiB
  appends per client. All 32 backend records and the 2 MiB backend file were
  exact, so the append transaction itself was not losing data. Linux retains
  local regular-file `i_size`, mtime and ctime on writeback mounts instead of
  adopting the correct server attrs; inode invalidation also does not update
  local size. Kernel writeback is consequently opt-in (default off), and
  `--no-direct-write` alone no longer activates it. Leg P04D repeats the same
  record/content/order and immediate size/EOF checks with both no-direct
  flags and zero attribute timeouts, plus an effective-mode preflight that
  requires writeback off for that coherence contract.
- Explicit `--kernel-writeback-cache` retains backend EOF placement and the
  direct-append writeback handle policy, but can leave mount-local sizes
  divergent for concurrent appenders; zero attribute timeouts and `syncfs`
  do not cure it. The explicit cached-append writeback fixture tests backend
  records, mmap/placement and policy counters, not an authoritative
  cross-mount `st_size` under this cache mode.

### P-10. Dangling open-fd metadata and inode alias invalidation
- After the last pathname is removed, FUSE can present fh=0 with the
  dangling nodeid for FGETATTR, statx_fh, FCHMOD, FCHOWN, FUTIMENS and
  FTRUNCATE. `with_metadata_handle` selects a still-open same-nodeid handle
  and pins it with `settle_holds` through the operation. If none exists it
  returns EBADF. These operations use that handle's live backend fd; they
  do not reopen the removed pathname and do not go through the pathname
  read cache. The server uses `fstat`/`statx(AT_EMPTY_PATH)` and the
  corresponding `fchmod`/`fchown`/`futimens`/`ftruncate` syscalls.
- The vendored FUSE layer records backend `(st_dev,st_ino)` identity and
  notifies every matching nodeid alias on link, unlink, rename/rename2 and
  setattr changes. Link records the new node's identity before issuing
  alias notifications. Since protocol 17 (which carries `st_dev` in stat
  records), every discovered name of one backing regular file binds to one
  nodeid, so all hardlinked names share one kernel inode and page cache: a
  reader through one name observes writes through another at write return
  (`tools/test-hardlink-visibility.py`, strict and buffered arms in
  `make check`). A name replaced out of band is detached, never re-keyed;
  path ops on a shared node verify identity and fall back to a live alias.
- READDIRPLUS records are linked at delivery through the same translation
  as LOOKUP (one lookup reference per record, `st_dev` from a per-record
  sidecar), so names listed together share nodes exactly as looked-up
  names do. Only regular files join an existing node by identity: an
  object of another type with a matching `(st_dev,st_ino)` is a reused
  inode number of a removed file (on XFS a new directory listed as ENOENT
  before this check). A listing buffer filled before the reply of a request
  that may change a binding or attribute is delivered unlinked, so a later
  window cannot reinstate older attributes (`tools/test-readdir-rewind.sh`).
- Client `invalidate_attr_cache_path` advances the metadata generation and
  clears the positive L2 wholesale so an in-flight reply cannot reinsert an
  old hardlink-alias stat; negative metadata remains path-scoped. Alias read
  buffers are invalidated separately rather than becoming a shared data
  cache. Cross-mount cache coherence is not implied.
- `tools/test-posix-compat.sh` leg P10b covers
  fstat/fchmod/fchown/futimens/ftruncate through dangling descriptors and
  close ordering. No current execution verdict is recorded here.

### Deep paths, setid policy, and mknod notifications
- The normal confined whole-path `openat2` fast path is unchanged. Its first
  ENAMETOOLONG enables the component fallback (also used for confined parent
  opens), even for reconstructed dirfd hierarchies at or beyond PATH_MAX.
  Every step retains `RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS`; intermediates
  use O_PATH|O_DIRECTORY|O_CLOEXEC, and the final open preserves its requested
  flags and stripped create mode. Escaping symlinks remain rejected by the
  same confinement (EXDEV for a beneath-root violation). A genuine overlong
  userspace pathname is rejected by the client kernel before dispatch;
  `tools/test-posix-compat.sh` leg P05b preserves the 4095/4096-byte root-fd
  boundary and separately covers short-child operations through overlong
  dirfd parents. Absolute-symlink follow-open is not a server-confinement
  assertion; `tools/test-confined-paths.sh` owns the traversal confinement
  probes. Wire and NAME_MAX bounds remain enforced.
- Deliberately masking setuid/setgid on create, mkdir, mknod, chmod and
  fchmod remains an intentional security policy/POSIX exception; it is not
  marked fixed or removed. Ordinary direct writes to the backend file still
  clear those bits through the host kernel.
- The baseline spe/status traces exposed mknod create/open inotify ordering.
  There is no safe daemon-side repair: FUSE has no FUSE_CREATE notification
  for this operation and the ordering is kernel hook behavior. Those traces
  remain historical baseline evidence; the daemon does not invent
  notifications or claim that this discrepancy is fixed.

## Historical fix plan (completed for protocol v11, 2026-10-16)

1. P-1: DONE - FUSE_CAP_DIRECT_IO_ALLOW_MMAP requested best-effort;
   lab kernel (5.14) does not advertise the cap (metric
   `direct_io_allow_mmap_unsupported`=1), so mmap stays ENODEV there
   and the README note is the workaround. Re-verifies automatically on
   any kernel with the cap.
2. P-3: DONE - blocking flock retries client-side (20 ms backoff,
   unbounded, concurrent-waiter cap 4; excess waiters get
   EWOULDBLOCK). Verified: blocking flock blocks then acquires.
3. P-2: DONE (protocol v10) - Lock/GetLock opcodes; server maps onto
   F_OFD_SETLK/F_OFD_GETLK. Cross-mount enforcement verified; the
   flush-unlock hazard (a fork/exec child's CLOEXEC close erasing the
   parent's lock) is fixed by answering F_UNLCK from an owner that
   never locked locally. F_SETLKW now blocks (client-side EAGAIN
   retry, 20ms backoff, waiter cap 4 shared with flock), is
   interruptible (FUSE_INTERRUPT by unique id -> EINTR), and returns
   ENOLCK when the waiter cap overflows - all verified live
   2026-10-16 (leg P02c). Remaining (documented): locks are OFD-keyed;
   F_GETLK pid is 0; no EDEADLK detection; locks drop on server
   restart.
4. P-6: PARTIAL - O_NOATIME added to the allowlist (verified);
   O_PATH actually works (kernel completes it in the VFS, no
   FUSE_OPEN is ever sent); O_TMPFILE is now refused cleanly (the
   vendored fuse_lib_tmpfile guard replies ENOSYS, the kernel caches
   it and answers EOPNOTSUPP locally thereafter; the pre-fix NULL
   jump killed the mount - verified gone, post-refusal stat ok).
   Full O_TMPFILE support needs a new wire opcode + server
   openat2(O_TMPFILE)+linkat naming: out of scope.
5. P-13: DONE - writeback cache auto-disabled when --direct-write is
   on and the writeback cache was not set explicitly (measured ~6%
   cost vs broken mtime visibility); P13 leg green across 3 runs.
6. P-15: DONE - server --read-only (dispatch guard + Open-flags
   check) and client --read-only (FUSE ro). Verified incl. the
   O_TRUNC-open hole.
7. Suite: DONE - tools/test-posix-compat.sh, 17 verdict legs (P01,
   P02, P02b, P02c, P03, P06, P09-P18, PL3), wired into make check
   (check-serial); the export backing store is relocated off NFS
   automatically so P-11/P-16 exercise the real client/server path.
8. P-11: DONE (protocol v11) - rename2 implemented end-to-end:
   vendored fuse_lib_rename2 decodes FUSE_RENAME2, the Rename wire
   request gained a trailing flags field, and the server calls
   renameat2(2) on its confined dir fds. EXCHANGE keeps the node
   cache consistent via a two-step rehash; NOREPLACE|EXCHANGE and
   unknown flags are rejected EINVAL; RENAME_WHITEOUT unsupported.
   Verified live 2026-10-16 (leg P11: EEXIST on clobber with both
   intact, NOREPLACE to new name moves content, EXCHANGE swaps);
   removed from the gate allowlist so any future GAP/UNVERIFIED
   fails make check.
9. P-17: CORRECTED - st_ino IS server-stable across mounts (use_ino;
   measured equal, incl. hardlinks and across server restart); the
   per-mount divergence is st_dev only (anonymous device per mount),
   which has no FUSE ABI to unify. Suite leg now asserts st_ino
   equality. The earlier ledger claim of per-mount inode numbers was
   wrong.

## Historical gate evidence (2026-10-16, iml310, full tree, protocol v11, gate attempt 4; not a current-source verdict)

- `make check` on the complete tree (staged via tarball, libatomic.so
  swap for RHEL9): GATE_RC=0. 231 PASS lines, 0 FAIL lines. Unit
  suite: 185 passed, 0 failed. Posix suite inside the gate:
  "SUMMARY: 15 ok, 2 gaps, 0 unverified"; the two gaps are the
  allowlisted P01 (kernel-bound mmap on the 5.14 lab kernel) and PL3
  (documented POSIX ACL limitation). P11 is no longer tolerated - it
  reports OK on the gate host and was removed from the allowlist.
  The full gate log is preserved at `.test-output/gate-v12.log`
  (gitignored) so it cannot be lost to teardown.
- The suite relocates the export backing store to local disk when the
  default TEST_ROOT sits on NFS: NFS rejects renameat2 flags and
  fallocate PUNCH_HOLE at the kernel, which would otherwise turn
  P-11 and P-16 into bogus GAPs on NFS-hosted checkouts.
- Red-check: the same suite run against a build of git HEAD (pre-fix)
  exits RC=1 with P02c UNVERIFIED and P11 UNVERIFIED. Precision note:
  the base lacks record-lock forwarding entirely (no Lock/GetLock
  opcodes before v10), so the P02c leg aborts at its very first
  holder F_SETLK before the blocking/EINTR/ENOLCK assertions run; the
  base also lacks rename2 (no FUSE_RENAME2 decode before v11). The
  red-check therefore proves both fixes are load-bearing for the gate,
  but does not by itself prove each individual assertion is
  mutation-sensitive.
- ASan leg: the same suite run against `build/asan` binaries
  (`-fsanitize=address,undefined`, GCC 14; the unit suite links only
  tests/* + common.o + metrics.o + connection_pool.o, so this is the
  only sanitizer coverage of the client/server rename2/lock/O_TMPFILE
  paths) exits RC=0 with the identical "SUMMARY: 15 ok, 2 gaps, 0
  unverified". Leak detection is ENABLED (detect_leaks=1, the GCC ASan
  default; both daemons exit 0 through their graceful-shutdown paths,
  so the at-exit check runs). Child-instrumentation is demonstrated,
  not assumed: `ldd` shows both daemons linked against libasan.so.8;
  with ASAN_OPTIONS log_path + verbosity=1 set to a directory outside
  the suite's deleted $RUN_DIR, every suite daemon that was observed
  running (all PIDs harvested during the run) produced its own
  "Init done" verbosity file, and the suite produced ZERO error
  report files (ASan, LeakSanitizer, and UBSan). Both negative
  controls are demonstrated with the same options: a deliberate
  heap-overflow binary wrote an AddressSanitizer report file, and a
  malloc-without-free binary (exit 0, so the at-exit leak check ran)
  wrote a LeakSanitizer report file - so "zero reports" means clean,
  not uncaptured.
- Mutation testing (run on a scratch copy; scratch destroyed after):
  M1 (always-throw on lock retry) fails all three P02c legs with
  errno EAGAIN - not isolated, it breaks legs 1-3 at once. M1'
  (waiter cap 4 -> 1000) fails ONLY leg 3 with the named assertion
  "5th waiter acquired the lock (cap not enforced)". M2 (interrupt
  check dead) fails ONLY leg 2 with "F_SETLKW acquired while holder
  holds it". For P11: M3/M3'' (flags dropped client-side) killed the
  leg only through an exception - EXCHANGE degrades to a plain
  rename, then an unguarded read("b") crashes the leg, so those do
  not count as assertion-level kills. M3' (skip dest attr-cache
  invalidation) SURVIVED: the kernel revalidates inode identity via
  lookup, so the omission is unobservable through the mount. M3c
  (server strips RENAME_NOREPLACE) SURVIVED and proves a structural
  fact: Linux do_renameat2 (fs/namei.c) returns EEXIST on
  NOREPLACE-onto-existing before any FUSE round trip, so step 1's
  EEXIST assertion tests the client KERNEL, not vbaurfs; the
  vbaurfs-specific assertions (EXCHANGE contents+inode swap, server
  flag-mask EINVAL) remain asserted by the leg but have no
  assertion-level mutant in this round.
- Suite identity: every ASan and mutant run in sections above uses
  the suite at sha256
  91af49d2e382a8345dc1aeda3ab03f4c350945d53f77d28109e089d68035b3b2,
  byte-equal to the copy in the iml310 gate staging tree (the hash was
  verified against the staged tree, not just asserted). That file
  received exactly one later edit, on 2026-10-21, adding the
  VBAURFS_SERVER_EXTRA / VBAURFS_CLIENT_EXTRA hooks used by the
  options sweep (new-default gate run) and preserving the default
  --workers 8 pin; the suite now pins to sha256
  70e2703a27dd94c2a41f0ba7178620ea0afab7696a8d1d61a81e144313c3ce48.
  No ledger verdict below the ASan/mutant evidence depends on the
  hook edit: results on the edited file still came out identical
  (15 ok, 2 gaps, 0 unverified) both at the default-workers pin on
  the dev host and at VBAURFS_SERVER_EXTRA=none lab-host run of the
  new 16-worker default.

  Update 2026-11-05 (PR-011 fix): the preflight gained the
  standard `/dev/fuse` device-node check so hosts that register the
  fuse filesystem type but lack the node skip-77 like the sibling
  probes instead of failing the whole suite. The suite now pins to
  sha256
  e1271b3f28fd5da72042e0190564f042c06c624bcd787779ac6ebb1b18c8146f.
  The check is additive to the preflight only and no leg body is
  touched, so every verdict recorded above remains bound to the
  evidence file's stated sha256.
- Protocol-version probes (test-malformed-frame.sh,
  test-confined-paths.sh, ct036-guard-pins.py, test-cap-shedding.sh)
  all pinned to version 11.

## Current protocol source behavior (2026-11-20)

### Fused read-only opens

`OpenReadFH` (opcode 48) handles the ordinary read-only Open path for regular
files. The response retains the real handle even when the auxiliary read is
not available. Eligible regular-file replies contain up to 4 KiB from offset
zero; the client consumes those bytes for the original read and resumes at
the returned count. A short auxiliary read also records its EOF boundary:
consuming cached bytes through that boundary completes the current short read
without a redundant zero-byte `ReadFH`. Later reads retain the configured EOF
freshness and invalidation behavior. Empty regular files are therefore
represented by a successful handle plus zero initial bytes, not by an absent
handle or fabricated data. Auxiliary-open errors close the just-created
handle and remain visible through the original open/read error path. Unknown
opcodes and broken connections remain fatal to that request; protocol 13
rejects mixed-version peers at the handshake rather than inventing a fallback
Open exchange after an ambiguous request.

The general compatibility claims for paths, executable opens, unlinked
inodes, descriptor lifetimes, POSIX locks, writes, and rename flags remain
independent of this optional data-carrying Open opcode. The specialized
opcode must preserve those contracts rather than bypass handle protection,
write ordering, or cache invalidation.

### Post-chmod attributes (protocol v14)

Successful `Chmod` and `FChmod` replies serialize the post-change `struct
stat` captured by the server. A mode-only FUSE setattr consumes those
attributes for its required final refresh, eliminating the redundant attribute
RPC. Existing privilege scrubbing, handle leases, cache invalidation, and
error propagation remain in force. If the request subsequently changes
ownership, size, or timestamps, the client discards the chmod result for the
final refresh and retains the ordinary authoritative attribute lookup.
Protocol-mismatched peers are rejected at the handshake.

### Killpriv-v2 and privileged bits

The client asks for `FUSE_HANDLE_KILLPRIV_V2` if the FUSE kernel offers it.
When negotiated, ordinary content mutations cannot rely on the kernel's
legacy kill-priv path; the server therefore snapshots the mode under its
privilege-scrub mutex, clears pre-existing setuid/setgid bits if necessary,
and then performs the mutation while preserving unrelated mode bits.
Already-clear bits remain clear. This applies to writes, truncates,
fallocate, and copy-file-range through retained server-side file handles, as
well as the corresponding confined path-based truncate.

Masking on create/mkdir/mknod/chmod/fchmod remains an intentional exception:
the mount cannot be used to plant privileged bits even by forwarding uid 0.
The path-based chmod handler holds an `O_PATH` descriptor and uses the
established `/proc/self/fd` form instead of assuming post-6.6
`fchmodat(AT_EMPTY_PATH)` support. That keeps `chmod`, privilege scrubbing,
and normal confined-path behavior ordered on the lab's older supported
kernels as well as on the development host.

These are source and targeted-runtime contracts, not a claim that every
historical protocol-v11 gate applies unchanged to a protocol-13 candidate.
The current unit suite and real-mount battery must certify the exact binary
before its performance is reported.
