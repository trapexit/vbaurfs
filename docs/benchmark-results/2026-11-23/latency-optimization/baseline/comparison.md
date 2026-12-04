| Workload | vbaurfs rate | Best SSHFS rate | Rate x | vb mean us | SSH mean us | Mean x | vb median p95 us | SSH median p95 us | P95 x | Best arm |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| metadata.chmod (vb-uncached) | 832.309 | 514.971 | 1.616 | 1201.308 | 1941.685 | 1.616 | 1224.361 | 2004.115 | 1.637 | ssh377-uncached |
| metadata.create_write_close (vb-uncached) | 595.557 | 402.649 | 1.479 | 1678.805 | 2483.187 | 1.479 | 1719.751 | 2728.081 | 1.586 | ssh377-uncached |
| metadata.mkdir (vb-uncached) | 823.927 | 586.095 | 1.406 | 1212.192 | 1705.969 | 1.407 | 1252.164 | 1783.783 | 1.425 | ssh377-uncached |
| metadata.open_read_close (vb-uncached) | 734.913 | 407.373 | 1.804 | 1360.018 | 2454.097 | 1.804 | 1403.663 | 2504.115 | 1.784 | ssh377-uncached |
| metadata.readdir (vb-uncached) | 481.941 | 321.920 | 1.497 | 2074.490 | 3106.103 | 1.497 | 2055.446 | 3150.572 | 1.533 | ssh377-uncached |
| metadata.rename (vb-uncached) | 393.691 | 267.545 | 1.471 | 2539.613 | 3737.504 | 1.472 | 2582.158 | 3861.127 | 1.495 | ssh377-uncached |
| metadata.rmdir (vb-uncached) | 945.261 | 624.274 | 1.514 | 1057.708 | 1601.648 | 1.514 | 1081.850 | 1624.579 | 1.502 | ssh377-uncached |
| metadata.stat (vb-uncached) | 863.112 | 560.327 | 1.540 | 1158.216 | 1784.286 | 1.541 | 1187.557 | 1812.069 | 1.526 | ssh377-uncached |
| metadata.unlink (vb-uncached) | 710.790 | 505.176 | 1.407 | 1406.727 | 1979.347 | 1.407 | 1507.695 | 2052.864 | 1.362 | ssh377-uncached |
| randread-4k-qd1 (vb) | 8196.721 | 4149.378 | 1.975 | 120.355 | 239.273 | 1.988 | 127.488 | 272.384 | 2.137 | ssh377x4 |
| randread-4k-qd32 (vb) | 59880.240 | 37735.849 | 1.587 | 528.384 | 817.245 | 1.547 | 610.304 | 1236.992 | 2.027 | ssh377 |
| randwrite-4k-qd1 (vb) | 37383.178 | 26666.667 | 1.402 | 19.244 | 32.731 | 1.701 | 28.288 | 38.656 | 1.367 | ssh377x4 |
| read-direct-128k (vb) | 780.488 | 179.775 | 4.341 | 158.102 | 692.992 | 4.383 | 366.592 | 782.336 | 2.134 | ssh377x4 |
PASS: 240 measured trials, 48 workload arms, five repetitions each; every FIO write trial has 4,000 completed writes and CRC32C verification of the final state of the touched unique blocks.
UNITS: FIO mean_us and p95_us are completion latency (clat_ns), not lat_ns. FIO and metadata latency fields are microseconds, not milliseconds. Metadata rates are ops/s; 4 KiB rates are IOPS; 128 KiB rates are MiB/s.
