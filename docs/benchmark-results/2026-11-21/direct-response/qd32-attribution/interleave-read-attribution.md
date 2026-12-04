# Interleaved QD32 direct-response attribution

Source: `probe/interleave-read01.sh` and the eight raw cases under `complete-comparison/artifacts/`.
Scope is exactly four fresh pairs, eight cases, and 80,000 completed 4 KiB random reads. Execution order is derived independently for each pair by sorting its qd32 case-receipt `trial-order.jsonl` records by `start_epoch_ns`, not inferred from loop parity or the prior analysis brief: pairs 1 and 3 ran base then candidate; pairs 2 and 4 ran candidate then base.

## Paired measurements

Durations are mean microseconds. B / C means base / candidate. `Direct frames` counts `server.response.ReadFH.direct_frames`; `enqueued` is the all-response counter `server.response.enqueued`. Direct-send mean covers all direct response opcodes, dominated by ReadFH; its sample count equals all direct frames, not ReadFH frames alone. Base direct send is n/a because its CSV has no `direct_send_ns` row.

Case labels (base / candidate): pair 1 = `interleave-read02-base-r1` / `interleave-read02-candidate-r1`; pair 2 = `interleave-read02-base-r2` / `interleave-read02-candidate-r2`; pair 3 = `interleave-read02-base-r3` / `interleave-read02-candidate-r3`; pair 4 = `interleave-read02-base-r4` / `interleave-read02-candidate-r4`.

| Pair | Order | IOPS B / C | C/B | pread us B / C | dispatch us B / C | worker us B / C | direct send us B / C | enqueued B / C | direct frames B / C | frontend us B / C | queue mean B / C | loadavg B / C |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | base -> candidate | 257.288 / 450.045 | 1.7492 | 15527.947 / 8856.378 | 15529.746 / 8858.249 | 15530.948 / 8859.441 | n/a / 18.702 | 10063 / 84 | 0 / 9916 | 3.290 / 3.208 | 1.055 / 0.016 | 5.18 4.21 3.97 / 5.23 4.33 4.02 |
| 2 | candidate -> base | 146.120 / 357.015 | 2.4433 | 27348.730 / 11175.947 | 27350.511 / 11177.692 | 27351.788 / 11178.864 | n/a / 18.288 | 10061 / 14 | 0 / 9986 | 3.066 / 2.917 | 1.048 / 0.003 | 4.19 4.39 4.23 / 5.02 4.59 4.18 |
| 3 | base -> candidate | 721.293 / 2356.268 | 3.2667 | 5525.965 / 1667.196 | 5527.652 / 1668.960 | 5528.777 / 1670.111 | n/a / 18.126 | 10061 / 90 | 0 / 9910 | 3.401 / 2.952 | 1.047 / 0.018 | 3.81 4.29 4.20 / 14.41 6.46 4.90 |
| 4 | candidate -> base | 2364.625 / 2341.372 | 0.9902 | 1664.617 / 1675.680 | 1666.400 / 1677.725 | 1667.506 / 1678.995 | n/a / 19.005 | 10061 / 116 | 0 / 9884 | 3.584 / 3.271 | 1.034 / 0.022 | 19.73 8.42 5.61 / 11.64 6.44 4.94 |

## Millisecond view and variability

The direct-send means below are about 0.018-0.019 ms (18-19 us), not 18-19 ms. Pread min/max columns show the large timing spread within each case; these are concurrent QD32 observations.

| Pair | pread ms B / C | pread min-max us B | pread min-max us C | dispatch ms B / C | worker ms B / C | direct send ms B / C |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 15.527947 / 8.856378 | 1576.558-732518.489 | 1547.374-525429.891 | 15.529746 / 8.858249 | 15.530948 / 8.859441 | n/a / 0.018702 |
| 2 | 27.348730 / 11.175947 | 1605.832-1021922.393 | 1577.069-551412.202 | 27.350511 / 11.177692 | 27.351788 / 11.178864 | n/a / 0.018288 |
| 3 | 5.525965 / 1.667196 | 1570.344-135501.875 | 1556.266-6950.685 | 5.527652 / 1.668960 | 5.528777 / 1.670111 | n/a / 0.018126 |
| 4 | 1.664617 / 1.675680 | 1544.555-4099.009 | 1563.079-11475.970 | 1.666400 / 1.677725 | 1.667506 / 1.678995 | n/a / 0.019005 |

## Unit and provenance rules

For every timing metric, `mean_us = total_ns / count / 1000`; the JSON retains `total_ns`, count, min/max microseconds, and mean microseconds. Queue mean is `total / count` and is dimensionless. For example, 15527.946 us is 15.527946 ms, not 15527 ms or 15.527 seconds.

Base direct frames total: 0 (zero in every base case). Candidate direct frames total: 39696 (greater than zero in every candidate case).

Each case in JSON records its exact fio JSON, metrics CSV, trial-order JSONL, runtime config, server argv, and server hash file, with SHA256. Runtime config and argv bind each base case to `complete-comparison/base/vbaurfs-server` and each candidate case to `complete-comparison/candidate/vbaurfs-server`; each case records its shared export root `complete-comparison/export` and the recorded executable hash. No authentication token was read or included.

For all eight cases, the consumed artifact `server-metrics.csv` is byte-identical to `complete-comparison/run/<label>/server-metrics.csv`, and its snapshot timestamp is after the fio trial end. The retained `server-metrics.unavailable` marker records the post-teardown collection state, not missing final metrics. Counter checks also confirmed that all per-op direct frames plus enqueued responses equal scheduler batch-enqueued responses and total dispatch requests, and that `direct_send_ns` count equals all direct frames.

## Bounded interpretation and limits

These pairs support comparing direct-response send cost against measured backend pread time and observed per-pair IOPS. They do not support adding pread plus send means to predict serial throughput: pread timings vary widely, and QD32 execution is concurrent. Direct-send time is not thereby attributed entirely to cryptography.

The independent tmpfs replay verdict is pending; no tmpfs replay artifacts were read or used. This artifact proves no completion claim for the broader 17-metric target.
