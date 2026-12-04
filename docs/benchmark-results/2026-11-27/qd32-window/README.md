# QD32 random-write window attribution

## Findings

- **The QD32 limit is the per-handle request count.** With the default
  `--write-max-in-flight 16`, a single fio job at queue depth 32 hit the count
  limit 169 times in 10,000 writes; range conflicts, byte-budget waits and
  other waits were all zero. Most async starts saw 9-16 writes already in
  flight. Raising the limit to 32 removed the waits (1 left) and gained 13.2%
  in IOPS, 5/5 pairs.
- **SSHFS was not the faster peer in this run.** SSHFS 3.7.3 (default) and
  3.7.7 (`max_conns=4`) reached 14.5k and 13.7k IOPS against vbaurfs' 48.5k,
  with p99 of 32-35 ms against 1.8 ms. This contradicts the 2026-11-26 pin
  (59.6k vbaurfs vs 114.9k SSHFS), but that pin's README already warns its
  peer arm drifted between 717 and 123k IOPS. Server load during this run was
  17-23. Treat the SSHFS figures as specific to this run.

| Arm | IOPS (median) | p50 | p95 | p99 | Paired vs default | Count waits |
|---|---:|---:|---:|---:|---:|---:|
| vbaurfs default (16) | 48,544 | 0.586 ms | 1.004 ms | 1.843 ms | - | 169 |
| `--write-max-in-flight 32` | 53,476 | 0.553 | 0.831 | 1.663 | 1.132 (5/5) | 1 |
| `--write-max-in-flight 64` | 52,910 | 0.545 | 0.831 | 1.745 | 1.027 (3/5) | 0 |
| SSHFS 3.7.3 | 14,493 | 0.326 | 10.682 | 32.113 | 0.342 (0/5) | - |
| SSHFS 3.7.7 x4 | 13,680 | 0.326 | 11.207 | 35.389 | 0.264 (0/5) | - |

vbaurfs arms ran with client metrics on, to read the new
`client.write.window_wait.*` and `client.write.inflight_depth.*` counters, so
their absolute IOPS are a little lower than in uninstrumented runs. The
uninstrumented default/candidate comparison is in `../write-window-gate/`.

## Method

- Client iml310, server iml39, 25GbE, `/dev/shm` export, server `--workers 16`.
- fio 3.35 libaio (`--ioengine=external:` with the toolroot plugin),
  `--rw=randwrite --bs=4k --iodepth=32 --number_ios=10000` in a 64 MiB file
  pre-sized on the server, `--direct=1 --fallocate=none`, crc32c verify of
  every written block, `--end_fsync=0`. Seed varies by round, same for every
  arm within a round.
- Six rounds, round 0 warmup; arm order rotates and reverses on odd rounds;
  fresh mount per trial. A trial starts only when the server's 1-minute load
  average is at most 40 (an earlier smoke run at load 821 was discarded).
- Hashes: `raw/pins.txt`. Harness: `harness/qd32.py`.
- `python3 -B verify.py --check` re-derives `table.txt` from `raw/run.jsonl`.
