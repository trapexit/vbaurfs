# Offline complete-trial throughput derivation

This is an offline derivation from preserved runs, not a new study. Complete-trial throughput sums each FIO job's direction-specific io_bytes and divides by the whole FIO process wrapper interval. It therefore includes setup/open/close/fsync and other wrapper work; it is not another FIO internal bw statistic. The difference between these metrics is not attributed solely to fsync.

All values below are MiB/s. Each median and range uses repetitions 1 through 5. The original reference arm is the arm selected by the unchanged internal-metric report in the baseline leg; its reference median here is externally derived.

| Workload | Baseline vb median [min..max] | Candidate vb median [min..max] | Original selected arm (external median; original internal median) | Baseline vb / original | Candidate vb / original | Strongest external cross-leg cached median | Candidate vb / strongest |
|---|---:|---:|---:|---:|---:|---:|---:|
| `write-buffered-1m` | 808.638809 [789.404287..830.798139] | 807.443298 [777.482775..820.675493] | ssh377x4 (549.539802; 731.951393) | 1.471484 | 1.469308 | baseline-full / ssh377x4: 549.539802 | 1.469308 |
| `read-buffered-1m` | 621.192677 [612.953830..627.401509] | 616.164992 [612.033028..628.368955] | ssh373 (551.892684; 719.101123) | 1.125568 | 1.116458 | baseline-full / ssh373: 551.892684 | 1.116458 |
| `read-direct-1m` | 940.822446 [906.894001..1069.075287] | 920.415079 [909.558647..931.036295] | ssh377x4 (361.812732; 421.833161) | 2.600302 | 2.543899 | loadgate-controlled-full / ssh377x4: 369.444040 | 2.491352 |
| `write-fsync-1m` | 576.510572 [557.638107..606.610991] | 580.879697 [551.046083..597.499169] | ssh373 (427.658506; 723.163841) | 1.348063 | 1.358279 | loadgate-controlled-full / ssh377x4: 463.763263 | 1.252535 |
| `randread-4k-qd1` | 18.843622 [18.456681..19.813468] | 18.489143 [18.242406..18.871633] | ssh373 (12.722616; 17.659358) | 1.481112 | 1.453250 | baseline-full / ssh373: 12.722616 | 1.453250 |
| `randread-4k-qd32` | 38.922799 [37.043508..42.055104] | 39.089466 [38.314634..40.619586] | ssh373 (34.827665; 153.186274) | 1.117583 | 1.122368 | baseline-full / ssh377x4: 36.149183 | 1.081337 |
| `multi-read-1m-x4` | 1280.844212 [1251.172019..1407.703937] | 1316.721207 [1278.951949..1336.162824] | ssh373 (834.903424; 1251.260439) | 1.534123 | 1.577094 | baseline-full / ssh373: 834.903424 | 1.577094 |
| `multi-write-1m-x4` | 919.949377 [875.702564..966.306689] | 929.291524 [881.824731..955.639051] | ssh377x4 (1143.778363; 2441.722685) | 0.804307 | 0.812475 | loadgate-controlled-full / ssh377x4: 1168.235564 | 0.795466 |

## Every cached-SSHFS complete-trial median

The JSON retains median, minimum, maximum, and all five values for every arm and leg.

| Workload | Leg | ssh373 | ssh377 | ssh377x4 |
|---|---|---:|---:|---:|
| `write-buffered-1m` | baseline-full | 517.036665 | 502.044213 | 549.539802 |
| `write-buffered-1m` | loadgate-controlled-full | 509.033438 | 529.357597 | 545.208847 |
| `read-buffered-1m` | baseline-full | 551.892684 | 528.074804 | 534.222479 |
| `read-buffered-1m` | loadgate-controlled-full | 518.208399 | 536.755057 | 526.777707 |
| `read-direct-1m` | baseline-full | 359.649185 | 357.044081 | 361.812732 |
| `read-direct-1m` | loadgate-controlled-full | 360.121700 | 360.989661 | 369.444040 |
| `write-fsync-1m` | baseline-full | 427.658506 | 410.715876 | 430.275044 |
| `write-fsync-1m` | loadgate-controlled-full | 400.201216 | 436.608457 | 463.763263 |
| `randread-4k-qd1` | baseline-full | 12.722616 | 12.260409 | 12.517438 |
| `randread-4k-qd1` | loadgate-controlled-full | 12.150799 | 12.505547 | 12.326192 |
| `randread-4k-qd32` | baseline-full | 34.827665 | 35.337726 | 36.149183 |
| `randread-4k-qd32` | loadgate-controlled-full | 34.959282 | 35.199764 | 35.773446 |
| `multi-read-1m-x4` | baseline-full | 834.903424 | 739.489249 | 725.163051 |
| `multi-read-1m-x4` | loadgate-controlled-full | 704.487046 | 752.928668 | 770.828620 |
| `multi-write-1m-x4` | baseline-full | 760.819604 | 716.706265 | 1143.778363 |
| `multi-write-1m-x4` | loadgate-controlled-full | 657.884715 | 724.806554 | 1168.235564 |

## Descriptive favor counts

A favor count means the vbaurfs complete-trial median is strictly greater than the stated cached-SSHFS reference median. These counts are outputs, not validator success conditions.

| Comparison | FIO favors / 8 | Unchanged cached metadata favors / 9 | Combined cached favors / 17 |
|---|---:|---:|---:|
| Baseline vb vs original baseline-leg-selected arm | 7 / 8 | 9 / 9 | 16 / 17 |
| Candidate vb vs the same original selected arm | 7 / 8 | 9 / 9 | 16 / 17 |
| Candidate vb vs strongest external cross-leg cached arm | 7 / 8 | 9 / 9 | 16 / 17 |

The nine cached metadata comparisons are the unchanged original internal-metric results. The nine uncached metadata comparisons are also unaffected by this FIO-only derivation.

The baseline and candidate arms are chronological full legs, not fresh paired A/B runs. These observations do not establish a universal ranking or source-causal attribution.
