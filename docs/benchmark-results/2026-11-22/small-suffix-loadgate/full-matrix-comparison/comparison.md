# Offline full-matrix comparison

All rows below were accepted only after exact receipt coverage, FIO I/O counts/errors, metadata counts/payload verification, and trial-order validation. Medians, minima, and maxima are descriptive observations, not significance bounds.

The primary cached-SSHFS reference is selected per workload in the baseline leg. The JSON also retains the stronger selection across both legs. Ratios do not affect validator success.

FIO `MiB/s aggregate` is the per-trial sum of FIO-internal per-job bandwidth, converted from KiB/s. It is not the complete FIO process's aggregate `io_bytes` divided by wrapper wall time. Metadata uses operations/s. These conventions are separate from the Class A external wall-time results; a complete-trial derivation must not be silently substituted for or mixed with either original metric.

| Workload | Unit | Baseline vb median [min..max] | Candidate vb median [min..max] | Baseline-leg best SSHFS | Best median | Candidate / best | Candidate / baseline |
|---|---|---:|---:|---|---:|---:|---:|
| `write-buffered-1m` | MiB/s aggregate | 1472.322070 [1457.651245..1519.287833] | 1455.579247 [1365.333333..1473.381294] | ssh377x4 | 731.951393 | 1.988628 | 0.988628 |
| `read-buffered-1m` | MiB/s aggregate | 834.215885 [811.410460..863.406407] | 827.474747 [812.376040..839.344262] | ssh373 | 719.101123 | 1.150707 | 0.991919 |
| `read-direct-1m` | MiB/s aggregate | 1482.983345 [1383.783783..1919.400187] | 1476.568132 [1441.238564..1488.372092] | ssh377x4 | 421.833161 | 3.500360 | 0.995674 |
| `write-fsync-1m` | MiB/s aggregate | 1475.504322 [1456.614509..1605.015674] | 1430.167597 [1343.832021..1553.869499] | ssh373 | 723.163841 | 1.977654 | 0.969274 |
| `randread-4k-qd1` | MiB/s aggregate | 31.552907 [30.613244..33.501286] | 30.469969 [30.001920..31.125498] | ssh373 | 17.659358 | 1.725429 | 0.965679 |
| `randread-4k-qd32` | MiB/s aggregate | 252.016129 [220.692090..258.692053] | 244.140625 [227.107557..260.416666] | ssh373 | 153.186274 | 1.593750 | 0.968750 |
| `multi-read-1m-x4` | MiB/s aggregate | 2848.286275 [2770.762808..2896.492709] | 2842.222248 [2816.861319..3059.559978] | ssh373 | 1251.260439 | 2.271487 | 0.997871 |
| `multi-write-1m-x4` | MiB/s aggregate | 2840.662376 [2777.301816..2847.141404] | 2838.915459 [2750.351496..2846.246126] | ssh377x4 | 2441.722685 | 1.162669 | 0.999385 |
| `metadata.mkdir` | operations/s | 1706.727617 [1576.711716..1796.787470] | 1719.051613 [1662.068485..1797.766302] | ssh373 | 1208.199652 | 1.422821 | 1.007221 |
| `metadata.create_write_close` | operations/s | 1479.047211 [1440.812327..1505.413408] | 1467.371485 [1463.370164..1546.193518] | ssh373 | 888.979839 | 1.650624 | 0.992106 |
| `metadata.stat` | operations/s | 6544.144639 [6232.629078..6596.922071] | 6279.181594 [6092.572589..6585.203398] | ssh373 | 4627.895229 | 1.356812 | 0.959511 |
| `metadata.open_read_close` | operations/s | 3657.360496 [3480.838785..4647.550790] | 3559.971015 [3486.778323..3613.696456] | ssh373 | 2011.695369 | 1.769637 | 0.973372 |
| `metadata.chmod` | operations/s | 4896.334931 [4743.387436..4977.961940] | 4817.848727 [4683.383390..4945.377587] | ssh373 | 2348.816867 | 2.051181 | 0.983970 |
| `metadata.rename` | operations/s | 1547.775657 [1499.854312..1653.746811] | 1501.354896 [1473.215634..1546.485164] | ssh373 | 1368.003780 | 1.097479 | 0.970008 |
| `metadata.readdir` | operations/s | 752.731239 [741.600663..761.165387] | 727.473658 [689.926396..752.560399] | ssh373 | 628.100499 | 1.158212 | 0.966445 |
| `metadata.unlink` | operations/s | 2415.609601 [2381.414696..2521.705056] | 2387.561783 [2356.568759..2483.871446] | ssh373 | 2082.689858 | 1.146384 | 0.988389 |
| `metadata.rmdir` | operations/s | 3016.497527 [2958.832871..3266.231332] | 2999.848883 [2875.238582..3233.986612] | ssh373 | 2359.851377 | 1.271202 | 0.994481 |

## Every cached-SSHFS and local median

These controls remain visible rather than being hidden by the per-workload reference selection.

