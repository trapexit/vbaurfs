# Final verification and cleanup

## Checks performed

- Broader analysis: 240 accepted measurements (60 FIO and 180 metadata), 48 workload arms, five repetitions each.
- Focused comparison: ten accepted QD32 trials, five alternating server-only pairs, 10,000 reads and 10,000 completion samples in every trial.
- Negative controls: an in-memory FIO `error: 1` mutation was rejected; a 9,999-sample completion summary for 10,000 completed reads was rejected. The unmodified positive receipt passed with its original SHA-256, `f420b2ae5b8109ea049746535835de58cf19bfafaeeffa0c62f58f47502c7807`. These checks did not modify the real FIO receipt.
- Scheduler CSV: exact six-column schema, unique metric identities, nonnegative integer counters and summary bounds, 9,372 computed wake-bound observations (sum 5,787, maximum 3), 10,000 ReadFH dispatches, and 40,960,000 bytes in both requested and returned read totals. See [candidate-metrics/validation.json](qd32-wake-paired/candidate-metrics/validation.json). The `valid` status verifies CSV integrity and the expected observation/byte counts; it does not establish actual eventfd writes, awakened worker identities, concurrent dispatch, or response ordering. `active_workers` is a per-session outstanding-request gauge, not a thread gauge.
- Candidate regression command: `make -C <private-source> -j16 check LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread'` returned `CHECK_RC=0`; POSIX reported `21 ok, 2 gaps, 0 unverified`.
- Candidate compiler-diagnostic gate: no compiler `warning:` or `error:` diagnostics were found in its saved build log. Make's jobserver advisory is not claimed to be a compiler diagnostic.
- Executable identity: before-server, after-server, and control-client copies all passed their recorded SHA-256 checks before remote-root deletion. The preserved files make those checks independently repeatable locally.
- New report documentation: ASCII checks passed and 18 local links initially resolved; the additional executable links were checked in the final link pass.

The complete controller outputs for compilation and checks are retained in [build/](build/). The performance analyzer is in [qd32-wake-paired/analyze-wake-pairs.py](qd32-wake-paired/analyze-wake-pairs.py); positive and negative controls tested that exact parser logic against the retained source and raw JSON.

## Remote cleanup result

The owned private root `/dev/shm/vbaurfs-next-latency.AWQsSJ` was checked separately on `iml310.nyp-lab.ms.com` and `iml39.nyp-lab.ms.com`. Each check rejected any process whose command began with `vbaurfs-` and whose arguments contained this private root, then checked every mounted arm before deletion.

Results observed on both hosts:

```text
PRIVATE_ROOT_REMOVED /dev/shm/vbaurfs-next-latency.AWQsSJ
```

The combined remote check printed `REMOTE_LIVENESS_AND_PRIVATE_DELETE_PASS`. The root was confirmed absent after each deletion. No unrelated lab root or process was targeted. The local session scratch `/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-next-performance` was checked for private mounts and removed after the remaining reproducibility helpers and exact binaries were preserved. It was confirmed absent afterward. No unrelated lab root, process, or scratch root was targeted. No git commit was created.

## Interpretation boundary

The result is a **negative performance trial for this candidate**, not a rewritten history of the broader comparison. It does not assign a universal regression, declare another component to be the next bottleneck, or authorize reverting a pre-existing working-tree change. The broader I/O and cache-matched metadata advantages are measured baseline properties in this fixture. No unsupported performance-improvement claim is retained.
