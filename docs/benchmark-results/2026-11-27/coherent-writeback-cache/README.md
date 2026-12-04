# Kernel writeback cache in coherent write mode (pre-6.6 kernels)

## Decision

Do not change the default. Turning on the kernel writeback cache in the
coherent write mode is slower for large writes and faster only for small
ones:

| Workload | coherent (default) | + `--kernel-writeback-cache` | Paired ratio | Favorable pairs |
|---|---:|---:|---:|---:|
| 1 writer, 4 GiB, 1 MiB writes | 1492.6 MiB/s | 1257.7 MiB/s | 0.839x | 0/5 |
| 8 writers x 256 MiB, 1 MiB writes | 2635.8 MiB/s | 2303.3 MiB/s | 0.886x | 0/5 |
| 1 writer, 64 MiB, 4 KiB writes | 223.0 MiB/s | 441.6 MiB/s | 1.737x | 5/5 |

The large-write regressions fail the adoption gate outright. The small-write
gain is real (5/5 pairs, CPU per GiB 6.0 -> 1.2 s) but would also bring the
known semantic costs listed below, so it is not a reason to change the
default. `--kernel-writeback-cache` remains available as an explicit opt-in for
small-write workloads that accept those costs.

The direct path (`--fast-write-only`) was measured as the ceiling:

| Workload | coherent (default) | `--fast-write-only` | Paired ratio | Favorable pairs |
|---|---:|---:|---:|---:|
| 1 writer, 4 GiB | 1492.6 MiB/s | 2361.0 MiB/s | 1.619x | 5/5 |
| 8 writers x 256 MiB | 2635.8 MiB/s | 2550.3 MiB/s | 0.965x | 1/5 |
| 1 writer, 4 KiB writes | 223.0 MiB/s | 284.0 MiB/s | 1.266x | 4/5 |

This confirms the 2026-11-26 finding: the coherent default costs about a third
of single-stream large-write throughput and nothing for parallel writers to
separate files. Recovering it needs one of the plan's 2.2 variants, which need
a product decision first.

## Why the writeback cache was a candidate

The P-13 auto-disable (`src/client.cpp`, `fuse_init` option resolution) turns
the kernel writeback cache off whenever `--direct-write` is on, because direct
I/O bypasses the cache. In coherent mode, write-only handles are not direct,
so that rationale did not obviously apply and each `write()` became a
synchronous write-through `FUSE_WRITE`. The measurement shows the
write-through path is not the bottleneck for large writes: with 1 MiB writes
the coherent arm already sends exactly one 1 MiB `WriteFH` per write (4096
RPCs for 4 GiB), and adding kernel writeback adds page-cache dirtying and
writeback scheduling on top.

Semantic costs that would also apply had it been adopted: writable `O_APPEND`
handles stay direct under writeback, so a pre-6.6 page-cached reader can see
stale appended bytes (the recorded `--only writeback` gap), the P-13 stale
mtime mix returns for those handles, and write errors surface at
writeback/fsync/close instead of at `write()`.

## Method

- Hosts: client iml310 (5.14.0-611.54.1.el9_7), server iml39
  (5.14.0-687.10.1.el9_8), 25GbE, server export on `/dev/shm`, server started
  with `--workers 16` under `ssh-bound`.
- One client binary for all arms; arms differ only in flags. Effective
  configuration of each arm is in `raw/config-*.ini`.
- Six rounds; round 0 is warmup and excluded. Arm order rotates every round
  and reverses on odd rounds. Each arm/workload gets a fresh mount.
- Timing runs from the first `open` to the last `close`, including `fsync`.
  Rates are MiB written per elapsed second.
- Every file is checked on the server after unmount: exact size and the
  expected 1 MiB pattern at the start, middle and end.
- Metrics were enabled on the client in every trial to confirm the selected
  data path (`client.fuse.direct_write_disabled_for_coherence`,
  `client.fuse.writeback_cache_requested`, `client.fuse.direct_write_handles`)
  and to read client CPU (`process.cpu.*`). The server ran without metrics.
- Binary and source hashes: `raw/pins.txt`. Harness: `harness/wb-ab.py`.

## Reproduce the table

```
python3 -B verify.py --check
```

It recomputes `table.txt` from `raw/run.jsonl` and fails if they differ.

## Limits

Five measured pairs per cell on a shared server host (load average about
15-20 at start). The client CPU figure covers the whole client process for
the trial, not just the data path. Only `/dev/shm` exports were tested.
