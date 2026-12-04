# One writer, one unrelated reader: per-inode read-cache gating

## Result

Before this change, a streaming writer on a mount stopped every daemon read
on the same mount, even of an unrelated file, until the writer closed. The
read-cache gate was one mount-wide counter: each read waited for every open
write window to drain, and every unrelated `stat` settled (synchronously
flushed) the writer's window, which cut the writer to a third of its rate.
With gating keyed by backend inode, both proceed.

Same hosts, same server binary, matched server load (about 10-12):

| Scenario | Metric | Before | After |
|---|---|---:|---:|
| reader alone | reads/s (1 MiB) | 3,711 | 3,848 |
| writer alone | MiB/s | 1,314 | 1,490 |
| writer + reader + stat loop | reader reads/s | 0 (one read, 8.35 s) | 328 |
| | reader read p50 / p99 | 8,354 ms / 8,354 ms | 1.70 ms / 21.7 ms |
| | stat p50 / p99 | 0.42 / 0.42 ms | 0.011 / 0.033 ms |
| | writer MiB/s | 490 | 1,489 |

"Before" in the mixed scenario means the reader completed one read during
the writer's whole 4 GiB stream: its first read waited until the writer
closed. The writer ran at a third of its solo rate because every stat in the
reader loop settled its window (4,080 synchronous settles per trial, versus
6 after).

The reader is still slower with a concurrent writer than alone (328 vs
3,848 reads/s). It now competes with the writer for the same client
connections and server, rather than being blocked by it; the client metrics
show no settle or gate waits in its path. Reducing that contention is a
separate question.

The writer-alone row rose from 1,314 to 1,490 MiB/s between the two
binaries. Nothing in this change touches a lone writer's data path, and
that row has no placebo arm; treat the difference as run-to-run variation
until shown otherwise.

An earlier "before" run at higher server load (35-37) is kept in
`raw/before-high-load/` and shows the same stall (one read in 7.9 s, writer
515 MiB/s). It is not used for comparison because the load differs.

## What changed

- Each client handle carries its backend `(st_dev, st_ino)`, published right
  after its remote open succeeds and before the kernel can use the handle.
  Write epochs are counted per inode. Reads, fstats and other operations on
  an open handle wait for and settle only epochs on the same inode (or any
  epoch on a handle whose identity is unknown, which stays mount-wide).
- Path-based operations (lookup, stat by path, open, create, unlink,
  rename, truncate) still settle every pending window. Their FUSE context
  names the parent directory, not the object observed, so they cannot be
  scoped without extra lookups.
- A write invalidates read buffers only on handles of the same inode (alias
  names of a hardlinked file share one inode).
- The vendored FUSE layer now arms a fresh node's backend identity and file
  type at LOOKUP. Without it, the first name of a hardlinked file opened by
  path with no `stat` got a node with no identity, so its handle could not
  be keyed. That gap was also a real coherence bug: a second name of the
  same inode got its own kernel inode and page cache, and a reader primed on
  one name returned stale bytes after a write through the other. It is fixed
  and covered by a new phase in `tools/test-hardlink-visibility.py`.

## Correctness evidence

- `tools/test-buffered-append.py` gains `isolated_read`: with the server
  stopped and one buffered append pending, an `O_DIRECT` read of an
  unrelated, previously read file must complete within 3 s. It passes on
  this build and fails on a mutant whose handles never publish their
  identity (all gates mount-wide).
- `tools/test-hardlink-visibility.py` gains "fresh-mount alias opened by
  path with no stat". It passes on this build and fails on a mutant that
  leaves fresh LOOKUP nodes unarmed (byte 100 stale).
- The existing deferred-error, settle, hardlink, EOF-memo, EFBIG,
  RPC-count and loopback suites pass unchanged.

## Method

- Client iml310, server iml39 (5.14 kernels), 25GbE, `/dev/shm` export
  holding a 1 GiB read file and a stat target; server `--workers 16`.
- Six rounds per binary, round 0 warmup; scenario order rotates each round.
  Each scenario runs on a fresh mount with default client flags and client
  metrics on (to read settle counts).
- reader: one thread reads the 1 GiB file sequentially in 1 MiB `pread`s
  and `stat`s an unrelated file after each read, for 6 s alone or for the
  writer's lifetime in the mixed scenario. writer: one thread writes 4 GiB in
  1 MiB writes to a new file, then fsync and close. Read bytes and writer
  file size are checked.
- Hashes: `raw/pins.txt`. Harness: `harness/mixed.py`.
- `python3 -B verify.py --check` re-derives `table.txt` from `raw/`.
