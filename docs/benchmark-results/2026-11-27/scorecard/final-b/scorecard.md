# vbaurfs scorecard

- mode: remote; profile: quick; measured rounds: 5; warmup rounds: 1; diagnostic: no
- started: 2026-11-28T03:45:56.664194+00:00; finished: 2026-11-28T03:50:47.160626+00:00
- client host: iml310.nyp-lab.ms.com (kernel 5.14.0-611.54.1.el9_7.x86_64); server host: iml39.nyp-lab.ms.com (kernel 5.14.0-687.10.1.el9_8.x86_64)
- export: /var/tmp (fs xfs); local arm dir fs: tmpfs
- cold server cache: on; added RTT arms (ms): none
- binaries: client c1e138e813dd34fa, server eb42eeea8c710ca3

## Rate matrix (median of measured rounds; ratio is vs vb)

| cell | unit | vb | ssh373 | x vb | ssh377x4 | x vb |
|---|---|---|---|---|---|---|
| seq-read-1 | MiB/s | 560.789 | 460.846 | 0.82 | 479.85 | 0.86 |
| seq-read-4 | MiB/s | 1605.02 | 487.155 | 0.30 | 237.367 | 0.15 |
| rand-read-4k-qd1 | IOPS | 3917.73 | 2766.25 | 0.71 | 2764.34 | 0.71 |
| rand-read-4k-qd32 | IOPS | 22630.8 | 11236 | 0.50 | 11387.9 | 0.50 |

## Detail

| cell | arm | n | rate | min-max | p50 us | p95 us | p99 us | wall s | cpu cli/unit | cpu srv/unit | cpu unit | rss cli MiB | rss srv MiB | rpc/op* | err |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| seq-read-1 | vb | 5 | 560.789 | 547.594-601.645 | 1761.28 | 1892.35 | 2023.42 | 1.71556 | 1.04 | 2.38 | s/GiB | 11.4688 | 8.08594 |  | 0 |
| seq-read-4 | vb | 5 | 1605.02 | 1350.92-1753.42 | 2310.14 | 3391.49 | 4489.22 | 1.17484 | 1 | 2.28 | s/GiB | 13.6992 | 8.15234 |  | 0 |
| rand-read-4k-qd1 | vb | 5 | 3917.73 | 3842.46-4008.02 | 246.784 | 305.152 | 325.632 | 1.87759 | 0.0425 | 0.11 | s/kop | 9.39453 | 8.08594 |  | 0 |
| rand-read-4k-qd32 | vb | 5 | 22630.8 | 22038.6-22857.1 | 1384.45 | 1695.74 | 1875.97 | 1.58311 | 0.03125 | 0.0725 | s/kop | 13.8008 | 8.15625 |  | 0 |
| seq-read-1 | ssh373 | 5 | 460.846 | 420.361-467.153 | 2056.19 | 3063.81 | 3293.18 | 2.02076 | 1.98 | 3.12 | s/GiB | 15.1875 | 12.043 |  | 0 |
| seq-read-4 | ssh373 | 5 | 487.155 | 455.111-503.937 | 7700.48 | 12124.2 | 12648.4 | 1.94697 | 2.12 | 2.92 | s/GiB | 18.1094 | 11.832 |  | 0 |
| rand-read-4k-qd1 | ssh373 | 5 | 2766.25 | 2479.85-2875.63 | 350.208 | 428.032 | 485.376 | 2.30627 | 0.065 | 0.1325 | s/kop | 13.1328 | 11.6016 |  | 0 |
| rand-read-4k-qd32 | ssh373 | 5 | 11236 | 11165.4-12057.3 | 2965.5 | 4751.36 | 5013.5 | 2.2687 | 0.064375 | 0.078125 | s/kop | 13.6328 | 11.7227 |  | 0 |
| seq-read-1 | ssh377x4 | 5 | 479.85 | 435.745-507.937 | 1892.35 | 3129.34 | 3325.95 | 1.9185 | 1.9 | 2.96 | s/GiB | 15.1797 | 11.918 |  | 0 |
| seq-read-4 | ssh377x4 | 5 | 237.367 | 203.175-245.917 | 2539.52 | 3883.01 | 4620.29 | 2.99736 | 2.3 | 4.26 | s/GiB | 49.3555 | 47.1016 |  | 0 |
| rand-read-4k-qd1 | ssh377x4 | 5 | 2764.34 | 2706.36-2803.08 | 350.208 | 428.032 | 489.472 | 2.33917 | 0.065 | 0.135 | s/kop | 13.0938 | 11.6602 |  | 0 |
| rand-read-4k-qd32 | ssh377x4 | 5 | 11387.9 | 11251.8-11931.4 | 2801.66 | 4489.22 | 4947.97 | 2.27074 | 0.0725 | 0.0775 | s/kop | 13.6172 | 11.7266 |  | 0 |

`*` rpc/op comes only from the instrumented --diagnostic round (VBAURFS_METRICS=1, one fresh mount per cell, net of a mount+unmount-only baseline); timing rounds run uninstrumented. Column meanings: tools/scorecard.md.

Cold-cache eviction: 72 trials on xfs; resident pages after POSIX_FADV_DONTNEED: 0 of 5308416.
