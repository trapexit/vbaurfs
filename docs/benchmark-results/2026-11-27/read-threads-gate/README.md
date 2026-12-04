# FUSE read threads: 8 (default) vs 32

## Question

With added RTT, QD32 random read trails SSHFS (0.68x at 5 ms,
`../scorecard/`). The default client serves FUSE requests on 8
synchronous read threads (`--fuse-read-threads 8`), and the instrumented
5 ms round showed exactly 8 reads in flight. Does
`--fuse-read-threads 32` lift QD32 read without costing anything else?

## Loopback gate (`loopback/`)

Same binaries as the scorecard (client `c1e138e8...`, server
`eb42eeea...`). Three arms per round: default (`vb`), a same-flags
placebo (`vb-placebo`) and the candidate (`vb-rt32`). Nine measured
rounds plus one warmup; arm order rotates and reverses by round; fresh
mount per trial. `loopback-gate.txt` is
`python3 -B tools/scorecard_gate.py loopback vb-rt32`:

| cell | candidate/default (median paired) | rounds favoring | placebo/default | placebo range |
|---|---:|---:|---:|---|
| rand-read-4k-qd32 | 1.516 | 8/9 | 0.963 | 0.554-1.085 |
| rand-write-4k-qd32 | 1.148 | 5/9 | 1.040 | 0.251-1.270 |
| untar | 1.069 | 6/9 | 1.154 | 0.748-1.426 |
| seq-write-4 | 1.038 | 6/9 | 1.038 | 0.651-1.139 |
| rand-read-4k-qd1 | 1.008 | 6/9 | 1.068 | 0.903-1.314 |
| seq-read-4 | 1.005 | 5/9 | 1.027 | 0.807-1.731 |
| meta | 0.980 | 2/9 | 1.043 | 0.957-1.491 |
| ls-l | 0.954 | 2/9 | 0.973 | 0.849-1.143 |
| seq-write-1 | 0.881 | 2/9 | 0.919 | 0.787-1.890 |
| seq-read-1 | 0.847 | 0/9 | 0.873 | 0.558-1.045 |

QD32 random read passes the plan's gate on loopback (median gain above
the placebo's range, 8 of 9 rounds; 1.74x and 9 of 9 against the placebo
arm). Everything else sits inside the placebo's spread. seq-read-1
favored the default in all 9 rounds, but the placebo arm, which runs the
same flags as the default, also trails it (0.873x): against the placebo
the candidate is 0.966x, and its p99 2.6 -> 3.3 ms. The host's load
average was 12-16 during the run, so the one-stream cells are not decided
by loopback. QD32 client RSS rose 19 -> 45 MiB.

Earlier screen (`../scorecard/thread-probe/`, 3 rounds, added 5 ms RTT on
loopback): QD32 random read 1,490 -> 5,944 IOPS with QD1, one-stream read
and meta unchanged.

## Cross-host gate (`cross-host/`)

iml310 -> iml39, same binaries and arms, nine measured rounds plus one
warmup, LAN and 5 ms added RTT (540 trials, all passed;
`cross-host-gate.txt` is `scorecard_gate.py cross-host vb-rt32`):

| cell | rtt | 32 threads / default (median paired) | rounds favoring | placebo / default | placebo range |
|---|---|---:|---:|---:|---|
| rand-read-4k-qd32 | lan | 2.485 | 9/9 | 1.043 | 0.932-1.190 |
| rand-read-4k-qd32 | 5 ms | 3.977 | 9/9 | 1.001 | 0.996-1.003 |
| rand-write-4k-qd32 | lan | 0.992 | 4/9 | 1.004 | 0.865-1.207 |
| rand-write-4k-qd32 | 5 ms | 0.999 | 1/9 | 1.000 | 0.999-1.002 |
| seq-write-1 | lan | 0.968 | 2/9 | 0.959 | 0.842-1.150 |
| seq-write-1 | 5 ms | 0.943 | 1/9 | 0.973 | 0.936-1.034 |
| seq-read-1 | lan / 5 ms | 1.057 / 0.999 | 6/9 / 4/9 | 1.007 / 0.996 | |
| seq-read-4, rand-read-4k-qd1, meta, ls-l, untar | both | 0.96-1.10 | | 0.98-1.04 | |

QD32 random read clears the gate by a wide margin: 58,608 -> 140,351
IOPS (2.49x paired) on the LAN with p99 725 -> 424 us, and 1,541 -> 6,133
IOPS (3.98x) at 5 ms, beating SSHFS 3.7.7 x4's 2,254, with p99 20.8 ->
5.3 ms. Every other rate is inside the placebo's spread, but two tails
get worse:

- QD32 random write p99 on the LAN rises 1,171 -> 2,769 us (placebo
  1,253; candidate range 2,441-3,260, outside the default's 872-1,384).
  At 5 ms it is 26.9 -> 31.1 ms, inside the placebo's 15.4-36.4 ms.
- seq-write-1 favors the default in 7 of 9 LAN rounds and 8 of 9 at 5 ms
  (rate 0.97x / 0.94x), inside the placebo's range.

With 32 synchronous FUSE threads more write callbacks reach the client at
once and wait on the same 16-request write window, so the write tail moves
from the kernel queue into the client.

## Decision

Not adopted as the default: the plan's gate requires that p99 not regress,
and the LAN QD32 write p99 more than doubled outside the placebo's range.
`--fuse-read-threads 32` stays an opt-in for random-read-heavy mounts,
especially over higher-latency links. Raising read concurrency without the
write tail (for example a separate thread budget for reads) is the open
follow-up.
