# Current-tree scorecard (plan item 0.3)

One battery (`tools/scorecard.py`) comparing vbaurfs with SSHFS 3.7.3
(`ssh373`), SSHFS 3.7.7 with `max_conns=4` (`ssh377x4`) and client-local
tmpfs (`local`, a ceiling only). Client iml310, server iml39, 25GbE, both
RHEL 9 5.14. All three runs use the same gated binaries: client
`c1e138e8...`, server `eb42eeea...` (full hashes in each `results.json`).

| Run | Arms | Export | Rounds | Trials |
|---|---|---|---|---|
| `final-a/` | vb, ssh373, ssh377x4, local; plus each remote arm at 1 and 5 ms added RTT | `/dev/shm` (tmpfs) | 5 measured + 1 warmup + 1 instrumented | 756 |
| `final-b/` | vb, ssh373, ssh377x4; read cells only | `/var/tmp` (XFS), server page cache evicted before each trial | 5 + 1 warmup | 72 |
| `final-c/` | vb, ssh373, ssh377x4; plus each at 20 ms added RTT | `/dev/shm` | 5 + 1 warmup | 432 |

Every trial passed its integrity check (byte counts, fio verify or tree
digest). Each run's `scorecard.md` and `cells.csv` are re-derived from its
raw files by:

```
python3 -B tools/scorecard_analyze.py --verify docs/benchmark-results/2026-11-27/scorecard/final-a
```

`run-final.sh`/`run-final-c.sh` are the exact invocations; the scorecard
ran as `timeout`'s direct child on iml310, so a timeout would still run its
own teardown. Both hosts were checked clean afterwards (no processes,
mounts or scratch roots).

## Headline (final-a, LAN, median of five rounds)

| Cell | Unit | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 x4 | vbaurfs / best SSHFS |
|---|---|---:|---:|---:|---:|
| seq-write-1 (1 MiB, fsync) | MiB/s | 1533 | 461 | 498 | 3.08x |
| seq-write-4 | MiB/s | 2695 | 532 | 264 | 5.07x |
| seq-read-1 | MiB/s | 740 | 650 | 572 | 1.14x |
| seq-read-4 | MiB/s | 2124 | 889 | 233 | 2.39x |
| rand-read-4k-qd1 | IOPS | 7648 | 4274 | 4301 | 1.78x |
| rand-read-4k-qd32 | IOPS | 58182 | 37383 | 38186 | 1.52x |
| rand-write-4k-qd1 | IOPS | 35088 | 6116 | 6126 | 5.73x |
| rand-write-4k-qd32 | IOPS | 66390 | 20566 | 21080 | 3.15x |
| append-16k (strict) | MiB/s | 99.2 | 112.1 | 115.8 | 0.86x |
| meta (create/stat/rename/unlink) | ops/s | 3170 | 1735 | 1303 | 1.83x |
| ls-l (2000 files, lstat each) | entries/s | 63559 | 19577 | 19609 | 3.24x |
| untar (2000 small files + syncfs) | files/s | 998 | 669 | 483 | 1.49x |

The only LAN cell where SSHFS leads is strict 16 KiB append: SSHFS
acknowledges a write when its client accepts it, while strict vbaurfs
append waits for the server. `--buffered-append` (opt-in) covers that
case; see `../../2026-11-26/hardlink-coherence/`.

## Added round-trip time

With 1, 5 and 20 ms added (final-a, final-c), workloads made of serial
round trips converge for all three filesystems because each operation
waits on the network: at 5 and 20 ms, QD1 random read, meta, untar and
one-stream sequential read are within 1-19% of each other (fastest over
slowest of the three). The cells that do not converge:

| Cell | 1 ms vbaurfs / best SSHFS | 5 ms | 20 ms | Why |
|---|---:|---:|---:|---|
| seq-write-1 | 2.95x | 4.19x | 6.45x | the 16 x 1 MiB write window hides the RTT |
| seq-write-4 | 4.60x | 7.72x | 8.43x | same, per writer |
| ls-l | 2.57x | 2.30x | 2.20x | READDIRPLUS records linked at delivery (`../readdirplus-linking/`) |
| seq-read-4 | 1.27x | 1.06x | 1.05x | |
| rand-read-4k-qd32 | 0.72x | 0.68x | 0.67x | client concurrency: 8 synchronous FUSE read threads |
| rand-write-4k-qd1 | 0.50x | 0.58x | 0.18x | same 16-request window as QD32 (writes return on admission) |
| rand-write-4k-qd32 | 0.60x | 0.19x | 0.07x | strict acknowledgement through a 16-request window |
| append-16k | 0.10x | 0.02x | 0.01x | strict append: one RTT per write |

The losses are bounded by client-side concurrency or the strict
acknowledgement contract, not by the wire:

