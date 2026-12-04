# Per-inode open modes on pre-6.6 kernels (plan 2.2, Variant 1)

Kernels without `FUSE_DIRECT_IO_ALLOW_MMAP` (before Linux 6.6) never drop
cached pages on a direct write. Until this change the client therefore kept
every write-only handle on the page cache whenever readable handles used
it (the default on those kernels), costing single-stream write throughput
(`../../2026-11-26/hardlink-coherence/`: one 4 GiB writer 0.64x).

Now each open picks its data path by backend inode
(`src/open_mode_registry.hpp`): a write-only open is direct unless a
page-cached reader of the same inode is open, and a reader opened while a
direct writer of the inode is open is direct for its lifetime. No inode has
a page-cached reader and a direct writer at once.

## Cross-host write gate (`xhost/`)

iml310 (client, 5.14.0-611) -> iml39 (server `eb42eeea`, 5.14.0-687,
load average 25-33 during the run), tmpfs export, 25GbE. Four arms, nine
rounds, arm order rotated per round, one fresh mount per (round, arm), all
with `VBAURFS_METRICS=1`:

- `base`: the gated pre-change client `c1e138e8` (default flags)
- `base-placebo`: the same binary again (run-to-run noise)
- `cand`: the per-inode client `404d94ca` (default flags)
- `base-fast`: `c1e138e8 --fast-write-only` (every write-only handle direct;
  the unsafe upper bound)

Rates include fsync and close. Medians over nine rounds; ratios are the
median of per-round ratios against `base`:

| Workload | base | cand | cand / base (min-max) | rounds favoring cand | placebo / base (range) | fast / base |
|---|---:|---:|---:|---:|---:|---:|
| 1 x 4 GiB `O_WRONLY`, 1 MiB writes (MiB/s) | 1236 | 1482 | 1.195 (1.062-1.384) | 9/9 | 0.999 (0.924-1.111) | 1.258 |
| 8 x 256 MiB `O_WRONLY` (MiB/s) | 2704 | 2685 | 0.989 (0.972-1.015) | 2/9 | 0.995 (0.942-1.015) | 0.978 |
| 1 x 1 GiB `O_RDWR` (MiB/s, control) | 1204 | 1200 | 0.987 (0.918-1.062) | 4/9 | 0.992 (0.928-1.055) | 0.980 |
| 2000 x create 4 KiB + syncfs (files/s) | 1487 | 1529 | 1.019 (0.975-1.120) | 7/9 | 1.015 (0.998-1.043) | 1.050 |
| 2000 x reopen `O_TRUNC` 4 KiB + syncfs (files/s) | 1252 | 1294 | 1.029 (0.996-1.163) | 8/9 | 1.017 (0.978-1.075) | 1.034 |

The single write-only stream gains 1.20x and wins all nine rounds,
outside the placebo's range; it recovers most of the `--fast-write-only`
rate (1.26x) without its stale-reader risk. The plan's gate asked for the
single-stream rate to return toward 2303 MiB/s (the 2026-11-26 direct
figure). It moved toward it, but this run's direct upper bound (`base-fast`)
was itself only 1541 MiB/s, so absolute rates are not comparable across the
two days; the server host's load average was 25-33 here. Within this run
the candidate closes 81% of the gap between `base` and `base-fast`. Eight
parallel writers were already unaffected by the page-cache path and stay so
(within the placebo). `O_RDWR` opens, whose mode this change does not alter
when no direct writer is open, are flat. The small-file rows are within the
placebo's range.

Counters (every round, `xhost/metrics/`): `cand` reported
`client.fuse.direct_write_per_inode` = 1 and 4009 direct write-only
handles; `base` reported `direct_write_disabled_for_coherence` = 1 and no
direct write-only handles. No arm issued an `FGetAttr`: every open in these
workloads arrived with the lib's armed identity, so the identity fetch did
not run. RPC counts were identical across arms (2010 Create, 2002 Open).
Every file's size was checked; sequential files were also read back and
compared at 16 sampled 1 MiB blocks; small files were compared in full.

