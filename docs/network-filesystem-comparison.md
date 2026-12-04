# Network Filesystems: Performance and Linux Filesystem Semantics

Date: 2026-11-20  
Tested vbaurfs source: `74793a5ab8b5bfe48058d56e1b60091579bb1ab4` (`2.0.0`, protocol 12)

For a later protocol-v16 test of a single serial appender, see the
[buffered append experiment](benchmark-results/2026-11-26/buffered-append/README.md).
Its prototype was faster than cached SSHFS on that workload but failed a
same-mount visibility check; its rates do not describe the shipped client.

## Purpose and scope

This document compares vbaurfs with the network and distributed filesystems a Linux
user is most likely to consider. It addresses two different questions:

1. **Does the mount feel like a local filesystem?** This includes ordinary file
   operations, identity and permissions, links, locks, memory mapping, caching,
   coherence, durability, sparse files, and behavior when a connection fails.
2. **How does it perform?** Sequential and parallel I/O, small random reads, and
   metadata-heavy source-tree operations are measured separately. A single
   throughput number cannot describe any of these systems.

The comparison covers NFSv3/v4.x, SMB3 with Samba, SSHFS, CephFS, GlusterFS,
Lustre, BeeGFS, IBM Storage Scale (GPFS), OpenAFS, 9P/VirtFS, WebDAV/davfs2,
OrangeFS, MooseFS, and LizardFS, plus the shared-block GFS2/OCFS2
alternatives. Object-store FUSE adapters and virtiofs are also
included to explain where they fit. Management products and NAS appliances that
serve NFS or SMB are not counted as additional wire protocols.

Feature statements are configuration- and version-sensitive. **Protocol support,
Linux client support, server support, backing-filesystem support, and a project's
production readiness are different properties.** The tables below keep those
properties separate instead of treating every optional capability as automatic.

## Executive assessment

There is no universally fastest or most local-like network filesystem.

| Situation | Usually appropriate choice | Qualification |
|---|---|---|
| A few trusted Linux hosts; throughput research; a purpose-built FUSE protocol | **vbaurfs** | Prototype security and consistency boundaries are fundamental. Use only inside the trust model documented below. |
| Ad hoc encrypted access with an existing SSH server | **SSHFS** | Very easy to deploy. Current SSHFS supports multiple connections, but it still lacks general ACL, xattr, and server-enforced lock support. |
| A managed Unix/Linux multi-client environment | **NFSv4.1 or v4.2** | Mature kernel integration and a broad operational ecosystem. ACL/xattr features and security require deliberate configuration. |
| Windows, macOS, Samba, NAS, and Linux interoperability | **SMB3 / Samba** | Check Unix Extensions, locking, identity, case, and symlink behavior rather than assuming POSIX equivalence. |
| Self-hosted replicated or erasure-coded general-purpose storage | **CephFS** | Operationally a storage platform, not a lightweight two-host file-sharing command. |
| Large HPC parallel I/O | **Lustre, BeeGFS, or Storage Scale** | Designed for managed clusters and specialized workloads; a two-node desktop benchmark is not representative. |
| Globally distributed, mostly read-oriented file access | **OpenAFS** | Location/Administrative model and caching semantics differ substantially from a simple local directory export. |
| Objects, immutable blobs, or extremely large flat namespaces | **An object API** | `s3fs`-class FUSE adapters can help simple tools, but they do not turn object stores into coherent POSIX filesystems. |

The controlled measurements below support the performance comparison between
vbaurfs and SSHFS. The real-NFS and `smbclient` sections are separate evidence
classes, not drops in the same ranking table.

## What "feels local" requires

A mount can return normal-looking files and still behave unlike local storage.
The important boundaries are:

- **Data path:** read/write sizes, readahead, writeback, direct I/O, sparse
  allocation, `copy_file_range`, `mmap`, and executable loading.
- **Namespace:** atomic overwrite rename, exchange/no-replace variants, open-file
  unlink behavior, hard-link identity, symbolic-link handling, and inode identity.
- **Metadata:** uid/gid and mode mapping, timestamps, POSIX or native ACLs,
  extended attributes, `statx`, quotas, and special files.
- **Concurrency:** `flock`, POSIX record locks, OFD ownership behavior, mandatory
  locking interactions, leases/oplocks/delegations, and lock recovery.
- **Coherence:** whether another client can see a write immediately, when a cached
  attribute expires, and whether a server can recall cached data.
- **Durability:** what a successful buffered write, `close`, `fsync`, directory
  `fsync`, and server-side stable-storage acknowledgement actually mean.
- **Failure behavior:** reconnect versus transparent state recovery, handle and
  lock survival, retry policy, timeouts, and application-visible errors.
- **Operations:** deployment privilege, authentication, encryption, identity
  synchronization, snapshots, replication, failover, scaling, and observability.

Local filesystems also have important differences from one another. For example,
a local XFS mount does not provide cluster-wide coherent `mmap`, and an NFS server
export inherits limitations from its backing filesystem. "Local-like" therefore
means compatibility with normal Linux application expectations, not identical
behavior under every concurrent failure.

## vbaurfs's non-negotiable comparison boundary

At this revision, vbaurfs deliberately remains a trusted-host prototype:

- Transport is **plain TCP** with a shared cleartext connection token, not an
  encrypted or per-user authenticated session.
- The server performs operations with its own operating-system privileges inside
  one `openat2`-confined export. A token holder is not an independently confined
  user identity; client-side `default_permissions` is not a server authorization
  boundary.
- There is no cluster failover, replication, snapshot administration, quota
  administration, or cluster cache-coherence protocol.
- Time-limited attribute/entry caches are primary. Another mount can see stale
  metadata until those caches expire. The optional client metadata L2 cache is
  disabled by default.
- Locks are forwarded and cross-client enforced, but the implementation has no
  `EDEADLK` detection, has a four-waiter cap, and does not recreate locks after a
  server restart.
- POSIX ACLs and privileged `security.*`/`trusted.*` xattrs do not round-trip.
  `O_TMPFILE` is unsupported; setuid/setgid and device-node creation are
  intentionally restricted.
