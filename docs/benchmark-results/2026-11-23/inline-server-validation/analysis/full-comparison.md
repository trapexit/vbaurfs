FIO rates use verified transferred bytes divided by external nanosecond wall time, aggregated across jobs; FIO internal bw fields are not used for these rates. Metadata uses the preserved operations/s parser.

The 17 comparisons use five repetitions per full leg. Random-read values below are 4 KiB reads/s; all other FIO values are MiB/s. SSHFS references are selected per workload, not one overall winner.

| Workload | Unit | Control vb | Inline vb | Control best SSHFS | Inline best SSHFS | Inline / strongest SSHFS across both legs | Inline / control |
|---|---|---:|---:|---:|---:|---:|---:|
| `write-buffered-1m` | MiB/s | 779.508 | 802.465 | 3.7.3 553.510 | 3.7.7 569.029 | 1.4102 | 1.0295 |
| `read-buffered-1m` | MiB/s | 608.604 | 603.886 | 3.7.3 580.726 | 3.7.3 577.443 | 1.0399 | 0.9922 |
| `read-direct-1m` | MiB/s | 904.138 | 923.317 | 3.7.3 394.395 | 3.7.7 402.201 | 2.2957 | 1.0212 |
| `write-fsync-1m` | MiB/s | 571.270 | 574.040 | 3.7.7 442.626 | 3.7.7 x4 459.248 | 1.2500 | 1.0049 |
| `randread-4k-qd1` | reads/s | 4701.214 | 4806.195 | 3.7.7 3248.031 | 3.7.3 3245.022 | 1.4797 | 1.0223 |
| `randread-4k-qd32` | reads/s | 9756.127 | 10049.967 | 3.7.7 x4 8917.625 | 3.7.7 9183.062 | 1.0944 | 1.0301 |
| `multi-read-1m-x4` | MiB/s | 1247.327 | 1304.161 | 3.7.3 852.472 | 3.7.7 832.429 | 1.5299 | 1.0456 |
| `multi-write-1m-x4` | MiB/s | 892.029 | 881.292 | 3.7.7 x4 1155.508 | 3.7.7 x4 1189.347 | 0.7410 | 0.9880 |
| `metadata.mkdir` | ops/s | 1607.782 | 1711.461 | 3.7.7 1228.539 | 3.7.3 1227.663 | 1.3931 | 1.0645 |
| `metadata.create_write_close` | ops/s | 1447.926 | 1552.270 | 3.7.7 873.263 | 3.7.3 894.808 | 1.7348 | 1.0721 |
| `metadata.stat` | ops/s | 6129.631 | 6403.497 | 3.7.7 4581.166 | 3.7.3 4723.345 | 1.3557 | 1.0447 |
| `metadata.open_read_close` | ops/s | 3357.547 | 3668.793 | 3.7.7 2079.728 | 3.7.3 2058.949 | 1.7641 | 1.0927 |
| `metadata.chmod` | ops/s | 4945.932 | 4868.035 | 3.7.3 2331.855 | 3.7.3 2366.504 | 2.0571 | 0.9843 |
| `metadata.rename` | ops/s | 1456.664 | 1543.652 | 3.7.3 1357.916 | 3.7.3 1396.324 | 1.1055 | 1.0597 |
| `metadata.readdir` | ops/s | 713.443 | 760.365 | 3.7.7 628.244 | 3.7.3 642.162 | 1.1841 | 1.0658 |
| `metadata.unlink` | ops/s | 2391.944 | 2471.741 | 3.7.3 2135.777 | 3.7.3 2117.605 | 1.1573 | 1.0334 |
| `metadata.rmdir` | ops/s | 3042.779 | 3138.693 | 3.7.7 2352.029 | 3.7.3 2268.534 | 1.3345 | 1.0315 |

The uncached metadata control is compared against ssh377-uncached. It is not mixed into the cached-SSHFS reference.

| Metadata operation | Control vb-uncached ops/s | Inline vb-uncached ops/s | Control SSHFS uncached | Inline SSHFS uncached | Inline / strongest uncached SSHFS across both legs |
|---|---:|---:|---:|---:|---:|
| `metadata.mkdir` | 802.035 | 835.853 | 535.974 | 517.907 | 1.5595 |
| `metadata.create_write_close` | 608.751 | 609.001 | 351.958 | 348.351 | 1.7303 |
| `metadata.stat` | 870.796 | 869.942 | 525.337 | 526.304 | 1.6529 |
| `metadata.open_read_close` | 728.376 | 730.029 | 379.194 | 390.838 | 1.8679 |
| `metadata.chmod` | 838.839 | 844.840 | 473.190 | 482.471 | 1.7511 |
| `metadata.rename` | 398.265 | 400.424 | 245.042 | 245.747 | 1.6294 |
| `metadata.readdir` | 480.928 | 487.887 | 309.141 | 308.657 | 1.5782 |
| `metadata.unlink` | 723.563 | 721.317 | 466.365 | 463.059 | 1.5467 |
| `metadata.rmdir` | 955.703 | 999.980 | 601.854 | 581.260 | 1.6615 |