Reproduce: `harness/run-xhost.sh` (pins in `xhost/pins.txt`); per-row
results are `xhost/results.jsonl`, one JSON object per (round, arm,
workload) plus per-mount counters. `loopback-screen.jsonl` is the earlier
two-round loopback screen (512 MiB stream), which showed the same
direction (seq write-only 1.44x, rounds 1.38x and 1.50x) and is not used
for the decision. This run recorded only rates, so it covers the plan's
rate condition and not its tail conditions.

## Tail gate (`xhost-iml55-tails/`)

Plan section 2 also requires that write p95/p99, fsync and close not
regress. `harness/xh-v1-tails.py` adds per-call open, write, fsync and
close latencies (each stream; per file for the small-file workloads) to
the same workloads, arms and binaries; `harness/analyze-tails.py` applies
the gate. iml310 was down (no route to host), so iml55 was the client:
10 GbE, raw TCP to iml39 1122 MiB/s (`tcp-throughput`, three 4 GiB
uploads). That caps every arm's stream rate near the wire, so this run
tests tails, not the 1.20x rate. Server iml39 load average was 45-286 at
the start (a vLLM burst). Nine rounds, arm order rotated.

Rates were all within the placebo (one 4 GiB stream 0.996x, as expected
at the wire cap). Tails, `cand` against `base` (median of per-round
ratios; placebo range in brackets):

| Workload | Metric | base us | cand us | `base-fast` us | cand / base | rounds cand worse | placebo / base |
|---|---|---:|---:|---:|---:|---:|---|
| 1 x 4 GiB `O_WRONLY` | write p50 | 540 | 367 | 374 | | | |
| | write p95 | 2470 | 3639 | 3402 | 1.42 | 9/9 | 1.07 (0.98-1.63) |
| | write p99 | 6258 | 6972 | 7014 | 1.12 | 7/9 | 1.04 (0.84-1.26) |
| | fsync | 9250 | 11739 | 9352 | 1.34 | 7/9 | 0.92 (0.56-2.03) |
| 2000 x create 4 KiB | open p95 | 520 | 585 | 574 | 1.09 | 8/9 | 1.00 (0.89-1.08) |
| | write p99 | 47 | 30 | 29 | 0.63 | 0/9 | 0.99 (0.93-1.21) |
| 2000 x reopen `O_TRUNC` 4 KiB | write p99 | 40 | 20 | | 0.50 | 0/9 | 1.00 (0.70-1.12) |

Eight parallel writers, `O_RDWR`, close and syncfs were within the
placebo (`xhost-iml55-tails/gate.md` has every row).

The single write-only stream's write p95 is worse in all nine rounds, and
its p99 and fsync in seven, by more than the placebo's typical drift. The
direct upper bound `base-fast` shows the same p95 and p99 shift (3402 and
7014 us), so it comes from direct writes themselves: lower median write
latency (367 vs 540 us) but a wider tail, as each direct write waits on
the network instead of on the page cache. The fsync increase is specific
to `cand` (`base-fast` 9352 us) and is not yet explained. Small-file
writes are faster at the tail (0.50-0.63x); create's open p95 rises 9%,
about as much as `base-fast`'s (1.07x).

## Client CPU and memory (both runs)

Plan section 2 also asks for CPU and RSS. Each metrics CSV is one client
mount that ran all five workloads, dumped at unmount, so these are per
mount, not per workload; peak RSS is one high-water mark for the session
(`harness/analyze-resources.py`; tables in `xhost/resources.md` and
`xhost-iml55-tails/resources.md`). Medians over nine rounds, paired
against `base`:

| Run | Metric | base | placebo | cand | `base-fast` | cand / base (rounds higher) | placebo / base |
|---|---|---:|---:|---:|---:|---|---|
| iml310 | peak RSS MiB | 122 | 129 | 219 | 196 | 1.63 (9/9) | 0.98 (0.68-1.44) |
| iml310 | CPU s (user+system) | 7.5 | 7.4 | 8.0 | 7.9 | 1.08 (8/9) | 0.98 (0.88-1.04) |
| iml55 | peak RSS MiB | 176 | 199 | 272 | 272 | 1.44 (9/9) | 0.99 (0.71-1.67) |
| iml55 | CPU s (user+system) | 5.1 | 5.1 | 5.6 | 5.6 | 1.12 (8/9) | 0.99 (0.90-1.11) |

