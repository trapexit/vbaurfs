# Write-window settings: count limit and byte budget

## Decision

The defaults stay at 16 requests per handle with no byte budget. The best
candidate, `--write-max-in-flight 64 --write-max-in-flight-bytes 8388608`,
improved two of three workloads but failed one predeclared condition: the
plan only accepts a change if p99 latency does not get worse, and QD32 random
write p99 rose by a paired median of 8% (lower in only 1 of 9 pairs). The
change remains available as an opt-in profile; changing the default needs an
explicit decision to accept that tail.

Confirmation run (nine measured rounds, same-binary placebo arm):

| Workload | Metric | 16 / none (default) | 64 / 8 MiB | Paired ratio | Pairs better | Placebo |
|---|---|---:|---:|---:|---:|---:|
| QD32 4 KiB random write | IOPS | 60,606 | 73,529 | 1.187 | 8/9 | 0.971 |
| | p95 | 0.840 ms | 0.774 ms | 0.91 | 9/9 | 1.05 |
| | p99 | 1.630 ms | 1.761 ms | 1.08 | 1/9 | 1.07 |
| Four 1 MiB writers | complete MiB/s | 909.9 | 918.1 | 0.995 | 4/9 | 1.012 |
| | p95 | 6.26 ms | 5.15 ms | 0.81 | 9/9 | 0.99 |
| | p99 | 11.34 ms | 8.72 ms | 0.77 | 9/9 | 1.04 |
| One 4 GiB writer | MiB/s | 1481.7 | 1492.1 | 1.013 | 5/9 | 0.998 |

The QD32 p99 increase is about the same size as the placebo's own p99 drift
(1.07), so it may be noise rather than a real regression. A dedicated
QD32 tail run with more pairs would settle it. Until then, by the gate's own
rule, the default does not change.

## What the counters showed

With the default window, QD32 hit the request-count limit 169 times per
10,000 writes and spent 0.06 ms per wait (`../qd32-window/`); four 1 MiB
writers hit it 276-309 times per trial and the tail followed
(`../four-writer-attribution/`). Range conflicts and byte-budget waits were
zero at the default. Raising only the count (32) lifted QD32 rate by 15% but
made the four-writer p99 worse (1.32x); adding a byte budget is what keeps the
1 MiB writers' tail short.

## Sweep (seven measured rounds, no placebo)

| Arm | QD32 IOPS | QD32 p99 | Four-writer MiB/s | Four-writer p99 | One-writer MiB/s |
|---|---:|---:|---:|---:|---:|
| 16 / none (default) | 59,524 | 1.647 ms | 934.4 | 11.60 ms | 1470.9 |
| 32 / none | 68,493 | 1.712 ms | 917.9 | 16.06 ms | 1435.4 |
| 64 / 4 MiB | 69,444 | 1.696 ms | 907.1 | 5.93 ms | 1429.5 |
| 64 / 8 MiB | 64,103 | 1.679 ms | 945.4 | 8.72 ms | 1535.6 |

`table.txt` holds the full figures, including p50/p95 and paired ratios;
`python3 -B verify.py --check` re-derives it from `raw/`.

## Method

- Client iml310, server iml39 (5.14 kernels), 25GbE, `/dev/shm` export,
  server `--workers 16`, metrics off (uninstrumented timing).
- One client binary; arms differ only in flags (effective settings in
  `raw/*/gate21*-config-*.ini`). Fresh mount per arm per workload. Arm order
  rotates every round and reverses on odd rounds; round 0 is warmup. A trial
  starts only when the server's 1-minute load average is at most 40.
- QD32: fio libaio, `--bs=4k --iodepth=32 --number_ios=10000` in a 64 MiB
  pre-sized file, `--fallocate=none`, crc32c verify of every block. Four
  writers: the pinned `multi-write-1m-x4` shape (4 x 512 MiB, 1 MiB sync
  writes, fio default allocation), every byte read back on the server. One
  writer: 4 GiB in 1 MiB writes timed through fsync and close, every byte
  read back on the server.
- Hashes: `raw/pins.txt`. Harness: `harness/gate21.py` (sweep) and
  `harness/gate21c.py` (confirmation, adds the placebo arm).