- The default mode does not promise POSIX-exact behavior. Readers must consult
  [`posix.md`](posix.md) and [`README.md`](../README.md#known-limitations-see-docsposixmd-for-the-full-ledger)
  for the complete implementation ledger.

These are product-fit facts, not benchmark penalties. A fast result does not make
vbaurfs a drop-in replacement for NFS, Samba, CephFS, or Storage Scale.

## Evidence classes and fairness rules

The comparison uses four evidence classes:

| Class | Systems | What may be compared |
|---|---|---|
| **A: controlled mounted-filesystem test** | vbaurfs, SSHFS 3.7.3, SSHFS 3.7.7, client-local tmpfs | Same client, server, network, exported tmpfs files, benchmark binaries, workload order, and data generation. |
| **B: production-mount observations** | Enterprise NFSv3 and NFSv4.1 | Real kernel-client behavior on the lab client. Different servers, routes, security, backends, and mount options preclude protocol-version rankings or direct ratios against class A. |
| **C: protocol-client observations** | Rootless Samba with `smbclient` | SMB transfer behavior only. Not a `cifs.ko` mount and not a POSIX metadata benchmark. |
| **D: sourced feature analysis** | All other systems in scope | Capabilities and intended deployment models. No cross-study performance numbers. |

No benchmark from one class is inserted into another class's table. No third-party
throughput figures are used to compare unlike clusters or storage devices.

## Class A test environment

| Component | Configuration |
|---|---|
| Server | `iml39.nyp-lab.ms.com`, `10.253.3.139`, Linux `5.14.0-687.10.1.el9_8.x86_64` |
| Client | `iml310.nyp-lab.ms.com`, Linux `5.14.0-611.54.1.el9_7.x86_64` |
| Network | 25 GbE host interfaces; three ICMP samples were 0.079, 0.084, and 0.775 ms |
| Export | Server-local `/dev/shm` tmpfs; client baseline also uses client-local tmpfs |
| vbaurfs | Commit `74793a5`, version 2.0.0, protocol 12; no non-default mount tuning in the default arm |
| SSHFS distribution arm | EPEL `fuse-sshfs-3.7.3-1.el9.x86_64`, FUSE 3.10.2 |
| SSHFS current arms | Upstream SSHFS 3.7.7, source archive SHA-256 `893013ce6cdbf6f9fa790c9a4ca2b07eea95139f965f5c14f06b458cbe17f00d`, FUSE 3.10.2 |
| Benchmark engine | FIO 3.35 plus `tools/networkfs-metadata.py` |
| Measured repetitions | Five per arm, with arm order reversed every other repetition |
| Linkage note | vbaurfs used `LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread'` because the lab lacks the expected static `libatomic.a`; source is identical on both hosts |

The SSHFS arms use `BatchMode=yes`, `default_permissions`, and `idmap=user`.
The `ssh377x4` arm additionally uses `max_conns=4`; the other SSHFS arms use one
connection by default. The metadata-only cache-disabled arms use:

- vbaurfs: `--attr-timeout 0 --entry-timeout 0 --readdir-cache false
  --metadata-cache-timeout 0`
- SSHFS: `dir_cache=no,dcache_timeout=0,entry_timeout=0,attr_timeout=0,negative_timeout=0`

The export is memory-backed. Consequently:

- reads exercise server-memory, protocol, FUSE, and network paths, not disk media;
- server-dirty-page costs can persist beyond a timed workload;
- `fsync` means the protocol's remote flush path on tmpfs, not a comparison of
  NVMe, RAID, filer, or cloud durability;
- these are near-LAN results, not WAN latency or loss results.

## Class A workload definitions

For the Class A tables in this section, throughput and IOPS use **external
nanosecond wall time** and FIO's verified byte/IO counts. This intentionally
includes FIO process setup, file open/close, and the final `fsync` where
requested; it does not silently use FIO's internal bandwidth field for a
durability-sensitive workload. Later studies below use the metric definitions
stated in their own sections.

| Workload | Paid work per repetition |
|---|---|
| `write-buffered-1m` | One 2 GiB file, 1 MiB buffered writes, close without a final explicit `fsync` |
| `read-buffered-1m` | One 2 GiB sequential buffered read, 1 MiB blocks; a distinct source file per repetition keeps the client cache cold |
| `read-direct-1m` | One 2 GiB sequential read, 1 MiB blocks with `O_DIRECT` |
| `write-fsync-1m` | One 1 GiB file, 1 MiB buffered writes, followed by one explicit final `fsync` |
| `randread-4k-qd1` | 10,000 deterministic 4 KiB random reads from a 2 GiB source, synchronous/QD1, `O_DIRECT` |
| `randread-4k-qd32` | 10,000 deterministic 4 KiB random reads from the same source, Linux AIO/QD32, `O_DIRECT` |
| `multi-read-1m-x4` | Four independent file descriptors, each reading a distinct 512 MiB region in parallel; 2 GiB total, `O_DIRECT` |
| `multi-write-1m-x4` | Four independent 512 MiB write files in parallel; 2 GiB total |

The metadata benchmark creates 40 directories and 2,000 files per run. It measures
`mkdir`, `create_write_close` with a verified 32-byte payload, `stat`,
`open_read_close`, `chmod`, `rename`, `readdir`, `unlink`, and `rmdir` in one
process. It does not launch a process per file, and the aggregate `readdir`
entry count is checked against directories plus files. Source content is validated
for every file in every run. The count does not prove per-directory name-set
identity. Reported create/open rates are named operation sequences, not isolated
syscalls: each includes the open/create, data operation, and close. This read-back
verification applies to the metadata tool's 32-byte payloads. For the large FIO
sources, validation is source size, job count, I/O count, exact transferred bytes,
and `error == 0`; FIO does not read back and compare every sequential-write byte
in this battery.

Warm-ups are excluded. Five repetitions per arm are retained, with medians and the
observed minimum-maximum range. Overlapping or close ranges mean that an ordering
is inconclusive; they are not resolved by adding unwarranted significant digits.

## What this study does not establish

- Physical-disk, object-storage, or cloud-filesystem throughput.
- WAN performance, packet-loss recovery, or Internet security.
- A fair performance ranking among NFSv3, NFSv4.1, SMB3/Samba, CephFS, Lustre,
  BeeGFS, and Storage Scale. Those tests need their production client and server
  stacks and appropriately sized clusters.
- Failure-free transparent failover. Reconnect tests, lock recovery, and stateful
  failover require a different experiment.
- Whole-workload productivity for every compiler, database, or small-file tree.
  The included workloads are reproducible proxies, not universal substitutes for
  measuring a target application.

## Class A controlled mounted-filesystem results

These tables preserve the original study. A later [source-bound private
follow-up](benchmark-results/2026-11-21/followup.md) documents a separate
17-workload comparison and a receipt-validated FAllocate counterfactual without
replacing the results below.

A subsequent [source-bound, tmpfs-backed direct-response
validation](benchmark-results/2026-11-21/direct-response/tmpfs-validation/README.md)
also remains a separate study. With fresh, independent tmpfs roots on iml310
(client/local control) and iml39 (server/export), its candidate exceeded the
maximum cached-SSHFS median among all three arms in both full legs for all 17
metrics, and exceeded the stronger ssh377-uncached median across those legs in
all nine uncached metadata phases. The baseline vbaurfs also exceeded the same
cached SSHFS references in all 17 metrics, so this does not isolate a
direct-response-only cause. The candidate had lower medians than its own
baseline in buffered and direct 1 MiB reads. Five measured repetitions per
workload are preserved. The complete [original acceptance
table](benchmark-results/2026-11-21/direct-response/tmpfs-validation/analysis/comparison.md)
uses the strongest default-cache SSHFS arm from the baseline leg; the bundled
verifier separately derives the stronger both-leg comparisons described here.
This does not establish 17/17 on the earlier shared-NFS backend, universal
performance superiority, or stronger filesystem semantics.

The separate [four-pair QD32 attribution
study](benchmark-results/2026-11-21/direct-response/qd32-attribution/README.md)
records 80,000 reads on the original shared-root backend. It documents large
backend-pread variability and explicit timestamp-derived execution order. It
is a limited read-attribution experiment, not an all-metric rank or proof of a
universal direct-response speedup.

The following are medians over five measured repetitions; parentheses are the
observed minimum-maximum. Warm-ups are excluded. The validator required 200 FIO
trials (five arms times eight workloads times five repetitions) and 315 metadata
phase rows, with exact requested byte and I/O counts, expected job counts, and
`error == 0`. This is a comparison of these mounts on this network, not a promise
about a differently configured client or server.

### Sequential and parallel throughput (MiB/s)

| Workload | local tmpfs | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 |
|---|---:|---:|---:|---:|---:|
| `write-buffered-1m` | 1343.2 (1244.6-1384.3) | 174.2 (170.6-179.7) | 518.6 (486.4-540.9) | 527.7 (497.6-539.9) | 575.5 (536.1-579.8) |
| `read-buffered-1m` | 1782.5 (1593.3-1924.0) | 402.4 (376.7-409.2) | 541.9 (509.0-560.3) | 510.5 (502.7-621.8) | 552.2 (543.6-579.9) |
| `read-direct-1m` | 1825.4 (1771.4-1831.4) | 941.8 (910.1-1112.8) | 371.5 (347.5-398.5) | 389.8 (368.8-405.3) | 379.0 (367.1-387.9) |
| `write-fsync-1m` | 839.7 (816.8-853.4) | 156.0 (155.2-174.2) | 413.0 (402.6-432.8) | 441.6 (412.2-448.0) | 466.4 (372.3-478.5) |
| `multi-read-1m-x4` | 2151.5 (2088.5-2310.8) | 1281.7 (1265.1-1294.9) | 735.8 (715.2-810.9) | 828.6 (726.6-840.3) | 762.2 (749.3-783.9) |
| `multi-write-1m-x4` | 1817.5 (1716.0-1884.5) | 307.0 (294.6-313.9) | 676.8 (600.3-683.3) | 692.5 (626.1-737.2) | 1142.2 (1061.0-1168.5) |

### Random reads, reads/s

| Workload | local tmpfs | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 |
|---|---:|---:|---:|---:|---:|
| `randread-4k-qd1` | 11748.0 (11466.9-11997.9) | 4755.7 (4350.7-5329.5) | 3048.9 (2830.1-3207.8) | 3160.0 (3126.4-3404.6) | 3280.5 (3248.3-3325.9) |
| `randread-4k-qd32` | 11514.1 (11085.7-12130.8) | 5399.4 (5313.6-5925.1) | 8795.6 (8508.5-9233.4) | 9072.0 (8707.4-9727.2) | 8989.2 (8823.5-9061.1) |

### Metadata operation sequences, operations/s

These are complete named sequences, not isolated syscalls. The uncached columns
use only the metadata-timeout/directory-cache options in the methodology; they do
not flush the client page cache or change protocol security.

| Phase | local tmpfs | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | vbaurfs uncached | SSHFS 3.7.7 uncached |
|---|---:|---:|---:|---:|---:|---:|---:|
| `mkdir` | 91097.7 | 1543.4 | 1217.6 | 1231.7 | 1148.4 | 712.3 | 524.3 |
| `create_write_close` | 38893.2 | 918.8 | 876.9 | 888.3 | 884.1 | 469.0 | 351.9 |
| `stat` | 476599.0 | 5771.4 | 4509.8 | 4488.2 | 4512.0 | 799.7 | 524.9 |
| `open_read_close` | 279579.6 | 1611.6 | 2026.6 | 2021.5 | 1962.9 | 566.0 | 379.5 |
| `chmod` | 88022.0 | 1934.6 | 2314.6 | 2299.9 | 2386.4 | 691.4 | 471.3 |
| `rename` | 45375.1 | 1296.1 | 1381.4 | 1399.7 | 1447.4 | 360.2 | 246.7 |
| `readdir` | 57220.0 | 587.8 | 627.7 | 632.9 | 602.4 | 423.1 | 307.8 |
| `unlink` | 79215.6 | 2498.6 | 2079.8 | 2122.0 | 2147.2 | 610.3 | 466.1 |
| `rmdir` | 91588.1 | 2856.0 | 2182.9 | 2241.6 | 2293.1 | 860.7 | 586.9 |

The exact per-repetition medians, ranges, latencies, and raw receipts are in
[`controlled/tables.md`](benchmark-results/2026-11-20/controlled/tables.md),
[`controlled/trial-results.csv`](benchmark-results/2026-11-20/controlled/trial-results.csv),
and [`controlled/receipts/`](benchmark-results/2026-11-20/controlled/receipts/).

### What these numbers actually say

- **Sequential writes are currently a weakness for vbaurfs here.** Against
  single-connection SSHFS 3.7.7, its medians are 0.330x for buffered writes and
  0.353x for one-final-fsync writes; four-job writes are 0.443x. This battery does
  not isolate whether protocol scheduling, the write RPC, FUSE writeback, or
  another part of the implementation causes the gap, so it must not be turned
  into an invented cause or an encryption-overhead claim.
- **Direct and parallel reads favor vbaurfs.** Single direct reads are 2.416x
  single-connection SSHFS 3.7.7, and four-job reads are 1.547x. Buffered reads
  favor SSHFS instead (vbaurfs is 0.788x). The `max_conns=4` arm changes the
  profile: its parallel-write median is 1.649x the single-connection 3.7.7 arm,
  while its four-job read is not better in this run.
- **QD1 and QD32 tell different stories.** vbaurfs leads the QD1 median by 1.505x
  against 3.7.7, but at QD32 it reaches 0.595x of that SSHFS arm. System-version
  medians for single-connection 3.7.3 and 3.7.7 are generally close; this study
  does not establish an inherent version-level speedup.
- **Uncached metadata is a strength in this configuration.** The vbaurfs
  uncached median exceeds the SSHFS 3.7.7 uncached median in every one of the
  nine phases, by 1.309x-1.524x. Default-cache metadata is more mixed: cached
  `stat` favors vbaurfs, for example, while several other phases favor SSHFS.
  This latency comparison says nothing stronger than the cache policies actually
  selected; neither column proves cross-client write coherence.
- **Local is not merely a faster column in this battery.** These measurements do
  not support describing vbaurfs as matching local tmpfs behavior. Its opportunity
  is to combine the metadata/direct-read strengths with stronger writes and QD
  scaling while preserving the required filesystem semantics.

Raw medians cannot explain the causes by themselves. Reproducing or extending the
study requires the preserved runner, exact flags, source/build provenance, and
per-trial receipts; a second study with modified paths or time-based cache would
be a different experiment.

## Class B: kernel NFS production-mount observations

These are genuine mounted Linux NFS clients on `iml310`, not a protocol CLI.
They are **not** a controlled comparison of NFS protocol versions. The v3 export
is `10.100.65.212:/sc21162/s107528/musumeci`; the v4.1 export is
`10.159.85.154:/sc34972/s185073`. Different servers, backends, and admin policies
apply.

| Property | NFSv3 observation | NFSv4.1 observation |
|---|---|---|
| Security | `sec=sys` | `sec=krb5` |
| Transport/options | TCP, `hard`, `local_lock=none`, `rsize=wsize=65536` | Same mount-size and wait options, negotiated through NFSv4.1 |
| Source preparation | Four 512 MiB files created on the dev client and accepted by the lab client's size guard | Same-size files created separately and verified on the lab client after discovering the dev path was not a shared view |
| Cache qualification | Existing client cache was not flushed; distinct source names are used per buffered repetition | Source writes on the measurement client make its cache history different; no cold-server-cache claim |

Each arm used three repetitions: 512 MiB buffered writes/reads/direct reads,
256 MiB with one final flush, four parallel 128 MiB reads/writes, 2,000 random
4 KiB reads at QD1 and QD32, and nine metadata phases with 500 files and 20
directories. Warm-ups are excluded. The only final rows used are those with
exact expected byte/IO/job counts and successful metadata payload validation.

**Do not infer NFSv3 > NFSv4.1, the cost of Kerberos, or a fair kernel-NFS versus
FUSE comparison from the columns.** No factorial experiment isolated server,
media, route, delegation, cache, or security effects. These numbers describe the
available deployments, not universal protocol properties.

### NFS observation tables

Throughput in MiB/s, median (minimum-maximum):

| Workload | NFSv3 | NFSv4.1 |
|---|---:|---:|
| `write-buffered-1m` | 191.0 (190.7-191.2) | 155.4 (155.1-162.6) |
| `read-buffered-1m` | 108.3 (105.9-115.5) | 57.4 (57.2-58.2) |
| `read-direct-1m` | 200.1 (104.4-203.8) | 83.5 (80.6-84.3) |
| `write-fsync-1m` | 172.4 (169.5-174.7) | 136.9 (126.2-137.2) |
| `multi-read-1m-x4` | 203.9 (202.1-206.5) | 163.3 (161.2-163.8) |
| `multi-write-1m-x4` | 203.1 (198.8-204.4) | 164.3 (158.2-181.7) |

Random reads in reads/s, median (minimum-maximum):

| Workload | NFSv3 | NFSv4.1 |
|---|---:|---:|
| `randread-4k-qd1` | 483.4 (480.3-485.7) | 130.2 (124.5-130.2) |
| `randread-4k-qd32` | 2150.7 (2065.6-2166.1) | 1456.4 (1426.6-1489.9) |

Metadata operation sequences in operations/s, median (minimum-maximum):

| Phase | NFSv3 | NFSv4.1 |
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

The much more uniform v4.1 metadata rates are an observed deployment-latency
signature, not an explanation of a protocol mechanism. The v3 `stat` result also
shows the value of client attribute caching under this workload; it is not a cold
lookup benchmark. Raw rows, mount evidence, setup logs, and full ranges are
preserved in [`nfs/`](benchmark-results/2026-11-20/nfs/), particularly
[`nfs/nfs-trial-results.csv`](benchmark-results/2026-11-20/nfs/nfs-trial-results.csv),
[`nfs/nfs-mount-evidence.txt`](benchmark-results/2026-11-20/nfs/nfs-mount-evidence.txt), and
[`nfs/nfs-source-guard-failed.log`](benchmark-results/2026-11-20/nfs/nfs-source-guard-failed.log).
The latter is a pre-measurement source-path failure, not an omitted experimental
result.

## Class C: Samba `smbclient` protocol transfers

A private authenticated Samba 4.23.5 server/client pair used the same two lab hosts
and 25 GbE network. The server listened only on `10.253.3.139:29438`; its export
and client staging were tmpfs. This was **not** a mounted `cifs.ko` test: that
kernel client was unavailable on the benchmark hosts.

The negotiated dialect was SMB 3.1.1 and authentication used NTLMv2. The baseline
share required signing and disabled encryption. The encrypted share required
encryption; explicit client log proof recorded encrypted SMB2 messages. The exact
negotiated cipher identifier was not captured, so no cipher model is claimed.

| Security arm | Direction | Measured runs (MiB/s) | Median | Range |
|---|---|---:|---:|---:|
| Signed, not encrypted | PUT, 1 GiB | 878.333, 871.572, 886.603 | **878.333** | 871.572-886.603 |
| Signed, not encrypted | GET, 1 GiB | 669.419, 682.681, 642.356 | **669.419** | 642.356-682.681 |
| Encrypted | PUT, 1 GiB | 659.244, 652.593, 795.024 | **659.244** | 652.593-795.024 |
| Encrypted | GET, 1 GiB | 749.998, 716.529, 685.578 | **716.529** | 685.578-749.998 |

All 12 measured transfers, plus all four warmups, returned success and matched the
exact byte count and source SHA-256. The common deterministic 1 GiB source had
SHA-256 `004981538d734e154a81c430f8fa8363fe48aa01cf865728b9fda20789bb559b`.
One PUT and one GET warmup per arm are excluded from the medians.

Timing uses `time.monotonic()` around each fresh `smbclient` process. It includes
process/library startup, authentication, protocol negotiation, the transfer,
disconnect, and client tmpfs staging. It excludes later hash verification. This is
therefore closest to **whole CLI transfer cost**, not FIO-mounted write/read cost,
POSIX operations per second, or a saturation benchmark. The server's
`log level = 3 smb2:5 auth:5` diagnostic logging was active and is part of the
measured configuration.

Do not infer a universal encryption overhead from these four medians: the measured
`PUT` medians fall while `GET` rises, the encrypted-PUT range is wide, and there
are only three single-stream repetitions. The rows demonstrate achieved results
under this exact harness, not a controlled signing/encryption A/B law.

Raw receipts are preserved in
[`benchmark-results/2026-11-20/samba-throughput.jsonl`](benchmark-results/2026-11-20/samba-throughput.jsonl),
[`samba-smoke.jsonl`](benchmark-results/2026-11-20/samba-smoke.jsonl), and
[`samba-protocol-evidence.txt`](benchmark-results/2026-11-20/samba-protocol-evidence.txt).
The setup notes in
[`samba-setup-and-limitations.txt`](benchmark-results/2026-11-20/samba-setup-and-limitations.txt)
also document packaging issues specific to the private rootless fixture; those
should not be confused with normal administered Samba installation requirements.
The retained archive is not a standalone reproducer of this Samba fixture; see
the evidence index's [archive-retention scope](benchmark-results/2026-11-20/README.md#archive-retention-scope).

## Raw TCP baseline

This is a synthetic transport reference, not a filesystem workload. Matching
`tools/tcp-throughput.cpp` source (one SHA-256 across both hosts) was built into
host-specific `build/tcp-throughput` executables and run with 1 MiB chunks on the
same two hosts with one persistent server listener. Exact per-host binary hashes
are preserved with the receipts. Each direction has one unmeasured
256 MiB warm-up and five measured 4 GiB transfers, with upload/download order
alternated. Byte count, monotonic elapsed time, CSV output, and host load are
retained per transfer.

The client clock starts **after** sending the 16-byte transfer header. Upload
ends after the server's byte-count acknowledgement; download ends after all
requested bytes are read. Initial connection establishment and process startup
are outside that interval. The payload is a fixed in-memory buffer, and this
utility checks transfer length/acknowledgement rather than semantic file content.

```sh
# Server host, on a private checked-free endpoint.
build/tcp-throughput --server --listen "$TCP_ENDPOINT"

# Client host; run once per mode/repetition and preserve each CSV independently.
build/tcp-throughput --client --connect "$TCP_ENDPOINT" \
  --mode upload --mib 4096
build/tcp-throughput --client --connect "$TCP_ENDPOINT" \
  --mode download --mib 4096
```

Measured single-stream results, shown as median (minimum-maximum) over five
4 GiB transfers, were:

| Direction | MiB/s |
|---|---:|
| Upload (client to server) | 2793.2 (2677.7-2803.2) |
| Download (server to client) | 2751.1 (2717.7-2802.9) |

This is approximately the 25 GbE link-rate region after unit conversion, not a
promise that every mount can reach it or that every multi-connection stream has
the same ceiling. The overlapping ranges and small samples do not support an
upload-versus-download winner. Exact 12-transfer CSVs, warm-up exclusion,
per-host binary hashes, matching source hash, and invocation records are in
[`tcp/trials.csv`](benchmark-results/2026-11-20/tcp/trials.csv),
[`tcp/summary.json`](benchmark-results/2026-11-20/tcp/summary.json), and
[`tcp/tcp-preflight.txt`](benchmark-results/2026-11-20/tcp/tcp-preflight.txt).

## Protocol capabilities that change the comparison

### NFSv3 versus NFSv4.x

| Capability | NFSv3 | NFSv4.0 | NFSv4.1 | NFSv4.2 |
|---|---|---|---|---|
| Ordinary files, directories, links, read/write | Yes | Yes | Yes | Yes |
| Wire lock design | Separate NLM/NSM sideband | Integrated lock/open state and lease | Integrated; mandatory sessions | Integrated, as 4.1 |
| Recallable client caching | No integrated delegation | File delegations | File delegations; optional directory delegations | As 4.1 |
| ACL model | Proprietary NFSACL sideband, not core NFSv3 | NFSv4 ACLs | NFSv4 ACLs | NFSv4 ACLs |
| Generic user xattrs | No standardized protocol | No | No | Optional RFC 8276 operations |
| Sparse allocation/data-hole discovery | Backend-dependent positioned writes only | No standardized operations | No standardized operations | Optional `SEEK`, `ALLOCATE`, `DEALLOCATE` |
| Server-side copy/clone | No core operation | No core operation | No core operation | Optional `COPY` and `CLONE`; not snapshots |
| Parallel/high-count data paths | Multiple RPC services; no pNFS | Migration/replication mechanisms | Optional pNFS and session trunking | As 4.1, with additional operations |
| Callback path | NLM/NSM and mount services use additional RPCs | Server callback reachability can matter | Backchannel uses the client-established session | As 4.1 |

Sources: [RFC 1813 (NFSv3)](https://www.rfc-editor.org/rfc/rfc1813.html),
[RFC 7530 (NFSv4.0)](https://www.rfc-editor.org/rfc/rfc7530.html),
[RFC 8881 (NFSv4.1)](https://www.rfc-editor.org/rfc/rfc8881.html),
[RFC 7862 (NFSv4.2)](https://www.rfc-editor.org/rfc/rfc7862.html), and
[RFC 8276 (NFSv4.2 xattrs)](https://www.rfc-editor.org/rfc/rfc8276.html).

On Linux, `AUTH_SYS` still trusts client-supplied numeric IDs and needs a trusted
network. Kerberos `krb5`, integrity `krb5i`, and privacy `krb5p` are deliberate
choices; encryption is not automatic. Current Linux also documents optional
RPC-with-TLS settings. NFSv4 ACLs are not identical to POSIX ACLs, and translation
is environment- and server-dependent. `nconnect` adds connections, not alternate
servers. `fsc`, delegations, `actimeo`, `nocto`, and `noac` materially alter the
performance/consistency tradeoff, so benchmark results must quote mount options.
The authoritative operational reference is the Linux
[`nfs(5)` manual](https://man7.org/linux/man-pages/man5/nfs.5.html); server exports
are covered by [`exports(5)`](https://man7.org/linux/man-pages/man5/exports.5.html).

NFS gives Linux a mature kernel-client path, real byte-range locking, and a broad
deployment ecosystem. It does not provide shared-memory coherence, transparent
HA merely because a session reconnects, or a generic snapshot interface. NLM/NSM
lock recovery in NFSv3 is not server failover; NFSv4 sessions and pNFS are not by
themselves HA either.

### SMB3 and Samba

SMB3 is not one universal POSIX dialect. Linux `cifs.ko` can expose normal VFS
operations, but POSIX ownership, mode, path, and symlink behavior depends on
SMB3.1.1 Unix Extensions or dialect/server-specific encodings. Without Unix
ownership, mount options such as `uid=`, `gid=`, `file_mode=`, and `dir_mode=`
control the presentation. Windows share-open/delete semantics can differ from
normal Linux expectations. See the
[`mount.cifs(8)` manual](https://man7.org/linux/man-pages/man8/mount.cifs.8.html)
and Microsoft's [SMB2 protocol specification](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-smb2/5606ad47-5ee0-437a-817f-70c401052477).

The significant feature boundaries are:

- **ACLs:** POSIX ACL handling and native NT security descriptors are different
  models. `cifsacl` exposes the latter and requires SID/identity mapping; Samba can
  map POSIX ACLs or preserve NT ACLs using its VFS modules. Mode synthesis is not
  a lossless NT-ACL representation.
- **Caching:** modern cifs defaults to `cache=strict`, using a held oplock/lease
  to decide when cached file data is trustworthy. `cache=none` bypasses normal
  data caching; `cache=loose` can return stale data and is unsafe for many
  concurrent writers. `nolease` and `actimeo` change other parts of the policy.
- **Leases and locks:** SMB2 leases are recallable and support aggressive client
  caching. Native SMB byte-range locks, POSIX locks, local-only options, and
  mandatory-style semantics must not be conflated. `nobrl` can suppress remote
  requests and therefore remote exclusion.
- **Security:** Kerberos/NTLM authentication, SMB signing, and SMB encryption are
  negotiable policies. `seal` requests encryption; selecting SMB3 alone does not
  prove that traffic is encrypted. SMB3.1.1 supports negotiated cipher suites.
- **Scale and recovery:** multichannel can use several authenticated transport
  connections; it is not failover. Durable/resilient handles, persistent handles,
  and clustered Samba have additional configuration and interoperability limits.
  Clustered Samba uses CTDB, not an automatic property of `smbd`.
- **Snapshots and copy offload:** these depend on server and backend integration.
  Samba `vfs_shadow_copy2` exposes backend snapshots as previous versions; this is
  not the same as every Samba server creating snapshots automatically.

Samba's operational defaults and feature preconditions are documented in
[`smb.conf(5)`](https://www.samba.org/samba/docs/current/man-html/smb.conf.5.html),
[`smbd(8)`](https://www.samba.org/samba/docs/current/man-html/smbd.8.html), and
[`vfs_shadow_copy2(8)`](https://www.samba.org/samba/docs/current/man-html/vfs_shadow_copy2.8.html).

For Linux-only workloads, SMB gives interoperability rather than automatically the
cleanest POSIX model. For mixed Windows/macOS/Linux estates, native ACL and client
support often make it the right choice even where another Unix protocol looks
simpler.

### SSHFS and the OpenSSH SFTP boundary

SSHFS sends filesystem operations over SFTP inside SSH. OpenSSH implements SFTP
revision 3 plus extensions; a generic SFTPv3 server must not be assumed to support
every operation that OpenSSH provides.

| Operation or property | Generic SFTPv3 | OpenSSH extension | Current SSHFS implication |
|---|---|---|---|
| Basic file/directory data and attributes | Yes | Not needed | Available |
| Atomic overwrite rename | Not guaranteed | `posix-rename@openssh.com` | Used when advertised; `workaround=rename` deletes then renames and is not atomic |
| Hard-link creation | Not in base revision | `hardlink@openssh.com` | Creation works with the extension, but SSHFS presents links as separate inode identities with `st_nlink=1` |
| Remote `fsync` | Not in base revision | `fsync@openssh.com` | Requires server advertisement; `sshfs_sync` alone means synchronous remote writes, not a stable-storage contract |
| Filesystem capacity | Not in base revision | `statvfs@openssh.com` | Used when advertised |
| General user xattrs or ACL administration | No general operation | No general OpenSSH facility | Not exposed through current SSHFS |
| Cross-client byte-range locks | No lock protocol | No lock extension | No server-enforced `fcntl`/`flock` exclusion |
| Server-recallable file leases | No | No | Client cache timeout/invalidation policy is local |

Sources: the [SSHFS manual and caveats](https://github.com/libfuse/sshfs/blob/sshfs-3.7.7/sshfs.rst),
[OpenSSH protocol notes](https://github.com/openssh/openssh-portable/blob/master/PROTOCOL),
[SFTPv3 draft](https://www.openssh.com/txt/draft-ietf-secsh-filexfer-02.txt), and
[`sftp-server(8)`](https://man.openbsd.org/sftp-server.8).

SSH provides strong, familiar authentication and encrypted transport. Ordinary
server-side permissions still constrain the SSH account; by default SSHFS itself
ignores local permission checks, while `default_permissions` enables client-side
DAC checks and `allow_other` controls local multi-user access. `idmap=none`,
`idmap=user`, and file-based maps solve different identity problems.

The current 3.7.7 implementation includes a directory cache, configurable cache
timeouts, optional `direct_io`, `sshfs_sync`, reconnect support, symlink
containment, and `max_conns=N`. Multiple connections improve parallelism; they do
not create coherent cache invalidation or failover. `reconnect` re-establishes a
session, but files opened before interruption must be reopened. The local mount's
apparent success after a network interruption is therefore not evidence of
preserved application state.

### The four direct rivals at a glance

| Property | vbaurfs | SSHFS | NFSv4.x | SMB3 / Samba |
|---|---|---|---|---|
| Usual Linux access path | Custom FUSE client | FUSE + SSH/SFTP | Kernel NFS client | Kernel cifs client |
| Normal server | One custom process per export | Existing SSH service | Kernel nfsd plus supporting services | Samba userspace daemon, often with ID/cluster services |
| Encryption | No | Yes, SSH | Optional Kerberos privacy or TLS configuration | Optional SMB encryption; signing separately configurable |
| Per-user authentication | No; shared connection token | SSH account authentication | Kerberos available; AUTH_SYS is not strong user authentication | Kerberos or NTLM-family mechanisms |
| Client cache invalidation | Local timeout/mutation logic; no server recall | Local cache policy; no server recall | Change attributes and optional delegations | Oplocks/SMB2 leases with recall |
| Cross-client advisory locking | Forwarded, with documented limits | Not server-enforced | Integrated NFSv4 state | SMB and Unix/POSIX forms; dialect/mount dependent |
| Generic user xattrs | `user.*` only | No | NFSv4.2 optional, client/server dependent | Server mapping dependent |
| ACL model | No usable round-trip in this revision | No general ACL interface | NFSv4 ACLs; translation is environment-dependent | Native NT security descriptors plus optional POSIX mapping |
| HA/replication | None | None; reconnect is not HA | External/vendors/cluster design; pNFS is not HA | CTDB/server design; multichannel is not HA |
| Ideal fit | Trusted high-throughput experiments and ad hoc Linux sharing | Simple encrypted ad hoc access | Managed Unix/Linux shared storage | Mixed-platform SMB interoperability |

## Distributed, clustered, and specialized filesystems

These systems solve problems that vbaurfs, SSHFS, and a single NFS/Samba export do
not: direct-to-storage-server data paths, replicated or erasure-coded data,
metadata failover, global namespaces, and very large client counts. Those are
architecture and operations differences, not automatic latency advantages.

### Architecture and administrative fit

| System | Intended use and data/metadata design | Local-like semantics and important qualifications | Resilience and operations |
|---|---|---|---|
| **CephFS** | General shared POSIX storage on RADOS. MDS serves metadata; clients perform file-data I/O directly against OSDs. Per-file layouts control pools and striping. | Capability leases normally coordinate caching. LazyIO relaxes coherence; cross-client `mmap` writes are not coherently invalidated. ACL/xattr, quotas, snapshots, kernel or FUSE clients. | Replicated or suitable erasure-coded data pools; metadata pools require replication. MDS standby/failover and multiple active ranks. Full MON/MGR/OSD/MDS platform. |
| **GlusterFS** | Scale-out brick servers with a global namespace; native client is FUSE with a translator stack. DHT distributes names and AFR/dispersed volumes provide data redundancy. | Present as POSIX-like storage. Cache translators affect visibility. AFR self-heal is not the same as universal cross-client coherence; mandatory locking has documented race warnings. ACL/xattr support is configurable. | Synchronous replicas, arbiters, erasure-coded dispersed volumes, self-heal, quorum, geo-replication. Requires glusterd/brick lifecycle and split-brain administration. |
| **Lustre** | Large HPC/site parallel storage. MDS/MDT metadata, OSS/OST data targets, direct client-to-OSS I/O; DNE spreads directories. | Near-POSIX HPC semantics with LDLM metadata/data locking, sparse/mmap support, ACLs and xattrs. | File-level mirroring, DNE/multiple targets, normally shared-storage server pairs plus fencing and external HA. Specialized kernel/storage/RDMA administration. No general built-in EC established. |
| **BeeGFS** | Performance-oriented HPC/AI parallel storage with management, metadata, storage, and kernel-client services; striped storage targets. | `none`, `buffered`, and `native` caching; existing cache protocols are documented as non-coherent. Global flock/fcntl and global append locking default off, so locks are local unless enabled. POSIX ACL/xattr also require enablement. | Buddy mirroring for metadata and storage, scale-out targets, RDMA support. Community versus Enterprise feature/licensing boundaries matter. |
| **IBM Storage Scale (GPFS)** | Commercial enterprise/HPC clustered filesystem using shared NSDs or NSD servers, filesystem managers, and distributed token management. | Distributed tokens provide consistent local-cluster POSIX behavior. AFM is a different asynchronous WAN-cache model with weaker/different lock coherence. ACL/xattr, filesets, quotas, snapshots. | Data/metadata replication, quorum/manager failover. **Erasure Code Edition is a separate architecture/edition**, not a property of every Storage Scale installation. |
| **OpenAFS** | Wide-area cells and globally named volumes; file servers plus location/protection databases and a client cache manager. | Callback invalidation and normally save-on-close writes; not continuous shared-write coherence. Directory AFS ACLs differ from POSIX ACLs; directory mode bits are ignored and only owner mode bits apply to files. Hard links are restricted to a directory. | Replicated read-only volumes require `vos release`; read/write volumes are not multi-master. Ubik gives administrative-service HA, not automatic file-server failover. |
| **9P / v9fs** | Lightweight resource sharing over TCP, Unix sockets, virtio, vsock, RDMA, and others. | 9P2000, `.u`, and Linux-oriented `.L` semantics differ. Cache mode ranges from none to `loose`/`fscache`, which may not revalidate. Lock enforcement and xattrs depend on dialect and server. | No built-in clustered replication, snapshots, quotas, or HA. **VirtFS is 9P over QEMU virtio; it is not virtio-fs.** |
| **WebDAV / davfs2** | HTTP/WebDAV document collections through a userspace FUSE daemon. | Open files use local cached copies; changed files commonly upload after close. WebDAV locks are not distributed POSIX locks. Current davfs2 returns `ENOSYS` for links, symlinks, and xattrs. Owner/mode changes are mostly local-only. | HA, replication, versions, and snapshots belong to the HTTP service/backend. One WebDAV identity per mount; not an NFS/CIFS replacement. |
| **OrangeFS / PVFS2** | HPC parallel data and metadata across stateless userspace servers; mainline kernel client uses a userspace `pvfs2-client` core. | Writable `mmap` exists. Current file operations omit `fallocate` and lack true `SEEK_DATA/SEEK_HOLE` reporting. Default distributed lock call returns `-EINVAL` in current kernel code (the kernel doc says `ENOSYS`); `local_lock` is local-only. Current namei supports symlinks but not hard links. ACL/xattr support exists. | Scales across servers. Historical shared-storage/heartbeat HA is not built-in software replication. Verify current security and HA recipes before adoption; legacy documentation is mixed-age. |
| **MooseFS** | General fault-tolerant storage with an in-memory metadata master, chunkservers, metaloggers, and FUSE clients. | POSIX attributes, special files, hard/symbolic links, ACL/xattr, quotas, snapshots, and distributed POSIX/BSD locks are documented. Exact shared-mmap coherence is configuration/version dependent. | Copy goals, storage classes, and EC in 4.x. **Community Edition has one metadata master with manual promotion/restoration; metaloggers are not automatic failover.** Pro has different multi-master HA features. |
| **LizardFS** | MooseFS-derived metadata-master/chunkserver/FUSE system with replication or erasure-coded goals. | Documents Unix attributes, hard/symbolic links, ACL/xattr, quotas, snapshots, and trash. Detailed coherence and distributed-lock promises should be checked against the old target release. | Shadow-master promotion is manual on the stable line; uRaft is not ready in the latest listed prerelease. Stable 3.12 dates to 2017 and the latest prerelease to 2020, making maintenance a central adoption risk. |

### Performance determinants beyond the two-host benchmark

This table describes **where time and scaling come from**, not measured ranks. It is
included because comparing the other major systems requires understanding which
parts of a workload each architecture can accelerate. Actual numbers must come
from the intended deployment. The final two rows describe an object adapter and a
VM/host transport, not distributed cluster filesystems; they are included to
prevent category confusion, not to compare them with a Ceph or Lustre cluster.

| System | Sequential/large-I/O determinants | Metadata and small-file determinants | Measurement that matters most |
|---|---|---|---|
| **CephFS** | Direct client-to-OSD I/O, RADOS target/device/network count, replication or EC overhead, recovery traffic | MDS request path, capability exchange, active-MDS placement, directory balancing | Hot/cold metadata, concurrent clients, and performance during target failure/backfill/recovery |
| **GlusterFS** | Client FUSE/translator cost, direct brick fan-out, replica/dispersed set width and self-heal load | DHT lookup/layout behavior and translator metadata caches; AFR transaction bookkeeping | Chosen volume type under create/stat/remove-heavy workloads and healing/rebalance load |
| **Lustre** | OST/OSS count, stripe count/width, client and RDMA links, large sequential concurrency | MDS/MDT placement, DNE distribution, LDLM contention; stripe count does not automatically improve small files | Application-tuned stripe layouts, concurrent writers, MDS saturation, and failover/rebuild behavior |
| **BeeGFS** | Storage target count/striping, RDMA/network, client cache mode, buddy-mirror cost | Metadata targets, cache invalidation mode, whether global locks and ACL/xattr paths are enabled | Chosen cache/lock configuration, parallel streams, metadata operations, and buddy failover |
| **Storage Scale** | NSD/shared-storage bandwidth, node count, replication or ECE layout, remote NSD path | Distributed token/manager locality, lock contention, AFM mode and home-cache RTT | Application under the actual local-cluster or AFM model, with failure-domain loss and recovery |
| **OpenAFS** | Warm client-cache reads can be local; initial fetch and network/server path dominate misses | Callback handling, volume placement, and particularly close/store time for writers | Working-set fit versus miss rate, close latency, server loss, and release/replication workflow |
| **9P** | Simple server and transport, cache/readahead mode, request sizing, no cluster data fan-out | Server implementation and round trips; dialect and lock support | One-export streaming plus metadata, then reconnect behavior; no generalized cluster throughput |
| **davfs2** | HTTP transfer plus local-cache behavior, not parallel target I/O | Conditional GET/revalidation, directory refresh, WebDAV locks, upload-after-close delay | Cold/warm document reads, small edits/uploads, slow/stale server behavior |
| **OrangeFS** | Multiple data/metadata servers and client-core/shared-buffer cost | No distributed lock acceleration by default; userspace client core and server round trips | Actual file mix, cache/coherence expectations, and compatibility with required POSIX operations |
| **MooseFS / LizardFS** | Chunkserver count and replication/EC goal; direct chunk path after metadata lookup | Metadata-master capacity and caching; goal changes, repair, snapshot, and trash activity | Master failover/recovery separately from chunk throughput, plus degraded repair/rebalance |
| **Object FUSE adapters** | Large sequential GET/PUT can suit the backend; small appends or rewrites may transfer whole objects | Each apparent directory/rename can map to multiple object operations; no shared lock protocol | Actual random-write/rename pattern and failure semantics, not just large sequential copies |
| **virtio-fs** | Host memory/storage and VM/host FUSE transport, not physical network capacity | Host `virtiofsd` options, cache mode, and guest kernel | Guest workload against the actual host store; do not call it a multi-host network benchmark |

### Shared-block cluster filesystems are a different comparison

**GFS2** and **OCFS2** should not be silently treated as additional network-export
servers. Their nodes mount a **shared block device**; I/O goes through the local
kernel filesystem to that storage while cluster services coordinate locks and
state. The upstream GFS2 configuration lists FC, iSCSI, and NBD shared devices
and the usual DLM locking module. OCFS2 describes its own shared-disk model and
supports O2CB or userspace cluster management with DLM.

That can be attractive when all nodes already share enterprise block storage and
must retain direct kernel-mounted behavior, but the deployment prerequisite is an
actual cluster storage design, not an unprivileged two-host export. OCFS2 also
illustrates why the mount policy matters: `localflocks` disables cluster-aware
flock, `coherency=full` forces cluster inode locking to make other nodes drop
cache, while `coherency=buffered` permits concurrent direct writes without the
same exclusion. Its documented ACL defaults are also configuration-dependent.
These are substantive semantics/performance choices, not free "local filesystem"
performance switches.

No GFS2/OCFS2 numbers are claimed here. Evaluating them requires shared block
storage, the chosen cluster manager, and failure/recovery tests on a real cluster.
See the current kernel
[GFS2 configuration](https://raw.githubusercontent.com/torvalds/linux/master/fs/gfs2/Kconfig),
[OCFS2 configuration](https://raw.githubusercontent.com/torvalds/linux/master/fs/ocfs2/Kconfig),
and [OCFS2 mount semantics](https://raw.githubusercontent.com/torvalds/linux/master/Documentation/filesystems/ocfs2.rst).

### Sources and critical deployment boundaries

**CephFS.** Ceph is a strong choice when the actual requirement is a managed,
resilient storage service with POSIX clients, not merely one remote directory.
CephX can path-restrict clients, Messenger v2 secure mode encrypts wire traffic,
and optional fscrypt protects file contents/names from the storage service. The
latter is not transport encryption and does not hide all metadata. Cooperative
quotas can be overshot; snapshots and multi-MDS are administrative features rather
than a property of a random two-host mount. See
[architecture](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/index.rst),
[POSIX differences](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/posix.rst),
[capability leases](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/capabilities.rst),
[client authentication](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/client-auth.rst),
[mount options](https://raw.githubusercontent.com/ceph/ceph/main/doc/man/8/mount.ceph.rst),
[quotas](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/quota.rst),
[snapshots](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/snapshots.rst), and
[multi-MDS](https://raw.githubusercontent.com/ceph/ceph/main/doc/cephfs/multimds.rst).

**GlusterFS.** It is useful when scale-out brick storage and manageable replication
are more important than kernel-client behavior. File data and bookkeeping live on
bricks, including xattrs; there is no Ceph-style separate metadata cluster. TLS
can protect I/O/management, but is not at-rest encryption. Snapshots require a
specific thin-LVM layout. The release documentation also has maintenance gaps and
explicit mandatory-lock race warnings, so validate the intended translator stack
rather than relying on a project-wide "POSIX compatible" label. See
[architecture](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Quick-Start-Guide/Architecture.md),
[volume types](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/Setting-Up-Volumes.md),
[AFR](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/Automatic-File-Replication.md),
[mandatory-lock caveats](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/Mandatory-Locks.md),
[TLS](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/SSL.md),
[ACLs](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/Access-Control-Lists.md), and
[snapshots](https://raw.githubusercontent.com/gluster/glusterdocs/main/docs/Administrator-Guide/Managing-Snapshots.md).

**Lustre** optimizes large parallel HPC workloads, not rootless convenience. FLR
mirrors file components across targets and resynchronizes stale mirrors; this is not
a generic erasure-coding guarantee. ZFS target snapshots require a ZFS deployment
and compatible tooling. Kerberos, Shared-Secret Key RPC protection, and optional
fscrypt are separate layers. Backing RAID and correctly fenced server failover
remain central. See the [architecture and POSIX sections](https://raw.githubusercontent.com/lustre/lustre-manual/master/UnderstandingLustre.xml),
[security](https://raw.githubusercontent.com/lustre/lustre-manual/master/ManagingSecurity.xml),
[FLR](https://raw.githubusercontent.com/lustre/lustre-manual/master/FileLevelRedundancy.xml),
[ZFS snapshots](https://raw.githubusercontent.com/lustre/lustre-manual/master/ZFSSnapshots.xml), and
[failover/fencing](https://raw.githubusercontent.com/lustre/lustre-manual/master/UnderstandingFailover.xml).

**BeeGFS** can be a simpler HPC parallel deployment, but several defaults matter:
locking and ACL/xattr features must be coordinated across client and metadata
configuration. BeeGFS 8.4 introduces experimental opt-in remote metadata
invalidation; it does not turn every existing cache mode into coherent
close-to-open data sharing. Remote Storage Targets are synchronization/restore
infrastructure, not conventional local snapshots. Community and Enterprise
editions differ in quota, mirroring, licensing, and other functionality; the
Community license is proprietary rather than an OSI open-source license. See the
[project architecture](https://github.com/ThinkParQ/beegfs),
[client configuration](https://raw.githubusercontent.com/ThinkParQ/beegfs/master/client_module/build/dist/etc/beegfs-client.conf),
[metadata configuration](https://raw.githubusercontent.com/ThinkParQ/beegfs/master/meta/build/dist/etc/beegfs-meta.conf),
[edition/support boundaries](https://raw.githubusercontent.com/ThinkParQ/beegfs/master/SUPPORT.md), and
[license](https://raw.githubusercontent.com/ThinkParQ/beegfs/master/LICENSE.txt).

**IBM Storage Scale** is appropriate for a commercially managed enterprise/HPC
estate, not an experimental two-user export. POSIX behavior in a local cluster uses
distributed token management; AFM changes the consistency/lock model for WAN
caches. Policy-based file encryption does not by itself protect node-to-node
traffic, which has separate cipher configuration. Replication in a normal Storage
Scale filesystem and declustered erasure coding in ECE must be evaluated as
separate architectures. Sources include IBM's
[current introduction](https://www.redbooks.ibm.com/redpapers/pdfs/redp5729.pdf),
[core architecture (version-dated)](https://www.redbooks.ibm.com/redbooks/pdfs/sg248254.pdf),
[advanced administration/token management (version-dated)](https://publibz.boulder.ibm.com/epubs/pdf/c2370320.pdf),
[distributed-lock design](https://research.ibm.com/publications/gpfs-a-shared-disk-file-system-for-large-computing-clusters),
[encryption guide](https://www.redbooks.ibm.com/redpapers/pdfs/redp5707.pdf), and
[ECE architecture](https://www.redbooks.ibm.com/redpapers/pdfs/redp5557.pdf).

**OpenAFS** targets a cell/volume administration model and wide-area read-mostly
content. Kerberos-backed tokens, PAGs, and per-directory AFS ACLs are not POSIX
identity/ACL semantics. A callback notification becomes visible when the client
next checks; write visibility remains close-centric. `fs storebehind` can weaken
close durability and lose late errors. Legacy `fs setcrypt` encryption is disabled
by default on non-Windows and documented as obsolete/DES-like; it is not a modern
transparent TLS claim. Read-only replication and backup-volume clones are useful,
but do not provide read/write multi-master operation. See
[architecture](https://docs.openafs.org/AdminGuide/),
[callback and concurrent-writer behavior](https://docs.openafs.org/UserGuide/HDRWQ8.html),
[AFS differences and ACL semantics](https://docs.openafs.org/AdminGuide/HDRWQ29.html),
[store-behind](https://docs.openafs.org/Reference/1/fs_storebehind.html),
[encryption warning](https://docs.openafs.org/Reference/1/fs_setcrypt.html), and
[read-only replication](https://docs.openafs.org/Reference/1/vos_release.html).

**9P** is a useful lightweight protocol when its explicit dialect and server are
known - not a general replacement for a clustered NAS. Linux `cache=none`,
`readahead`, `mmap`, `loose`, and `fscache` modes change consistency and whether
`mmap` works. `9p2000.L` carries Linux-oriented metadata and lock operations, but
actual distributed enforcement belongs to the server. The normal kernel TCP
transport does not itself provide confidentiality. Sources are the
[Linux 9P documentation](https://docs.kernel.org/filesystems/9p.html),
[9p2000.L protocol draft](https://raw.githubusercontent.com/ericvh/9p-rfc/master/9p2000.L.xml), and
[current client operations](https://raw.githubusercontent.com/torvalds/linux/master/fs/9p/vfs_file.c).

**davfs2** deliberately caches open files locally and maps HTTP resource semantics
onto a mount. It is intended for document access rather than general shared POSIX
workloads. Basic/digest authentication and TLS are available; authorization is the
single remote WebDAV identity, not independent local users. RFC 4331 free-space
reporting is optional and servers need not support locking. In the current source,
hard links, symlinks, and all four xattr callbacks return `ENOSYS`; sparse-hole or
shared-mmap equivalence should not be assumed. See
[project scope and caching](https://raw.githubusercontent.com/GitMirroring/davfs2/master/README),
[mount semantics](https://raw.githubusercontent.com/GitMirroring/davfs2/master/man/mount.davfs.8),
[cache/lock configuration](https://raw.githubusercontent.com/GitMirroring/davfs2/master/man/davfs2.conf.5),
[current operation registration](https://raw.githubusercontent.com/GitMirroring/davfs2/master/src/dav_fuse.c),
[WebDAV](https://www.rfc-editor.org/rfc/rfc4918), and
[optional quota reporting](https://www.rfc-editor.org/rfc/rfc4331).

**OrangeFS** remains an HPC/server-client architecture rather than a broadly
POSIX-complete desktop mount. Kernel file operations support writable `mmap`;
there is no `fallocate` callback and `llseek` explicitly leaves data/hole reporting
for future work. Default file locking is unsupported (`-EINVAL` in the current
kernel callback; the kernel document still says `ENOSYS`), while `local_lock`
enables only local exclusion. Current namei operations include symlink but not hard-link
creation. Security modes change builds and deployment requirements; the reviewed
sources did not establish bulk-transport encryption. See
[kernel documentation](https://raw.githubusercontent.com/torvalds/linux/master/Documentation/filesystems/orangefs.rst),
[current file operations](https://raw.githubusercontent.com/torvalds/linux/master/fs/orangefs/file.c),
[current namei operations](https://raw.githubusercontent.com/torvalds/linux/master/fs/orangefs/namei.c),
[the official repository](https://github.com/waltligon/orangefs), and
[security build configuration](https://raw.githubusercontent.com/waltligon/orangefs/master/docs/content/build-configure/Setup_Security_(Build).md).

**MooseFS** offers a substantial POSIX-like distributed feature set, including
copy goals, storage classes, quotas, ACL/xattr, and snapshots. Export ACLs and
optional passwords are not the same as encrypted transport. In 4.x, erasure coding
joins replication, but Community Edition still has a single metadata master;
metaloggers preserve recovery information rather than automatically promoting
themselves. Do not apply Pro automatic-master-HA capabilities to CE. See the
[README](https://raw.githubusercontent.com/moosefs/moosefs/master/README.md),
[architecture and CE/Pro distinction](https://raw.githubusercontent.com/moosefs/moosefs/master/mfsmanpages/moosefs.7),
[export controls](https://raw.githubusercontent.com/moosefs/moosefs/master/mfsmanpages/mfsexports.cfg.5), and
[release history](https://raw.githubusercontent.com/moosefs/moosefs/master/NEWS).

**LizardFS** has similar replication/erasure-code goals and a broad historical
feature surface, but its status is the decisive concern. Stable 3.12 dates to
2017; the latest 3.13 prerelease dates to 2020 and itself documents serious
upgrade, `seekdir`/`telldir`, and unready-uRaft issues. That is not a sound basis
for a new production deployment without independently maintained downstream
support. See the [project README](https://raw.githubusercontent.com/lizardfs/lizardfs/master/README.md),
[architecture](https://raw.githubusercontent.com/lizardfs/documentation/master/source/man/lizardfs.7.rst),
[shadow-master behavior](https://raw.githubusercontent.com/lizardfs/documentation/master/source/man/mfsmaster.8.rst), and
[latest prerelease and known issues](https://github.com/lizardfs/lizardfs/releases/tag/3.13.0-rc3).

## Object-store adapters and VM-local transports

### s3fs and goofys are not POSIX network filesystems

Object-store FUSE adapters are useful compatibility tools, but they inherit object
rather than filesystem semantics. Directory representation, consistency,
versioning, durable rename, and availability are backend-controlled. They do not
supply a cluster locking or coherent shared-page-cache layer.

- **s3fs** supports a useful POSIX subset, but random writes/appends can require
  whole-object rewriting, rename is not atomic, hard links are absent, and
  independent mounts do not coordinate writers. Backend credentials, TLS,
  server-side encryption, and replication are separate from local POSIX semantics.
  Sources: [README](https://raw.githubusercontent.com/s3fs-fuse/s3fs-fuse/master/README.md) and
  [manual](https://raw.githubusercontent.com/s3fs-fuse/s3fs-fuse/master/doc/man/s3fs.1.in).
- **goofys** explicitly prioritizes performance over POSIX: sequential writes,
  simplified/fixed ownership and modes, no symlink/hard-link support, close-time
  flushing rather than a local-filesystem `fsync` contract, and limited rename
  behavior. Its latest listed release is 0.24.0 from 2020, making maintenance an
  additional selection concern. Sources: [README](https://raw.githubusercontent.com/kahing/goofys/master/README.md)
  and [release](https://github.com/kahing/goofys/releases/tag/v0.24.0).

Use the object API directly when possible. A mounted object bucket should not be
treated as a general-purpose local filesystem merely because `ls` and
`cat` work for simple cases.

### virtio-fs and VirtFS are different

**VirtFS** is QEMU's host-directory export using 9P over virtio. **virtio-fs**
carries FUSE over VM virtqueues/shared memory between a guest kernel client and a
host daemon. Neither is a general network filesystem between arbitrary physical
hosts. virtio-fs inherits host-filesystem and daemon-option behavior; it adds no
multi-host authentication, wire encryption, replication, or failover. QEMU removed
its C daemon in 8.0 in favor of the maintained Rust implementation. See
[kernel virtio-fs documentation](https://raw.githubusercontent.com/torvalds/linux/master/Documentation/filesystems/virtiofs.rst),
[QEMU's removal/migration notice](https://raw.githubusercontent.com/qemu/qemu/v8.0.0/docs/about/removed-features.rst), and
[the current daemon project](https://gitlab.com/virtio-fs/virtiofsd).

## Reproducing and extending the measurements

### Provenance rules

1. Build all vbaurfs hosts from one `git archive` of a recorded commit; do not
   measure a dirty or partially updated source tree against a dirty-tree hash.
2. Record kernel, network-interface speed, mount options, binary/source hashes,
   FIO version, host load, and every cache/security deviation.
3. Use a server-local backing filesystem for direct protocol comparisons. Re-exporting
   NFS through FUSE inserts an additional NFS client and network hop.
4. Give every run private files and pre-populate read sources before the timed
   window. Check file size, job count, IO count, byte count, and FIO `error`.
5. Use distinct cold-read sources or a genuinely demonstrated invalidation method.
   Merely naming an arm "cold" does not prove that the kernel or daemon cache was
   bypassed.
6. Interleave arm order and preserve every raw trial. Do not add ratio precision
   beyond the observed run-to-run stability.
7. Measure Samba with a real `cifs.ko` mount and NFS with a real desired-version
   kernel mount before promoting them into the controlled ranking. A protocol CLI
   is a different evidence class.
8. For distributed systems, use their intended production architecture and
   appropriately sized data. A two-node FUSE mount is not a fair Lustre, BeeGFS,
   CephFS, or Storage Scale cluster evaluation.

### Representative commands

The commands below show the accounting used for the controlled arms. Replace
`$MNT`, `$RECEIPTS`, and the target parameters; do not run two arms concurrently
when their results will be compared.

Buffered sequential write without a final flush:

```sh
fio --name=write-buffered-1m --directory="$MNT/work" \
  --filename_format='write-buffered-r1.$jobnum.bin' \
  --rw=write --bs=1m --size=2g --ioengine=sync --direct=0 \
  --end_fsync=0 --unlink=1 --output-format=json \
  --output="$RECEIPTS/write-buffered-1m.json"
```

Direct sequential read:

```sh
fio --name=read-direct-1m --filename="$MNT/sources/read-a.bin" \
  --rw=read --readonly --bs=1m --size=2g --ioengine=sync \
  --direct=1 --invalidate=1 --output-format=json \
  --output="$RECEIPTS/read-direct-1m.json"
```

Sequential write with one final flush:

```sh
fio --name=write-fsync-1m --directory="$MNT/work" \
  --filename_format='write-fsync-r1.$jobnum.bin' \
  --rw=write --bs=1m --size=1g --ioengine=sync --direct=0 \
  --end_fsync=1 --unlink=1 --output-format=json \
  --output="$RECEIPTS/write-fsync-1m.json"
```

Cold buffered sequential read, with a new source per repetition:

```sh
fio --name=read-buffered-1m --filename="$MNT/sources/read-b-r1.bin" \
  --rw=read --readonly --bs=1m --size=2g --ioengine=sync \
  --direct=0 --invalidate=1 --output-format=json \
  --output="$RECEIPTS/read-buffered-1m.json"
```

QD1 and QD32 random read differ only in engine and queue depth:

```sh
fio --name=randread-4k-qd1 --filename="$MNT/sources/read-a.bin" \
  --rw=randread --readonly --bs=4k --size=2g --ioengine=sync \
  --direct=1 --number_ios=10000 --randseed=12345 --randrepeat=1 \
  --norandommap=1 --output-format=json --output="$RECEIPTS/randread-qd1.json"

fio --name=randread-4k-qd32 --filename="$MNT/sources/read-a.bin" \
  --rw=randread --readonly --bs=4k --size=2g --ioengine=libaio \
  --direct=1 --iodepth=32 --number_ios=10000 --randseed=12345 \
  --randrepeat=1 --norandommap=1 --output-format=json \
  --output="$RECEIPTS/randread-qd32.json"
```

Parallel read uses independent descriptors and disjoint 512 MiB regions:

```sh
fio --name=multi-read-1m-x4 --filename="$MNT/sources/read-a.bin" \
  --rw=read --readonly --bs=1m --size=512m --offset_increment=512m \
  --numjobs=4 --ioengine=sync --direct=1 --invalidate=1 \
  --output-format=json --output="$RECEIPTS/multi-read.json"
```

The external wall clock starts immediately before each FIO process and stops after
it exits. For multi-job results, sum the verified IO bytes and divide by the one
external wall time; do not add four per-job throughputs measured over different
windows.

Metadata:

```sh
python3 tools/networkfs-metadata.py --root "$MNT/work" --label example \
  --files 2000 --directories 40 > "$RECEIPTS/metadata.json"
```

A successful metadata object has `status:"ok"`, 2,000 verified payloads, and all
nine workload phases. A failed assertion, missing phase, short FIO byte count, or
nonzero FIO job error invalidates the whole affected trial rather than becoming a
zero-latency data point.

### Choosing the next experiment

For a deployment decision, repeat this shape with the actual application and
expected topology:

- cold and warm client caches separately;
- server-cache-hot and real-disk/streaming cases separately;
- 1, 4, 16, and the expected number of clients;
- application-native block sizes, including small writes and fsync frequency;
- competing client writers and a second-client visibility check;
- lock correctness and error behavior during reconnect, not just reconnect time;
- actual ACL/xattr/tree fixtures and backup/restore tooling;
- the configured encryption and authentication settings, not a faster insecure
  variant presented as equivalent;
- server and client CPU, memory, retransmissions, drops, and background load.

Clustered filesystems additionally need server/target failure, rebuild/resilver,
rebalance, and degraded-mode measurements. Those experiments are outside the safe,
unprivileged two-host comparison performed here.

## Broader workload and protocol follow-up (2026-11-21)

This separately named addendum does not change the original measurements above
or relabel the later two-leg direct-response validation linked from the
[repository performance summary](../README.md#performance-evaluation). It adds
seven broader workloads with three measured repetitions per arm, then records
an ordering correction and two bounded protocol controls. The raw inputs,
source archive, binaries, test receipts, and a failed concurrent-suite attempt
are preserved in the [closeout evidence
bundle](benchmark-results/2026-11-21/protocol-closeout/README.md).

The broader trial compares vbaurfs with the maximum median throughput among
SSHFS 3.7.3, 3.7.7, 3.7.7 with four connections, and 3.7.7 uncached.
**Reference correction:** the archived earlier selection was actually the
minimum median among those four arms on every workload, although it was labeled
"strongest". That choice maximized the reported `v/ssh` ratio. The table below
now uses the literal maximum, without changing vbaurfs measurements, raw trials,
or the archived summary. Its derivation and every arm's medians are retained in
[`discovery-v3-reference-correction.json`](benchmark-results/2026-11-21/protocol-closeout/discovery-v3-reference-correction.json).
The comparison excludes warm-ups and capability checks; 147 measured runs
remain. Values below are MiB/s, and `v/ssh` is the ratio of these medians, not
a universal speedup factor.

These timings precede the overlap-admission correction below: their client
matches the preserved pristine binary, not the later fixed client. They are
therefore not a post-fix performance A/B. The [derived provenance
supplement](benchmark-results/2026-11-21/protocol-closeout/discovery-v3-provenance.json)
records the exact binary and source identities. QD1 is one synchronous, depth-one
FIO job issuing 10,000 direct writes without a final fsync. QD32 is one external
libaio job at depth 32 during a five-second run, not 32 jobs. All 42 QD1 and QD32
receipts (seven arms, three repetitions, two workloads) contain one successful
job.

| Workload | vbaurfs median [min, max] | Strongest SSHFS median [min, max] (arm) | v/ssh | Outcome at these medians |
|---|---:|---:|---:|---|
| append | 76.373 [72.940, 84.283] | 350.957 [325.031, 357.766] (`ssh377x4`) | 0.218 | SSHFS median higher |
| append-reopen | 28.968 [28.775, 30.470] | 18.369 [17.821, 19.349] (`ssh377x4`) | 1.577 | vbaurfs median higher |
| mmap-read | 9386.523 [8401.520, 9481.504] | 9113.377 [8023.195, 9470.306] (`ssh377-uncached`) | 1.030 | vbaurfs median higher |
| randwrite-4k-qd1 | 29.151 [26.977, 29.370] | 121.312 [37.742, 131.968] (`ssh377-uncached`) | 0.240 | SSHFS median higher |
| randwrite-4k-qd32 | 28.295 [28.295, 28.888] | 11.664 [9.272, 32.580] (`ssh377x4`) | 2.426 | vbaurfs median higher |
| sync-write | 50.056 [49.722, 51.975] | 31.114 [28.927, 31.186] (`ssh373`) | 1.609 | vbaurfs median higher |
| warm-reread | 4571.086 [4413.917, 4596.881] | 4044.191 [3730.654, 4551.490] (`ssh373`) | 1.130 | vbaurfs median higher |

The bracketed values are observed minima and maxima, not confidence intervals.
QD1's selected SSHFS observations vary substantially even though vbaurfs's do
not, so its ratio should not be read as a stable separation. Two higher SSHFS
medians remain in this separate seven-workload probe: **append and QD1 4 KiB
random write**. They were not paired per trial against a single randomly
selected SSHFS arm; the comparison uses each workload's stronger SSHFS median,
while every raw arm/trial is preserved in the bundle. This result does not assert
universal performance superiority for either filesystem, and a median difference
in this narrow experiment is not proof about every repetition or about
physical-disk, WAN, or sustained production behavior.

### Deferred-write interval ordering

A paused-response regression exposed an overlap bug: a later same-file write
could return while its range overlapped an older in-flight write. The correction
checks the entire buffered range against every in-flight write, using ordered
differences rather than potentially overflowing interval-end arithmetic. It
waits for overlapping predecessors while retaining independence for disjoint
ranges. It does not change a successful buffered write into a durable-storage
acknowledgement.

The fixture uses a separate 4 KiB-coalescing mount, opens its files before
pausing responses, checks whether overlap admission actually waits, then resumes
responses and verifies fsync and readback. The pristine run fails the overlap
check; the corrected run passes it and the disjoint case plus the prior deferred
error-delivery legs. This is a response-admission and ordering observation, not
a claim that every server byte was durable when a buffered call returned.
`make -j16 check` on the exact source exited 0; the full POSIX gate reported
21 OK, two explicitly documented gaps, and zero unverified. It also passed both
32-record, two-mount append schedules with exact fragment and size checks.

A distinct concurrent full-suite attempt failed with eight unverified cases and
exit 1. It is retained and is not counted as a passing gate, nor is an
unproven concurrency explanation substituted for the missing failure evidence.

### Bounded protocol controls

| Control | Measured calls | Median RTT (us) | Mean RTT (us) | Validation performed |
|---|---:|---:|---:|---|
| 4 KiB raw TCP request, 8-byte echo response | 4,096 plus 64 warm-ups | 82.731 | 83.542 | Every reply matched; 4,160 requests acknowledged by the server |
| Single-outstanding 4 KiB OpenSSH SFTP write plus status, no FUSE | 4,096 plus 64 warm-ups | 181.642 | 184.439 | Every reply checked; all 17,039,360 resulting file bytes verified by size and SHA-256 |

The SFTP controller ran on `iml310` with the SFTP server on `iml39`, the same
controller/server roles as the mounted benchmark. An initial SFTP run from a
different frontend is excluded because its network path was not comparable.
The final matched run also confirmed normal server exit and independently
recomputed the recorded content hash during evidence packaging.

Neither control is a substitute for the missing end-to-end workload
explanation. The TCP echo does no filesystem work. The SFTP probe does no FUSE
work and does not reproduce FIO's random offsets, packet stream, mount options,
or open/flush lifecycle. Consequently, these results do **not** establish a
physical 82.7 us floor for every FUSE write, explain why an earlier SSHFS arm
showed lower QD1 latencies, or prove an achievable percentage improvement for
vbaurfs. Any proposed fix requires a same-source, matched-workload A/B.
Subtracting independently recorded means from different processes is not enough
to attribute the residual. Source inspection shows that bulk `WriteFH` payloads
always use the client's outbox/sender thread rather than its zero-payload direct
send. Multiple wakeup and queueing costs therefore remain plausible, but no
single fixed 100 us server sleep or already-proven dominant scheduler cause was
found. Returning before required server visibility, dropping deferred errors,
and relaxing whole-interval ordering are not considered equivalent fixes.

### Later current-client validation

A separate [current-client evidence bundle](benchmark-results/2026-11-21/current-client-validation/README.md)
records a later three-repetition rerun with the rebuilt client containing the
pending-write overlap correction and a hash-matching server. The workload
script is byte-identical to the earlier batch, as are the 39 common replay-input
files checked during staging. All 189 expected trials completed: 147 measured
runs, 21 excluded warm-ups, and 21 excluded capability checks.

This rerun uses the same literal selection rule stated above: each workload's
reference is the largest median across the four SSHFS arms, not the minimum or
fastest individual sample. **In this later batch, SSHFS has three higher medians
(append and QD1 and QD32 random 4 KiB direct writes), while vbaurfs has four
(append-reopen, mmap read, synchronous write, and warm reread).** The complete
seven-row table, per-trial ranges, all alternative SSHFS medians, and the
uncached-vbaurfs arm are in the linked bundle. These are median comparisons,
not a universal three-versus-four score or a guarantee of per-trial order.

The selected QD32 SSHFS arm has an especially wide range in the new batch. This
means that the two batches must not be treated as a tight pristine-versus-fixed
A/B or used to attribute performance changes to the ordering correction alone.
The new run reports the complete matrix rather than removing the branch where
SSHFS leads. Its raw JSON includes direct-I/O, queue-depth, engine, runtime, job
count, and completed-I/O checks. Memory-backed cached reads remain unable to
predict physical-disk or WAN behavior, and a successful buffered or synchronous
write does not by itself establish durable-storage acknowledgement semantics.

The preserved table and outcome prose in the earlier subsection describe that
earlier batch, not this later client. No NFS, Samba, distributed-filesystem, or
universal network-filesystem ranking follows from either SSHFS comparison.

### Paired write-path change and matched SSHFS reference

A later, source-bound [baseline/candidate/placebo
study](benchmark-results/2026-11-21/write-path-paired/README.md) addresses
ordering overhead without changing the append-drain or required visibility
rules. Non-append coalesced payloads can occupy free asynchronous window slots;
whole-range overlap, append, synchronous-write, and deferred-error gates remain
explicit. The exact measured client matches the archived
`provenance/source/candidate/src/client.cpp`, SHA-256
`f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999`.
That is a historical measurement pin, not a claim that repository HEAD contains
the identical product source. The package retains the corresponding binary,
build, and test identities.

A separate [three-arm QD1 SSHFS study](benchmark-results/2026-11-21/write-path-reference/README.md)
uses that same final client against both default SSHFS 3.7.7 and its previously
stronger QD1 uncached-metadata configuration (`dir_cache=no`,
`dcache_timeout=0`, `entry_timeout=0`, `attr_timeout=0`, and
`negative_timeout=0`). It does not treat the default-cache SSHFS arm as the only
relevant reference. Each arm performs 10,000 direct 4 KiB random writes at QD1,
with 40,960,000 bytes completed per trial and no final fsync.

| Study and reference | Reference median (MiB/s) | Candidate median (MiB/s) | Median adjacent-pair ratio | Faster pairs | Observed pair-ratio range |
|---|---:|---:|---:|---:|---:|
| Paired A/B: frozen client | 28.492 | 138.520 | 4.965x | 9/9 | 4.564 to 5.741 |
| Three-arm run: default SSHFS 3.7.7 | 112.897 | 149.094 | 1.224x | 9/9 | 1.010 to 3.395 |
| Three-arm run: uncached SSHFS 3.7.7 | 115.570 | 149.094 | 1.299x | 9/9 | 1.031 to 3.328 |

The candidate medians differ between the two studies and must not be combined
into an invented sixfold or universal speedup over SSHFS. In the three-arm run,
the first SSHFS observations were about 40 MiB/s; they remain in the data and
explain the largest ratios. Both references' minimum pair advantages are near
one, so 9/9 positive pairs do not imply a uniform advantage on every execution.
The observed ranges are not confidence intervals. The median-of-ratios and
ratio-of-arm-medians are reported separately in the package.

The paired A/B retains 78 executions and 36 measured pairs. Its largest
observed write depth rises from one to 16, with the same exact measured WriteFH
payload and call counts. The placebo copy is the same baseline binary under a
different execution label; its QD1 ratio to baseline is 1.001x, with an observed
range of 0.919 to 1.073. This is a descriptive noise control, not a significance
test. The separate SSHFS run validates all 27 selected trials and all 189
explicitly unselected phase records, with no FIO errors or short/dropped writes.
A deliberately incomplete raw copy is rejected by its validator.

The distinct append microbenchmark is not turned into a claimed win:

| Workload | Frozen baseline median complete time | Candidate median complete time | Median pair ratio | Observed pair-ratio range |
|---|---:|---:|---:|---:|
| 4096 x 16 KiB appends, terminal sync, close | 812.582 ms | 825.075 ms | 1.003x | 0.887 to 1.084 |

Candidate append pairs split five faster and four slower; the placebo range is
0.913 to 1.147. No append catch-up is established, and no new SSHFS append
measurement was taken in this study. In particular, the earlier stronger SSHFS
append medians and this different baseline/candidate experiment must not be
silently merged. QD32 and the other workloads in the preceding seven-workload
comparison were not rerun as matched A/B measurements here, so their statuses
remain observational rather than proven final rankings.

The source gate reports 186 unit tests passed and zero failed, 21 POSIX checks
OK with two explicitly confirmed gaps and zero unverified, and passing deferred
error, overlap-ordering, disjoint-write, `O_SYNC`, and `O_DSYNC` checks. The
paired cleanup record reports no remaining mounts, clients, or owned server;
the reference bundle retains its original post-exit cleanup receipt. Exact
binaries, source inputs, raw trials, argument records, build logs, offline
verifiers, and checksum manifests stay in the two linked packages.

This supports a bounded QD1 write-batching improvement under this controlled
LAN/tmpfs setup. It does not justify lowering durability, dropping asynchronous
errors, weakening append or overlap ordering, or extending the result to a WAN,
a physical-disk export, every SSHFS version/connection topology, Samba, NFS,
or cluster filesystems.

### Later immediate-first append retry (2026-11-24)

The earlier negative append result above is not overwritten. It belongs to a
different frozen-client, terminal-sync workload. A later,
[source-bound baseline/candidate/placebo study](benchmark-results/2026-11-24/append-immediate-retry/README.md)
then measured the actual append-busy retry mechanism in two mounts writing
16 KiB records into one shared file. The candidate's first certified pre-write
busy response retries immediately; subsequent busy responses use 50 us instead
of 1 ms. This does not wait less for server visibility, replay an ambiguous
transport failure, or relax the existing append transaction bounds.

The current client has this bounded two-hunk change. Its exact binary matches
the candidate used in the paired tests. The server, protocol, overflow and
timeout handling are unchanged.

| Paired observation | Baseline / placebo control | Candidate result |
|---|---:|---:|
| Median shared-append rate | 127.011 MiB/s | 159.613 MiB/s |
| Nine-pair median rate advantage | -- | 25.668% |
| Faster pairs | -- | 9/9 |
| Median pair delta | placebo -6.775 MiB/s | +31.816 MiB/s |
| Placebo maximum absolute pair delta | 19.649 MiB/s | candidate median exceeds it |

The table's medians come from raw accepted counts and `wall_ns`, not rounded
helper status output. Paired order alternates, and all three predeclared
criteria were declared before inspecting the results. The placebo uses the
same baseline binary on both sides. Accepted payload records and all 36
intentional payload-corruption rejections are preserved in the package.

This earlier append gap is therefore improved under this exact contended
configuration and adopted, not left as a standing assertion that every append
attempt misses the reference. It is not a blanket vbaurfs-versus-SSHFS or
network-filesystem win. The result does not predict uncontended append,
physical-disk durability, WAN behavior, append-specific transport-failure
recovery, or a single-client throughput change. The working-tree binary also
passed the existing 12 deferred-error/synchronous-I/O checks; those checks are
not new O_APPEND-specific fault injection.

## Pinned-source full and selective matrix at 2206802f

This 2026-11-21 follow-up uses vbaurfs source commit
`2206802faff498577bf7a0dddc5e817b6339a5db`, not an inferred working-tree state.
The [complete evidence bundle](benchmark-results/2026-11-21/2206802f-sshfs-W4035v/README.md)
preserves the client/server hashes, source-archive hash, compiler and build
records, raw receipts, five-repetition values, validation programs, and cleanup
record. Source archive SHA-256 is
`3640a4c72fbb71f4334e85914e1a313dd267c4ec40562eeb7389dfb50122e936`.

**This is a separate study, not a replacement or interpolation of the earlier
tables.** In particular, its random-write numbers must not be combined with the
older QD1 candidate study or used to attribute a change to one source edit. The
direct comparison here is between protocols on the same pinned client/server
build and controlled installation options, not a source-change A/B.

### Fixture, controls, and units

- `iml310` was the client and `iml39` the server on the lab LAN. Remote exports
  were memory-backed; the local control was client-local tmpfs. This measures
  protocol and filesystem-client behavior without making disk latency
  dominate, but it is not a physical-disk, WAN, or congested-production
  prediction. The separate production NFS and rootless Samba observations above
  remain in their own scopes.
- The primary full-phase arms are vbaurfs, SSHFS 3.7.3, SSHFS 3.7.7, SSHFS
  3.7.7 with four SFTP connections, and local tmpfs. FIO kept five measured
  repetitions per arm/workload plus separately identified warm-ups. Metadata
  helpers also ran the explicitly named uncached metadata arms.
- The main tally uses each workload's highest median among the three cached
  SSHFS arms, not the best individual SSHFS trial. The local control, uncached
  SSHFS arm, and a later random-write phase are not smuggled into this tally.
- The six large-transfer rows below are medians MiB/s of per-trial sums of
  FIO-internal per-job `bw` bandwidth, converted from KiB/s. For four-job
  workloads, this is a sum of the four reported per-job bandwidths, not the
  aggregate transferred bytes divided by the complete FIO process interval.
  It is therefore different from the Class A external wall-time definition
  above. Both 4 KiB random-read rows are IOPS, converted from the same
  bandwidth convention by `MiB/s * 256`; they are not mislabeled MiB/s.
  Metadata is operations/second.
- Sequential and parallel tests cover 2 GiB single-file transfers, a 1 GiB
  final-fsync case, or four 512 MiB FIO jobs. Random reads perform exactly
  10,000 direct 4 KiB reads. QD32 means requested queue depth. All 40 retained
  full-phase and selective QD32 jobs have a nonzero `iodepth_level['32']`
  counter, and the corresponding 40 QD1 jobs peak at depth 1. These are observed
  peak depths, not a claim of continuous full occupancy. The selected
  asynchronous engine is recorded and checked by the offline bundle verifier.
- Each measured metadata helper run covers 40 directories, 2,000 files, and
  nine operation phases, with 2,000 small-file payloads verified. Five warm-up
  first runs and the extra five warm-up metadata receipts are identified rather
  than silently folded into the medians.

### Full phase: large transfers

| Workload | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | local tmpfs |
|---|---:|---:|---:|---:|---:|
| `write-buffered-1m` | 173.4 | 784.4 | 764.5 | 733.5 | 4983.0 |
| `read-buffered-1m` | 477.1 | 688.6 | 681.5 | 693.3 | 7529.4 |
| `read-direct-1m` | 1437.2 | 453.4 | 451.9 | 452.0 | 7111.1 |
| `write-fsync-1m` | 173.6 | 717.6 | 769.3 | 739.3 | 5019.6 |
| `multi-read-1m-x4` | 2855.4 | 1218.3 | 1090.1 | 1117.9 | 27353.2 |
| `multi-write-1m-x4` | 407.9 | 1058.0 | 1032.8 | 2519.8 | 19698.6 |

The read result depends on I/O mode. vbaurfs leads the strongest cached SSHFS
median for direct single-file reads and four-job reads. The same pinned client
is slower for buffered single-file reads and for every large sequential or
parallel write case. The final-fsync case is not a disk-durability benchmark:
the backend is tmpfs, so its latency says nothing about committing a production
disk.

### Full phase: 4 KiB direct reads and cached metadata

Random-read values below are IOPS, not MiB/s.

| Workload | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | local tmpfs |
|---|---:|---:|---:|---:|---:|
| `randread-4k-qd1` | 7209.8 | 4293.5 | 4191.0 | 4073.2 | 714285.5 |
| `randread-4k-qd32` | 6949.2 | 4347.8 | 4488.2 | 4127.0 | 400000.0 |

| Metadata phase | vbaurfs | SSHFS 3.7.3 | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | local tmpfs |
|---|---:|---:|---:|---:|---:|
| `mkdir` | 1521.4 | 1216.3 | 1239.0 | 1156.0 | 71808.4 |
| `create_write_close` | 956.6 | 904.2 | 888.0 | 886.4 | 29868.0 |
| `stat` | 5690.9 | 4782.4 | 4460.3 | 4629.0 | 481796.1 |
| `open_read_close` | 1867.4 | 2098.5 | 1983.9 | 1984.3 | 278857.0 |
| `chmod` | 2123.9 | 2431.0 | 2260.7 | 2328.5 | 61887.6 |
| `rename` | 1467.8 | 1431.2 | 1322.9 | 1410.8 | 30290.4 |
| `readdir` | 603.6 | 639.9 | 619.6 | 600.0 | 46295.8 |
| `unlink` | 2735.9 | 2083.9 | 2006.0 | 2106.7 | 61988.0 |
| `rmdir` | 2779.8 | 2368.1 | 2182.6 | 2326.2 | 66429.5 |

Across the eight FIO workloads and nine metadata phases, **vbaurfs has the
higher median against the strongest cached SSHFS arm in 10 of 17 comparisons**.
That includes both random-read cases and six of the nine metadata cases. This
is a count of measured comparisons, not a workload-weighted universal score or
a claim that every repetition favored vbaurfs. Minima, maxima, coefficients of
variation, and every repetition are in the bundle's `results.csv` and
`results.json`; five medians are not a statistical confidence interval.

### Explicitly uncached metadata arms

These are separate comparisons, not additional votes in the 10-of-17 tally.
The uncached arms disable the client-side attribute, entry, directory and
optional metadata-layer caches exercised by their respective mount options.
The saved argument/config records preserve the exact settings. This does not
disable server-side caches, page cache, or every possible source of warm state.
Here, vbaurfs has the higher median in all nine phases:

| Metadata phase | vbaurfs uncached | SSHFS 3.7.7 uncached | vbaurfs / SSHFS |
|---|---:|---:|---:|
| `mkdir` | 742.6 | 554.2 | 1.340x |
| `create_write_close` | 481.0 | 364.0 | 1.321x |
| `stat` | 800.6 | 527.7 | 1.517x |
| `open_read_close` | 576.6 | 381.5 | 1.511x |
| `chmod` | 681.2 | 474.8 | 1.435x |
| `rename` | 354.4 | 247.1 | 1.434x |
| `readdir` | 433.5 | 314.6 | 1.378x |
| `unlink` | 602.4 | 471.7 | 1.277x |
| `rmdir` | 848.4 | 592.0 | 1.433x |

The full phase contains 200 selected FIO receipts plus five identified warm-up
receipts, and 35 selected metadata receipts plus five identified metadata
warm-ups. Its validator covers 515 scalar measurements across 103
arm/workload aggregates. Missing or extra receipts, nonzero FIO errors,
short/dropped I/O, and helper payload failures are rejected.

### Separate selective random-write phase

The second phase reran neither the full matrix nor the earlier 27-trial QD1
study. It uses the same pinned vbaurfs binaries and five alternating
repetitions on vbaurfs, default SSHFS 3.7.7, and SSHFS 3.7.7 with the documented
uncached metadata settings. QD1 performs 10,000 direct 4 KiB writes. QD32 uses
the recorded `posixaio` engine with a five-second timed window. Both have
`end_fsync=0` and `fsync_on_close=0`; this is neither an fsync benchmark nor a
proof of stable-storage persistence.

Cells below are **median MiB/s (equivalent IOPS)**:

| Workload | vbaurfs | SSHFS 3.7.7 | SSHFS 3.7.7 uncached |
|---|---:|---:|---:|
| `randwrite-4k-qd1` | 20.9 (5359.0) | 129.3 (33112.5) | 130.2 (33333.2) |
| `randwrite-4k-qd32` | 21.7 (5567.5) | 132.9 (34034.8) | 134.3 (34380.2) |

**Both random-write medians favor SSHFS by a wide margin**: the
vbaurfs/default-SSHFS ratios are 0.162 at QD1 and 0.164 at QD32. The bundle
keeps all 30 selected receipts and all 90 explicitly unselected operation
records. No low first sample was discarded. The cached and uncached SSHFS QD1
ranges are 45.2-132.9 and 39.5-133.3 MiB/s respectively, so the medians must
not be read as uniform per-trial results.

After these jobs completed successfully, the initial reference packaging
failed because its retained validation helper was missing and was written for
the earlier nine-repetition QD1-only protocol. The raw 30-job phase was captured
before that packaging/validation issue was repaired. No random-write FIO job
was rerun. The replacement verifier checks the actual five-repetition,
QD1/QD32 protocol and rejects a deliberately injected nonzero FIO error in an
isolated copy. This post-measurement verification recovery, its scripts, its
logs, and its validation-only tooling are retained rather than presenting the
initial package attempt as successful. It is not a change to the measured
vbaurfs source or to the recorded FIO results.

### Interpretation and verification boundary

This study exposes a material workload split rather than a universal winner:
direct and parallel reads favor the pinned vbaurfs here, while buffered reads
and the measured large-transfer and random-write workloads favor SSHFS. The
uncached metadata observations are favorable, but they do not override the
large/random write deficits. The
correct engineering next step is to instrument the pinned write path and
reproduce its workload split; these medians alone do not prove whether request
coalescing, acknowledgements, queue depth, threading, or SFTP behavior caused
it.

Large FIO transfers were checked as successful completed traffic with the
specified positive I/O counts, including exact counts where the protocol calls
for them; they were **not byte-for-byte output-identity proofs**. Metadata
helper payloads were content-verified. The ordinary validation, the deliberately
failed validation copy, and the SHA-256 manifests are separate checks, not a
claim of durability, security, cache coherence, or production deployment
readiness.

The study's recorded cleanup completed on both hosts: the private fixture
mountpoints were clear, no vbaurfs client/server process matched the private
root, and that private root was removed on both machines. The corresponding
`CLEANUP_OK` receipt is in the evidence bundle.

## Client small-suffix transport gate and a separate full matrix (2026-11-22)

A later [controlled small-suffix transport study](benchmark-results/2026-11-22/small-suffix-loadgate/README.md)
uses a different source/binary pin. Its baseline and candidate transport files
have SHA-256 prefixes `f5ccb4c51bbc7dfe` and `7e573ec0c2119897`; its shared
client implementation and compiled executables are independently recorded in
the study. It must not be inferred to be the preceding 2206802f build or merged
with that study's numbers.

The revised client permits direct small-suffix transmission only with no
send in progress, an empty outbound buffer, and one outstanding RPC on that
connection for nonzero suffixes. Queued requests with separate suffixes are
sent as standalone scatter/gather sends; other requests may be batched. This
gives a conservative ordering argument without adding a wire flag or opcode. Paired measurements show a 1.1325x median append
microprobe speedup (nine favorable pairs of nine). QD1 random writing is
0.9885x and QD32 writing is 0.9505x versus the paired baseline; neither is a
random-write win. Placebo series and individual pair ranges are retained. The
focused suite passes 189 tests in both the ordinary and explicit metrics-on
runs of the candidate; the initial ungated control fails one metrics-enabled
routing test. The deferred-write-error suite adds 12 explicit checks.

The separately preserved [full-matrix comparison](benchmark-results/2026-11-22/small-suffix-loadgate/full-matrix-comparison/comparison.md)
contains 17 primary cached comparisons and nine uncached metadata phases.
Its FIO values are per-trial sums of FIO-internal per-job bandwidth, expressed
in MiB/s, not complete-process aggregate bytes divided by wrapper wall time.
Under that original metric, both vbaurfs variants lead the per-workload cached
references selected in the baseline leg in 17/17 comparisons, and the candidate
also leads the stronger cross-leg cached-SSHFS selection in 17/17. Candidate
uncached vbaurfs leads baseline-leg uncached SSHFS 3.7.7 in 9/9 metadata phases.
Candidate medians exceed its own baseline medians in only one of those 17
original primary measurements.

A separate [complete-trial derivation](benchmark-results/2026-11-22/small-suffix-loadgate/complete-trial-comparison/comparison.md)
recomputes eight FIO workloads from the same 400 external trial values (200 in
each full leg), using aggregate direction-specific `io_bytes` divided by each
whole FIO process wrapper interval. The cached metadata results are unchanged.
All three corresponding cached comparisons favor vbaurfs in **16/17**: seven of
eight FIO workloads plus all nine cached metadata operations. The exception is
`multi-write-1m-x4`, where the candidate's ratios are 0.812475 against the
original baseline-leg reference and 0.795466 against the strongest cross-leg
external cached median. This is an offline reanalysis, not another benchmark
campaign or a source-causality result.

**This matrix has no random-write FIO phase.** Its writes are sequential 1 MiB
buffered and fsync workloads plus a four-job 1 MiB workload. The random 4 KiB
QD1/QD32 workloads are reads. Its favorable results do not overwrite the
separate random-write deficit, and one append-microprobe improvement does not
establish a general client improvement. The full legs are chronological
blocks, so their small candidate/baseline medians do not isolate source-caused
regressions either. The study preserves both raw full-matrix legs, source and
binary identity, no-repeat adapter recovery evidence, validation programs,
negative controls, controller statuses, and cleanup receipts; it is not a
universal, physical-disk, WAN, shared-NFS, Samba, or general-local-filesystem
performance ranking.

## Separate write-buffer retention experiment (2026-11-22)

The [write-buffer reuse pair](benchmark-results/2026-11-22/write-buffer-reuse-pair/README.md)
is a separate isolated-client study, with control source SHA-256
`f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999` and
C01 source SHA-256
`6b3187346eed83bc5f8c0b144e71d4ec0cd485a09c6271b6ecc4a7b0f7027ac3`.
These are source-file hashes, not a claim about the identity of the current
working tree or a combination of the preceding small-suffix candidate and
this prototype.

Retaining one empty write buffer reduced recorded 1 MiB allocation requests
from 2,048 to 4 (99.8046875%) in the separate offset-varying probe. Both
source and backend records covered the complete 2 GiB payload, and the backend
verifier compared every byte against a nonrepeating, chunk-indexed stream.
Nevertheless, nine-repetition paired completion-time measurements found no
demonstrated gain in either the single-job or four-job buffered write
workload: both had only 5 favorable pairs out of 9, and their median gains
were smaller than the measured placebo noise bounds. C01 is therefore not
integrated. This study changes no comparison above and claims no source or
binary identity with those other builds. Its raw timings, raw payload
receipts, exact sources and binary hashes, analysis controls, and offline
verifier are included in its evidence bundle.

## Read-cache mode and multi-write allocation pairs (2026-11-22)

A further [paired read-cache and fallocate study](benchmark-results/2026-11-22/read-cache-and-fallocate/README.md)
uses the source archive SHA-256 `485c813e4f9ba55197e36bbe8500130cc3c15d3e2e8a92ccbb9a3359300047ad` and client source SHA-256
`f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999`.
These are experimental pins, not a claim of identity with every preceding
measurement or with the current working tree.

The first part compares the same client executable with `direct-read=1` and
`direct-read=0` (recorded as `false` in the effective config and `0` in
execution records), plus a baseline-identical placebo. Nine candidate pairs and nine placebo pairs used
exactly 1 GiB sequential reads per execution, full mounted-read template
hash checks, and alternating pair order. Candidate median complete-trial
speedup was 1.022456x with five favorable pairs and four unfavorable pairs,
inside the same-binary placebo range. The protocol verdict is
`NO_DEMONSTRATED_GAIN`; the read-mode default is unchanged.

The second part isolates the complete-trial `multi-write-1m-x4` deficit.
Four jobs wrote distinct files, 512 MiB each, through the FUSE interfaces.
Five alternating pairs per target compared default FIO setup with an explicit
`--fallocate=none`. The vbaurfs median moved from 924.001 MiB/s to 1227.313
MiB/s, while four-connection SSHFS measured 1217.898 MiB/s with that option.
Each vbaurfs pair improved; FIO-internal rates remained near 2.8 GiB/s. Captured
client callback totals also reject a large flush/release-drain explanation:
together those totals were about 2.03 ms for the whole supported instrumented
scope, whereas fallocate totalled 2.755 s. The full write payload was unlinked
and was not retained for byte-for-byte verification; this is acknowledged I/O
and lifecycle evidence, not full write-content identity proof.

This is a workload/setup attribution, not a reason to discard allocation
semantics. FIO `--fallocate=none` is an application choice only where space
reservation is unnecessary and its behavior is acceptable. A silent sparse,
ftruncate-only, background-success, or no-op filesystem replacement would be
incorrect. No such product change was made.

The bundle retains the effective configs, source and binary bindings, all raw
pair records, repeated-byte-pattern limitations for reads, separate
local-tmpfs context, lifecycle metrics, and cleanup receipts. Ten pre-fix
control attempts are excluded from the reported A/B. Its live log does not
contain the adapter's post-helper validator marker; that is not represented as
captured guard execution. A receiver-layout-corrected read-only replay and the
offline manifest/protocol verifier passed afterward. An auxiliary server-side
metrics CSV was unavailable, so the lifecycle numbers are explicitly client
counters, not a claimed complete server profile. Nothing here overrides the
prior matrices or supplies missing random-write, WAN, physical-disk, Samba,
NFS, or general-local-filesystem coverage.

## Buffered-write source isolation (2026-11-23)

A separate [source-bound large-write attribution
study](benchmark-results/2026-11-23/big-write-isolation/README.md) investigates
the earlier sequential-write ceiling with protocol-matched clients and servers.
The 21 retained cases each perform a full 2 GiB write and 2 GiB CRC readback;
all source archives, executable hashes, patches, raw metrics, and invocation
records are retained with an offline self-checking validator.

Both large FUSE write delivery and restricted-xattr settlement constrain the
legacy client. Isolating each change avoids mistaking fewer callbacks for the
whole result. The remaining legacy difference is not adequately described as
an append-only gate: counter probes and an identical-client/server-only control
establish that concurrent positioned writes encounter exclusive admission in
the original server. Its current successor uses shared participation for those
writes while preserving active append ordering.

These source-isolation controls are not replacements for the existing
filesystem matrices, random-write studies, or durability measurements. The
study documents its memory-backed LAN fixture, three-observation medians,
separate counter probes, and focused deferred-error/overlap/synchronous-write
regression checks. It makes no universal filesystem ranking or WAN/physical
storage extrapolation.

## Client FUSE reader-concurrency study (2026-11-23)

The separate [client FUSE reader-concurrency study](benchmark-results/2026-11-23/reader-concurrency/README.md)
evaluates the existing `--fuse-read-threads` option, not a server-side wakeup
change. Its paired direct-read QD32 results favor 16 readers over 8 and 32
readers over 16 in all five pairs of each comparison. Its QD1 and sequential
results do not support a general default change; the QD1 result is lower for
32 versus 16. This is a reason to test 32 readers for a matching deep-read
workload, not a new universal filesystem recommendation.

The report includes same-binary A/A controls, direct and buffered sequential
controls, a separate prefetch case, two SSHFS 3.7.7 arms, and a dedicated
callback-concurrency probe that reached an observed peak of 32 in the
32-reader configuration. The frozen archive, exact executable identities,
all repetitions, full mounted read-back hashes, and an offline checker retain
the distinctions from earlier protocols, source snapshots, and benchmark
fixtures. No product source or default was changed.

## Serial append and bounded response publication (2026-11-23)

The [append and response-publication study](benchmark-results/2026-11-23/response-publication/README.md)
addresses the concrete remaining small-synchronous-IO gap using the current
source snapshot rather than mixing it with older client experiments. Its first
baseline measured **87.934 MiB/s** for 16 KiB appends, versus **359.466 MiB/s**
for the strongest SSHFS 3.7.7 arm in that same case. All three repetitions,
including its initial slow default-SSHFS operation and process-wrapper
observations from repetition 1, are retained. The separately
sized candidate/control blocks are not pooled with that 64 MiB baseline.

A private bounded-response-publication server candidate measured **87.736 MiB/s**
versus **88.493 MiB/s** for its immediate control with the same client. This
is a ratio of 0.991454 with only three samples per arm: **no demonstrated
application append improvement**. It is not a promoted option or a production
source change. A separate metrics run measured 2,176 append `WriteFH` requests,
156.325 microseconds of mean client-RPC latency, and 33.748 microseconds of mean
server-dispatch latency. This identifies acknowledgment waiting and the
transport/FUSE path as the immediate limitation, not the eight-response server
batch boundary or an extra metadata exchange per append.

The retained raw-wire discriminant verifies only the narrow mechanism: with an
artificial delayed ninth dispatch, publication-off held the first eight replies
until **151.139 ms**, while publication-on delivered them in **1.013 ms** and
completed the full burst in **151.266 ms**. The delay was not enabled in the
application-timing candidate. The bundle retains all 36 clean trials, complete
file SHA-256 checks, the separate metrics run, exact client and server binaries,
baseline source, prototype patch, probe, build commands, and cleanup receipts.
Its offline checker independently recomputes every displayed value and verifies
three negative controls. This experiment does not improve protocol security,
state recovery, append atomicity, durability, or any missing NFS/Samba scale
coverage.

## Server-inline request-processing study (2026-11-23)

A separate [two-leg full matrix and balanced append
study](benchmark-results/2026-11-23/inline-server-validation/README.md) tests a
private server-side inline-processing candidate against a source-pinned control.
Both variants contain 114 compiled source/input files; verification shows that
only `src/server.cpp` differs, and both use the same client binary. This is not
the bounded-response-publication candidate described above. Its control and
measurements are a new set, not a reuse or reclassification of the earlier
87.934 MiB/s initial append baseline.

Against the strongest cached SSHFS arm for each workload, conservatively taken
across either five-repetition full leg, the inline candidate wins **16 of 17**
primary comparisons. **The control also wins 16 of those 17 comparisons under
the same rule**, so this is a vbaurfs-versus-SSHFS result shared by both
variants, not a candidate-created advantage. Inline is lower than its own
control for `read-buffered-1m`, `multi-write-1m-x4`, and `metadata.chmod`, and
higher on the other 14 rows. The separately uncached comparison wins **9 of 9**
metadata phases against SSHFS's corresponding uncached arm. These are
selected-workload counts, not a weighted overall winning score. Four-job
sequential writes remain an explicit counterexample: inline is 881.292 MiB/s
against the strongest 1189.347 MiB/s four-connection SSHFS result across the
two legs. The primary comparison must not be substituted for the separately
measured small-append workload or for a WAN, physical-disk, NFS, or Samba result.

The independently ordered append ABBA series has 96 complete trials. It shows a
**13.793% to 18.451%** inline/control median improvement across 16, 32, 48, and
64 KiB calls, with non-overlapping three-sample inline/control ranges at each
size. Nevertheless, inline remains slower than every displayed SSHFS reference
at each size. Those SSHFS columns are peer/sensitivity references, not claims
of equal cache or completion semantics: vbaurfs used direct-write, while cached
SSHFS arms can complete through the client kernel cache. For filesystem-level
write comparisons, use the full FIO matrix and its explicitly documented cache
configurations rather than treating these append references as matched A/B
timings. An isolated metrics-enabled 16 KiB run records exactly 12,416
inline counter executions (12,288 measured appends plus 128 warmups), proving
engagement for that probe only, not across the entire full matrix.

The full-matrix variants are chronological blocks, while the append cases are
balanced inline/control pairs. This distinction limits causal attribution even
with source and binary identities pinned. Both source variants report 189 unit
tests passing and POSIX summaries of 21 ok, two documented gaps, and zero
unverified. The retained package includes source archives, all measured
repetitions, verified byte counts/external timings, reference parsers, gate and
build logs, labeled wrong-block-size and duplicate-repetition negative
controls, an offline verifier, and a complete checksum manifest. It supports
review of the inline mechanism, not promotion to a production default. Its
[cleanup
index](benchmark-results/2026-11-23/inline-server-validation/analysis/lab-cleanup.json)
points to the two observed removals of the shared private root used for the
full-run and later experiment staging on the lab hosts, after owned-mount/process
and same-user ownership checks. No product source change or commit was made for
this experiment.