Client peak RSS rises by about 100 MiB per mount and CPU by 8-12%, higher
in 8-9 of 9 rounds on both hosts. `base-fast` shows the same rise, so it
belongs to the direct write path (`[INFERENCE]` from the matching arm:
per-handle write windows of up to 16 x 1 MiB in flight, eight writers at
once in par8; not attributed per workload).

## Correctness

- `tools/test-open-modes.py` (in `make check`): lone writer, reader-first
  (writer page-cached, primed reader sees a partial-page write), writer-first
  (reader direct, `MAP_SHARED` ENODEV, `MAP_PRIVATE` works), sticky mode
  after the writer closes, handoff through a direct `O_RDWR` writer, other
  inodes unaffected, a mixed population (page-cached reader of A beside
  a direct writer of B; an `O_RDWR` open of A stays page-cached and its
  write is seen by A's reader at once), and a tail -f follower polling 64
  sub-page `O_WRONLY|O_APPEND` records in both open orders, each poll's
  bytes compared as delivered.
- Priming order matters: any open of an inode drops its cached pages, so a
  reader primed before the writer's open cannot go stale and would pass
  even with a direct writer. Every case primes after all opens. Negative
  control: the whole test run against a client forced to
  `--fast-write-only` fails 11 checks, including reader-first (0x00 at
  byte 4093) and both tail -f orders (the first poll after the first
  append returns 0x00 at byte 4093); the default client passes all.
  A second control, a client that did not record a direct `O_RDWR` open
  as a writer, failed the handoff case (0x00 at byte 4093).
- `tests/test_open_mode_registry.cpp`: the registry rules, device-qualified
  keys, idempotent close, and 200 random open/close sequences checked
  against a model for the no-mixing invariant. Negative control: a registry
  that made any writable open direct while some other inode had a direct
  writer failed the mixed-population and random-sequence tests.
- Plan gates on the same tree: `make test-hardlink-visibility` (strict and
  buffered arms) passed; `test-posix-compat` P01b (default mmap
  read/write/msync/mprotect/munmap and copied ELF exec) OK, ledger 21 ok /
  2 known gaps / 0 unverified.
- `tools/test-rpc-counts.py`: per-step RPC counts unchanged.

## Decision

Final owner decision, 2026-12-02: the per-inode direct-open experiment is not
adopted as the shipped default. On pre-Linux-6.6 kernels, version 3.0.0 keeps
write-only handles on coherent cached writes whenever readable handles use the
page cache. This avoids putting a direct writer beside a cached reader on a
kernel that does not invalidate those pages on direct writes. Same-file
writers retain kernel inode-lock serialization. Linux 6.6+ and an explicit
`--direct-read` retain direct write-only behavior.

The explicitly unsafe `--fast-write-only` override still forces every
write-only handle direct and accepts the stale cached-reader risk. An
explicitly requested kernel writeback cache remains a separate opt-in, with
its existing stale-mtime and negotiated-writeback same-page append exception;
that exception is not claimed fixed. `--keep-cache` likewise retains its
page-cache behavior.

The experiment's rate gain did not justify its measured costs as a default:
the historical tail run showed a wider write-only p95/p99/fsync tail, and both
resource runs showed about 100 MiB more client peak RSS per mount and 8-12%
more client CPU. The direct-write `base-fast` arm exhibited the same basic
p95/p99 and resource shifts. The per-inode mode also imposed a `MAP_SHARED`
restriction on a reader opened beside a direct writer and could require an
identity-fetch RPC. Variant 2 (targeted invalidation) was not attempted.

All rates, tails, resource figures, correctness results, and the 21 ok / 2
known gaps / 0 unverified summary above are historical evidence for the pinned
experiment binaries and kernels. They are not measurements of the final 3.0.0
candidate and are not a current release-gate receipt. The parent release
gate must generate evidence for the actual candidate, including the integrated
P-L2 mounted `copy_file_range` verdict and its documented expected summary.