- **QD32 random read.** The default client serves FUSE requests on 8
  synchronous read threads (`--fuse-read-threads 8`, no process pool).
  The instrumented 5 ms round measured a mean client read latency of
  5.18 ms (one RTT); 1,540 IOPS x 5.18 ms = 8.0 reads in flight, so the
  other 24 of fio's 32 wait in the kernel (fio p50 20.8 ms). SSHFS 3.7.7
  x4 reaches 2,254. A loopback screen (`thread-probe/`, 3 rounds, same
  binaries) with `--fuse-read-threads 32` raised QD32 random read from
  1,490 to 5,944 IOPS at 5 ms and from 44,818 to 72,398 IOPS without
  added RTT, with QD1 read, one-stream read and meta within noise
  (0.94-0.99x) and QD32 client RSS 17 -> 41 MiB. A 32-thread process pool
  (`--fuse-process-threads 32`) gave the same QD32 gain but cost QD1 read
  and meta about 28%. The cross-host gate (`../read-threads-gate/`, nine
  rounds) confirmed the read gain (2.49x LAN, 3.98x at 5 ms: 1,541 ->
  6,133 IOPS) but QD32 random write p99 on the LAN rose 1,171 -> 2,769 us,
  outside the placebo's range, so 32 threads stay opt-in and the default
  stays at 8.
- **QD1 and QD32 random write.** A write returns once it is in the 16-request
  window, and the window retires only on server acknowledgement. In the
  instrumented 5 ms round the mean in-flight depth at admission was 15.9
  of 16 and 13,628 of 15,986 writes waited for a slot: 16 / 5.08 ms =
  3,150 IOPS bound vs 3,063 measured. SSHFS acknowledges at its client
  (p50 0.29 ms at 5 ms).
  A larger window is the opt-in `--write-max-in-flight`
  (`../write-window-gate/`). QD1 runs at the same bound because each write
  returns on admission, not on acknowledgement: 3,049 vs 3,063 IOPS at
  5 ms and 785 vs 789 at 20 ms.
- **Append.** Strict append waits for the server on every write (the
  default contract); `--buffered-append` is the opt-in alternative.

The relay adds 1.08/5.08 ms (measured, `final-a/results.json`
`relay_calibration`); throughput through the relay is capped near
1.8-2.0 GiB/s, so RTT-arm rates above that are relay-bound.

## Cold server cache, disk-backed export (final-b)

Export on XFS, every read cell's files written, `fdatasync`ed and evicted
with `POSIX_FADV_DONTNEED` before the trial (72 of 72 evictions confirmed
0 resident pages by `mincore`):

| Cell | Unit | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 x4 |
|---|---|---:|---:|---:|
| seq-read-1 | MiB/s | 561 | 461 | 480 |
| seq-read-4 | MiB/s | 1605 | 487 | 237 |
| rand-read-4k-qd1 | IOPS | 3918 | 2766 | 2764 |
| rand-read-4k-qd32 | IOPS | 22631 | 11236 | 11388 |

## CPU and memory (final-a, LAN)

Per-unit CPU is client + server process CPU. vbaurfs uses less CPU per
GiB than SSHFS for sequential I/O (seq-write-1 3.1 vs 4.6-5.0 s/GiB,
append 7.2 vs 14.4-15.2 s/GiB) and per QD1 4 KiB op (0.13 vs 0.19-0.22
s/kop); at QD32 all three are within 0.09-0.11 s/kop. Peak server RSS is
47 MiB for vbaurfs in every cell (16 workers and pooled buffers), against
12-23 MiB for SSHFS 3.7.3's `sftp-server` and 12-70 MiB for SSHFS 3.7.7 x4
(70 in its four-writer cell). Peak vbaurfs client RSS is 9-31 MiB except
four parallel 1 MiB writers (98 MiB: four 16 MiB write windows); SSHFS
clients peak at 13-52 MiB.

## Supersedes

- `full1` (not published) was interrupted at 478 of 600 trials and used an
  older client and server; its numbers are not quoted anywhere as current
  results.
- `smoke1` (not published) was a six-trial harness smoke test (vb and
  local arms only, 200-file meta and ls trees).
- `thread-probe/` is a three-round loopback screen kept as the record of
  why the read-threads gate ran; `../read-threads-gate/` supersedes it for
  any `--fuse-read-threads` decision.
- For the 20 ms ratios, `final-c/` is the only source; final-a's 1 and 5 ms
  arms are unchanged.

## Limits

- Five measured rounds per cell, one host pair, one kernel (5.14), shared
  server host (load average 5-15). Ratios near 1 are within noise.
- `quick` profile sizes: 512 MiB one-stream and 4 x 128 MiB four-stream
  sequential files, a 64 MiB random-I/O file, 64 MiB append, 1000-file
  meta and 2000-entry ls/untar trees (`config.profile_sizes` in each
  `results.json`). The `full` profile was not run.
- NFS and Samba are not in this battery (no root on these hosts); see
  `docs/network-filesystem-comparison.md` for those.
