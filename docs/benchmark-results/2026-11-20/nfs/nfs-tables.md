### Throughput (MiB/s)

| Workload | NFSv3 | NFSv4.1 |
|---|---:|---:|
| `write-buffered-1m` | 191.0 (190.7-191.2) | 155.4 (155.1-162.6) |
| `read-buffered-1m` | 108.3 (105.9-115.5) | 57.4 (57.2-58.2) |
| `read-direct-1m` | 200.1 (104.4-203.8) | 83.5 (80.6-84.3) |
| `write-fsync-1m` | 172.4 (169.5-174.7) | 136.9 (126.2-137.2) |
| `multi-read-1m-x4` | 203.9 (202.1-206.5) | 163.3 (161.2-163.8) |
| `multi-write-1m-x4` | 203.1 (198.8-204.4) | 164.3 (158.2-181.7) |

Median MiB/s; parentheses contain minimum-maximum over three trials.

### Random reads (IOPS)

| Workload | NFSv3 | NFSv4.1 |
|---|---:|---:|
| `randread-4k-qd1` | 483.4 (480.3-485.7) | 130.2 (124.5-130.2) |
| `randread-4k-qd32` | 2150.7 (2065.6-2166.1) | 1456.4 (1426.6-1489.9) |

Median reads/s; parentheses contain minimum-maximum over three trials.

### Metadata (operations/s)

| Workload | NFSv3 | NFSv4.1 |
|---|---:|---:|
| `mkdir` | 367.8 (366.6-382.6) | 130.1 (126.8-130.9) |
| `create_write_close` | 128.6 (126.2-128.8) | 44.8 (44.7-45.1) |
| `stat` | 2325.8 (2219.3-2400.5) | 139.7 (138.9-140.4) |
| `open_read_close` | 328.5 (327.1-329.1) | 69.1 (68.8-69.8) |
| `chmod` | 410.2 (393.6-414.3) | 137.1 (136.6-138.1) |
| `rename` | 374.5 (358.2-374.8) | 136.4 (135.6-136.9) |
| `readdir` | 207.1 (206.7-207.7) | 46.2 (46.1-46.3) |
| `unlink` | 386.5 (385.9-397.6) | 136.8 (136.5-137.1) |
| `rmdir` | 377.7 (368.9-386.8) | 136.9 (135.5-137.5) |

Median operations/s; parentheses contain minimum-maximum over three trials.

