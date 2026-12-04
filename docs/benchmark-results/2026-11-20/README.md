# Benchmark evidence: 2026-11-20

This directory preserves inputs and receipts cited by
[Network Filesystems: Performance and Linux Filesystem Semantics](../../network-filesystem-comparison.md).
The parent document separates controlled mounted-filesystem tests, deployment
observations, protocol-client observations, and sourced architecture information;
the artifacts are not interchangeable benchmark classes.

## Artifact integrity
[`SHA256SUMS`](SHA256SUMS) lists 353 evidence files, excluding only the manifest
itself. Paths are relative to this directory. Run `sha256sum --check SHA256SUMS`
from here to verify raw receipts, archived scripts, tables, documentation, and
server/client configuration records.

## Controlled vbaurfs/SSHFS and local-mounted tests

- [`controlled/receipts/trial-order.jsonl`](controlled/receipts/trial-order.jsonl)
  records all valid warm-up and measured launches with nanosecond wall times and
  host load. Only repetitions 1-5 enter the result summaries.
- [`controlled/trial-results.csv`](controlled/trial-results.csv),
  [`controlled/summary.json`](controlled/summary.json), and
  [`controlled/tables.md`](controlled/tables.md) contain the validated 200 FIO
  trials and 315 metadata phase rows. Every FIO job was checked for exact byte/IO
  counts, expected job count, and `error == 0`.
- [`controlled/run-fuse-battery.sh`](controlled/run-fuse-battery.sh) and
  [`controlled/summarize-results.py`](controlled/summarize-results.py) preserve
  the actual collection and receipt-summary logic.
- [`controlled/driver.log`](controlled/driver.log) is the successful five-repetition
  driver trace, including both metadata cache configurations.

## NFS production-mount observations

- [`nfs/receipts/nfs-trial-order.jsonl`](nfs/receipts/nfs-trial-order.jsonl)
  records all valid NFS warm-up and measured launches with nanosecond wall times
  and client load. Only repetitions 1-3 enter the result summaries.
- [`nfs/nfs-trial-results.csv`](nfs/nfs-trial-results.csv),
  [`nfs/nfs-summary.json`](nfs/nfs-summary.json), and
  [`nfs/nfs-tables.md`](nfs/nfs-tables.md) contain the validated 48 FIO
  observations and 54 metadata phase rows, excluding warm-ups. Exact byte/IO/job
  counts and the 500-file/20-directory metadata fixtures are enforced.
- [`nfs/nfs-mount-evidence.txt`](nfs/nfs-mount-evidence.txt) captures the actual
  NFSv3 `sec=sys` and NFSv4.1 `sec=krb5` exports, addresses, 64 KiB transfer
  sizes, and other mount options from the measurement client.
- [`nfs/run-nfs-battery.sh`](nfs/run-nfs-battery.sh) and
  [`nfs/summarize-nfs-results.py`](nfs/summarize-nfs-results.py) preserve the
  collection and summary logic. [`nfs/nfs-driver.log`](nfs/nfs-driver.log) is
  the completed three-repetition trace.
- [`nfs/source-prep/`](nfs/source-prep/) holds the dev-client NFSv3 source
  creation receipts; [`nfs/receipts/nfs-source-prep/`](nfs/receipts/nfs-source-prep/)
  holds the separate, lab-client NFSv4.1 source creation receipts. The latter
  are not proof of cold client/server caches.
- [`nfs/nfs-source-guard-failed.log`](nfs/nfs-source-guard-failed.log) and
  [`nfs/nfs4-lab-source-prep.log`](nfs/nfs4-lab-source-prep.log) record the
  first dev-versus-lab source-view mismatch and its resolution before any
  measured NFS rows were emitted.

NFSv3 and NFSv4.1 use different servers/backends/security and differently
prepared source caches. These are deployment observations, not a protocol-version
A/B or a controlled comparison with the FUSE arms.

## Raw TCP baseline

- [`tcp/receipts/`](tcp/receipts/) preserves the 12 transfer CSVs (two
  warm-ups plus ten measured transfers) and their trial order.
- [`tcp/tcp-preflight.txt`](tcp/tcp-preflight.txt) records the matching TCP
  source hash, the different per-host binary hashes, tool usage, and free-port
  preflight. The server was run only on the private lab interface and removed
  immediately after the observations.
- [`tcp/run-tcp-battery.sh`](tcp/run-tcp-battery.sh) records the alternating
  4 GiB upload/download loop. [`tcp/summary.json`](tcp/summary.json) and
  [`tcp/trials.csv`](tcp/trials.csv) contain validation-supported medians and
  individual values. Header send precedes the timed region; upload includes the
  byte-count acknowledgement, upload/download exclude connection setup.

## Samba protocol-client observations

- [`samba-throughput.jsonl`](samba-throughput.jsonl): 1 GiB (1073741824-byte) deterministic transfer
  payloads streamed through a private rootless `smbclient` fixture. The first
  `warmup` record per mode/direction is excluded from the quoted three-repetition
  medians. Each measured receipt records byte counts, elapsed process-plus-transfer
  time, security mode, dialect, and source/destination SHA-256 equality.
- [`samba-smoke.jsonl`](samba-smoke.jsonl): small read/write/overwrite/delete protocol
  probes; these are functional setup checks, not the throughput samples.
- [`samba-protocol-evidence.txt`](samba-protocol-evidence.txt): negotiated SMB 3.1.1,
  NTLMv2 authentication, and encrypted SMB2 message proof. It does not identify
  the encryption cipher, so that remains an explicit unknown.
- [`samba-setup-and-limitations.txt`](samba-setup-and-limitations.txt): private
  server/library packaging workarounds, failed attempts, and reasons not to equate
  this arm with a kernel `cifs.ko` mount.
- [`samba/throughput-summary.txt`](samba/throughput-summary.txt): measured-only
  medians generated from the raw transfer receipts.
- [`samba/summary.txt`](samba/summary.txt) and
  [`samba/summary.json`](samba/summary.json): captured configuration, cleanup,
  data-hash, and summary facts from the Samba fixture.

### Archive retention scope
The `ARTIFACTS` section of `samba/summary.txt` describes the larger original
fixture collection, not the files retained here. This archive contains the three
summary files under `samba/`, raw transfer and smoke JSONL records, selected
protocol-evidence excerpts, and setup/failure notes. It does not contain the
fixture scripts/configuration (`benchmark_client.py`, `commands.txt`, `smb.conf`,
`client.conf`), the `transfers/` or `server-logs/` directories,
`artifact-inventory.txt`, or `cleanup-proof.txt`. The JSONL names `stdout_file`
and `stderr_file` paths but does not embed their contents.

The retained evidence supports auditing the recorded transfers, byte/hash checks,
medians, and captured protocol excerpts. It is not a standalone reproducer of the
private Samba fixture. The captured summary remains unchanged rather than being
rewritten to imply that the missing artifacts are present.

SMB numbers include fresh client process/library startup, authentication, session
negotiation, transfer, disconnect, and destination tmpfs staging. Hash checks are
outside the timed path. These receipts do not measure POSIX metadata or production
`cifs.ko` performance.
