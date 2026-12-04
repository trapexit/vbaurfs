| Pair | Base IOPS | Candidate IOPS | IOPS cand/base | Base mean clat us | Candidate mean clat us | Mean cand/base | Base p95 clat us | Candidate p95 clat us | P95 cand/base |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 59171.598 | 58479.532 | 0.9883 | 533.415 | 542.157 | 1.0164 | 610.304 | 626.688 | 1.0268 |
| 2 | 54644.809 | 57471.264 | 1.0517 | 578.687 | 549.174 | 0.9490 | 774.144 | 626.688 | 0.8095 |
| 3 | 56818.182 | 54945.055 | 0.9670 | 556.008 | 575.924 | 1.0358 | 651.264 | 765.952 | 1.1761 |
| 4 | 56179.775 | 52083.333 | 0.9271 | 563.095 | 608.208 | 1.0801 | 651.264 | 790.528 | 1.2138 |
| 5 | 56179.775 | 55865.922 | 0.9944 | 562.983 | 564.845 | 1.0033 | 643.072 | 675.840 | 1.0510 |

Median paired ratios over five pairs: IOPS 0.9883, mean clat 1.0164, p95 clat 1.0510.
Values below 1.0 favor the candidate for latency; values above 1.0 favor it for IOPS. Ratios compare the two members of each chronological pair. They are not comparisons to unrelated repetitions or to SSHFS.
PASS: ten validated QD32 trials, 10,000 reads and 10,000 completion samples per trial, metrics disabled, one alternating five-pair comparison.
