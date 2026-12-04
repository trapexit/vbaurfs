# Four-writer allocation and tail attribution

## Findings

1. **Allocation time is backend `fallocate(2)` time, not vbaurfs
   serialization.** On the server, `fallocate` itself took 162.6 ms on
   average for a 512 MiB tmpfs file (144 calls, 46-214 ms). Handle lease
   acquisition took 0.002 ms on average and dispatch added 0.007 ms. With
   fio's default `create_serialize=1`, the four reservations run one after
   another inside fio before any data is written. With `create_serialize=0`
   they overlap and the complete rate rises from 955.9 to 1180.7 MiB/s on the
   same vbaurfs binary. Overlap happens on the client side, the server and the
   kernel; vbaurfs does not serialize independent files' allocations. There
   is nothing to fix in vbaurfs for this part: the remaining cost is the
   backend honoring the reservation.
2. **The four-writer tail comes from the per-handle window holding 16 MiB.**
   With the default window (16 x 1 MiB in flight per handle), every trial hit
   the count limit 276-309 times and per-job write p99 was 10.6-12.9 ms. A
   2 MiB per-handle byte budget cuts p99 to 3.7-4.0 ms (matching SSHFS's
   5.1-5.3 ms or better) at a 1-3% complete-rate cost in the
   allocation-bound policies and +0.6% without allocation. A 4 MiB budget
   lands in between.
3. **vbaurfs leads SSHFS x4 on this host pair today.** SSHFS 3.7.7 with four
   connections completed at 514-519 MiB/s against vbaurfs' 956-1261 MiB/s in
   every policy, 0/5 favorable pairs for SSHFS. This does not match the
   2026-11-26 pin (664.3 vs 808.5 MiB/s for SSHFS). The likely cause is the
   current server host load (vLLM inference load of 16-35 at trial start);
   both arms ran interleaved under the same conditions, so the comparison
   holds for this run, not as a general claim.

| Policy | vbaurfs default | 2 MiB byte budget | SSHFS x4 | vbaurfs default p99 | 2 MiB p99 | SSHFS x4 p99 |
|---|---:|---:|---:|---:|---:|---:|
| fio default (serialized allocation) | 955.9 MiB/s | 918.1 | 519.3 | 10.55 ms | 3.69 | 5.34 |
| `create_serialize=0` (parallel allocation) | 1180.7 | 1162.6 | 518.1 | 10.88 | 3.65 | 5.14 |
| `--fallocate=none` | 1260.6 | 1268.5 | 513.8 | 12.85 | 4.01 | 5.24 |

Complete rate is 4 x 512 MiB divided by the fio process wall time. p99 is the
median over the five measured rounds of the median per-job write completion
p99. The whole table, plus counters, is re-derived from raw data by
`verify.py`.

## What this means for the plan

Plan item 2.4 is closed: no vbaurfs change can recover the allocation time
without skipping required work. Plan item 2.1 continues: the byte budget is
the tail lever, and its adoption gate needs the QD32 and single-stream
results measured together with it (see `../qd32-window/`).

## Method

- Client iml310, server iml39 (5.14 kernels), 25GbE, `/dev/shm` export,
  server `--workers 16` with metrics on and a graceful `SIGTERM` so its dump
  was written (`raw/server-metrics.csv`; cumulative over the whole run).
- Six rounds; round 0 is warmup. Policy order reverses on odd rounds; arm
  order rotates every round and reverses on odd rounds. Fresh mount per trial.
- Workload: the pinned `multi-write-1m-x4` shape. Four fio jobs, 512 MiB each,
  1 MiB sync writes, `--buffer_pattern=0xac`, no fsync. Every file is read back
  on the server in full after unmount and must be 512 MiB of `0xac`.
- vbaurfs client metrics were on in every trial to read
  `client.fuse.fallocate.latency_ns`, `client.write.window_wait.*` and
  in-flight depth. SSHFS 3.7.7 used `max_conns=4`.
- Server load was gated: a trial started only when the server's 1-minute
  load average was at most 40.
- Hashes: `raw/pins.txt`. Harness: `harness/mw4.py`.

## Limits

Five measured rounds per cell; tmpfs backend only. The client-side metrics
add a little overhead to every vbaurfs arm equally. The SSHFS result is far
below its 2026-11-26 pin and should be re-measured on a quieter server before
it is quoted anywhere else.
