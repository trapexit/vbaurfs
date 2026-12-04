| Workload | Unit | Baseline vbaurfs | Direct-response vbaurfs | Best SSHFS arm | Best SSHFS | Direct / SSHFS (x) | Direct / baseline (x) | Observed result |
|---|---|---:|---:|---|---:|---:|---:|---|
| `write-buffered-1m` | MiB/s | 1464.950 | 1593.774 | 3.7.7 | 797.508 | 1.9984 | 1.0879 | above |
| `read-buffered-1m` | MiB/s | 873.720 | 848.033 | 3.7.3 | 770.504 | 1.1006 | 0.9706 | above |
| `read-direct-1m` | MiB/s | 1419.265 | 1386.594 | 3.7.7 x4 | 466.515 | 2.9722 | 0.9770 | above |
| `write-fsync-1m` | MiB/s | 1464.950 | 1477.633 | 3.7.7 | 788.299 | 1.8745 | 1.0087 | above |
| `randread-4k-qd1` | reads/s | 7230.658 | 7942.812 | 3.7.7 | 4547.521 | 1.7466 | 1.0985 | above |
| `randread-4k-qd32` | reads/s | 55248.619 | 65359.477 | 3.7.3 | 39525.692 | 1.6536 | 1.1830 | above |
| `multi-read-1m-x4` | MiB/s | 2873.200 | 2927.731 | 3.7.3 | 1280.601 | 2.2862 | 1.0190 | above |
| `multi-write-1m-x4` | MiB/s | 2830.213 | 2834.612 | 3.7.7 x4 | 2555.832 | 1.1091 | 1.0016 | above |
| `metadata.mkdir` | operations/s | 1459.685 | 1612.037 | 3.7.3 | 1258.578 | 1.2808 | 1.1044 | above |
| `metadata.create_write_close` | operations/s | 1323.182 | 1414.972 | 3.7.3 | 886.914 | 1.5954 | 1.0694 | above |
| `metadata.stat` | operations/s | 5620.732 | 6371.689 | 3.7.3 | 4632.693 | 1.3754 | 1.1336 | above |
| `metadata.open_read_close` | operations/s | 3426.284 | 3763.333 | 3.7.3 | 2038.613 | 1.8460 | 1.0984 | above |
| `metadata.chmod` | operations/s | 4777.765 | 4823.702 | 3.7.3 | 2279.950 | 2.1157 | 1.0096 | above |
| `metadata.rename` | operations/s | 1409.495 | 1519.842 | 3.7.3 | 1370.536 | 1.1089 | 1.0783 | above |
| `metadata.readdir` | operations/s | 688.792 | 745.498 | 3.7.3 | 645.499 | 1.1549 | 1.0823 | above |
| `metadata.unlink` | operations/s | 2179.627 | 2406.077 | 3.7.3 | 2077.145 | 1.1584 | 1.1039 | above |
| `metadata.rmdir` | operations/s | 2670.919 | 3000.743 | 3.7.7 | 2344.095 | 1.2801 | 1.1235 | above |

The SSHFS reference is the strongest of the three default-cache arms per workload. The uncached control compares vb-uncached against ssh377-uncached and is not mixed into that reference. Random-read rates are 4 KiB reads/s, derived from byte rates.

| Uncached workload | Direct-response vb-uncached (operations/s) | ssh377-uncached (operations/s) | Ratio (x) | Observed result |
|---|---:|---:|---:|---|
| `mkdir` | 787.765 | 523.899 | 1.5037 | above |
| `create_write_close` | 572.449 | 354.689 | 1.6139 | above |
| `stat` | 830.752 | 532.413 | 1.5604 | above |
| `open_read_close` | 713.695 | 391.857 | 1.8213 | above |
| `chmod` | 812.561 | 486.588 | 1.6699 | above |
| `rename` | 384.565 | 252.069 | 1.5256 | above |
| `readdir` | 476.749 | 314.609 | 1.5154 | above |
| `unlink` | 692.695 | 473.230 | 1.4638 | above |
| `rmdir` | 923.030 | 597.132 | 1.5458 | above |
