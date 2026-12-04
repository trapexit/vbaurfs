# READDIRPLUS record linking (plan item 1.1)

## Result

READDIRPLUS records are now linked to FUSE nodes at delivery, the way a
LOOKUP links them, so the kernel caches each listed entry with its
attributes and a stat of each entry as the listing arrives needs no
LOOKUP RPC. Before, every record went out with nodeid 0 and the kernel
looked each name up again.

Paired loopback A/B, one 2000-file directory, fresh mount per trial, nine
measured rounds (round 0 warmup, arm order alternating). The two clients
differ only in the delivery-time link decision (`raw/ab-off-patch.txt`):

| Pattern | linked (on) ms | unlinked (off) ms | off/on paired ratio | rounds on faster | GetAttr on | GetAttr off |
|---|---:|---:|---:|---:|---:|---:|
| interleaved | 88.0 | 482.2 | 5.18x | 9/9 | 2 | 2002 |
| readall | 468.2 | 495.0 | 1.03x | 7/9 | 1979 | 2002 |

- `interleaved` stats each entry as `scandir` returns it (`ls -l`, `rsync`).
- `readall` reads every name before the first stat (sorted output, fts).
  The kernel switches to plain READDIR for the later windows of that
  pattern, so those names still need a LOOKUP. The 1.03x is within this
  host's noise; no gain is claimed for it.

Cross-host effect (iml310 -> iml39, `../scorecard/`): the `ls-l` cell
(2000 files, lstat per entry) went from 6,447 entries/s (0.31x SSHFS)
in the interim run on the previous client to 63,559 entries/s (3.2x
SSHFS 3.7.3) on the gated client, and from 189 to 38,051 entries/s at
5 ms added RTT. The interim run is a different client binary and an
incomplete run; it is cited only for direction.

## Correctness evidence

All on the gated client (`raw/pins.txt`) unless stated.

- `CHECK_FUSE_REQUIRED=1 make check`: 189/189 unit tests twice, POSIX
  ledger 21 ok / 2 known gaps / 0 unverified, `test-rpc-counts` with the
  new `ls-l` step (2 GetAttr) and `list` step (179 of 200 GetAttr).
- `tools/test-readdir-rewind.sh` gained a leg that changes a name through
  the mount between two windows of one filled listing buffer (chmod +
  append, truncate, rename-over), lists hardlinks together, lists 2000
  entries and exercises inode-number reuse. Disabling the stale-buffer
  check made 5 of the probe's assertions fail (mode 664 instead of 604,
  sizes 10 instead of 40/4/7); disabling the regular-file check for
  identity sharing made the inode-reuse case fail with ENOENT.
- `raw/coherence.txt`: `harness/rdpcoherence.py` (local growth, truncate,
  chmod seen by re-listing; hardlink sharing; out-of-band growth and
  replacement after the attr/entry timeouts; local rename/unlink; the three
  stale-window cases).
- `raw/nlookup-balance.txt`: lookup-reference balance on a scratch client
  built with `harness/nlookup-instrument.py` (test-only; never in the
  product). Per nodeid it counts references handed to the kernel, returned
  by FORGET, and undone after a failed reply. The driver lists, changes,
  re-lists after expiry, then removes every name so the kernel evicts the
  inodes and returns every reference while the connection lives (a plain
  FUSE mount gets no DESTROY). Every node must balance and hold no lookup
  count. The fault arm drops the Nth linked READDIRPLUS reply (EIO to the
  kernel, references undone). The negative control removes the undo and
  fails with unbalanced nodes.

## Found and fixed on the way

Before this change, a LOOKUP could bind a new non-file object to the node
of a removed regular file when the backend reused its inode number: on
XFS, a directory created after an out-of-band unlink of a file the mount
had looked up listed as ENOENT (`harness/inoreuse.py`). Only regular files
now join an existing node by `(st_dev,st_ino)`.

## Method

- Loopback on this host (RHEL 9, 5.14), export on `/dev/shm`, default
  client flags. `harness/rdp-ab.py` produced `raw/ab-run.jsonl`; client RPC
  counts come from each trial's `VBAURFS_METRICS` dump.
- Binary hashes: `raw/ab-pins.txt` (A/B) and `raw/pins.txt` (source hashes).

## Reproduce the table

```
python3 -B verify.py --check
```

It recomputes `table.txt` from `raw/ab-run.jsonl` and fails if they differ.

## Limits

Loopback timings on a shared host (load average 5-9). Kernel behavior was
observed on 5.14 only. Hardlink identity sharing still costs path
operations on once-shared nodes one extra GetAttr (unchanged).