| Workload | Leg | ssh373 | ssh377 | ssh377x4 | local |
|---|---|---:|---:|---:|---:|
| `write-buffered-1m` | baseline | 731.689889 | 704.748796 | 731.951393 | 5158.690176 |
| `write-buffered-1m` | candidate | 709.632710 | 759.080800 | 712.843717 | 5019.607842 |
| `read-buffered-1m` | baseline | 719.101123 | 671.035386 | 684.491978 | 7876.923077 |
| `read-buffered-1m` | candidate | 654.731458 | 674.794068 | 667.535853 | 7787.072243 |
| `read-direct-1m` | baseline | 420.706656 | 419.586150 | 421.833161 | 7135.888501 |
| `read-direct-1m` | candidate | 419.758146 | 419.586150 | 429.620306 | 7211.267605 |
| `write-fsync-1m` | baseline | 723.163841 | 651.399490 | 674.127715 | 4511.013215 |
| `write-fsync-1m` | candidate | 647.691334 | 751.835535 | 738.816738 | 4830.188679 |
| `randread-4k-qd1` | baseline | 17.659358 | 16.489024 | 16.664888 | 2790.178571 |
| `randread-4k-qd1` | candidate | 16.289616 | 16.844544 | 16.672001 | 2790.178571 |
| `randread-4k-qd32` | baseline | 153.186274 | 146.851503 | 147.405660 | 2441.406250 |
| `randread-4k-qd32` | candidate | 149.664750 | 151.405038 | 149.664750 | 2297.794117 |
| `multi-read-1m-x4` | baseline | 1251.260439 | 1056.078572 | 1029.922376 | 28654.204668 |
| `multi-read-1m-x4` | candidate | 981.783428 | 1079.884370 | 1114.103312 | 28381.800384 |
| `multi-write-1m-x4` | baseline | 1230.610611 | 1067.279114 | 2441.722685 | 12901.138443 |
| `multi-write-1m-x4` | candidate | 1016.995836 | 1104.367321 | 2563.541337 | 13004.608892 |
| `metadata.mkdir` | baseline | 1208.199652 | 1147.764294 | 1152.810476 | 67984.662660 |
| `metadata.mkdir` | candidate | 1127.176222 | 1202.281702 | 1146.352930 | 69097.159243 |
| `metadata.create_write_close` | baseline | 888.979839 | 822.491310 | 859.796664 | 27204.824525 |
| `metadata.create_write_close` | candidate | 851.207671 | 851.537343 | 860.515967 | 28190.704251 |
| `metadata.stat` | baseline | 4627.895229 | 4267.757264 | 4437.363221 | 485148.865504 |
| `metadata.stat` | candidate | 4464.100813 | 4345.027832 | 4448.643608 | 466855.696538 |
| `metadata.open_read_close` | baseline | 2011.695369 | 1867.007142 | 1894.729773 | 275484.711907 |
| `metadata.open_read_close` | candidate | 1974.902042 | 1946.121036 | 1899.671069 | 253706.396750 |
| `metadata.chmod` | baseline | 2348.816867 | 2222.825754 | 2228.366130 | 56757.836306 |
| `metadata.chmod` | candidate | 2205.053341 | 2334.459273 | 2223.298961 | 73636.474325 |
| `metadata.rename` | baseline | 1368.003780 | 1279.173696 | 1324.943475 | 27356.774122 |
| `metadata.rename` | candidate | 1293.473758 | 1339.007444 | 1327.302209 | 37821.249438 |
| `metadata.readdir` | baseline | 628.100499 | 597.005954 | 585.708872 | 46132.467693 |
| `metadata.readdir` | candidate | 605.705143 | 611.812211 | 591.922188 | 34782.549680 |
| `metadata.unlink` | baseline | 2082.689858 | 1908.015582 | 1996.619422 | 56254.453067 |
| `metadata.unlink` | candidate | 1984.085616 | 2048.589069 | 2034.263770 | 71662.097730 |
| `metadata.rmdir` | baseline | 2359.851377 | 2092.210079 | 2240.450277 | 65351.468366 |
| `metadata.rmdir` | candidate | 2177.586419 | 2170.937326 | 2247.051265 | 81088.203694 |

## Separate uncached metadata control

| Phase | Baseline vb-uncached | Candidate vb-uncached | Baseline ssh377-uncached | Candidate ssh377-uncached | Candidate vb / baseline ssh377 |
|---|---:|---:|---:|---:|---:|
| `mkdir` | 818.657399 | 804.881267 | 517.676571 | 524.223572 | 1.554796 |
| `create_write_close` | 591.806258 | 582.044563 | 351.526008 | 349.096503 | 1.655765 |
| `stat` | 856.786079 | 857.117668 | 522.121348 | 522.331656 | 1.641606 |
| `open_read_close` | 722.580122 | 720.569435 | 378.210003 | 377.264310 | 1.905210 |
| `chmod` | 846.149372 | 829.431392 | 470.596433 | 466.398029 | 1.762511 |
| `rename` | 396.216509 | 402.394031 | 245.281348 | 242.607158 | 1.640541 |
| `readdir` | 489.253785 | 480.758655 | 306.447501 | 308.897795 | 1.568812 |
| `unlink` | 707.718067 | 714.557971 | 460.239154 | 466.517105 | 1.552580 |
| `rmdir` | 950.045898 | 952.330093 | 580.829783 | 578.303961 | 1.639603 |

Five-repetition descriptive observations from chronological full legs. No significance test, universal ranking, whole-host isolation, or source/binary byte-identity conclusion is inferred. Runtime and source identifiers are preserved separately.
