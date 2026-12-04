# vbaurfs scorecard battery

`tools/scorecard.py` runs one battery that compares vbaurfs to SSHFS and
client-local tmpfs. It records rate, latency tails, daemon CPU, peak RSS and
(optionally) RPCs per op. `tools/scorecard_analyze.py` re-derives every
published number from the raw files. `tools/scorecard-relay.cpp` is the
delay relay; the scorecard compiles it into its scratch dir with
`g++ -O2 -pthread` when `--added-rtt-ms` is used. It is not in the Makefile.

## Run it

Loopback quick pre-check (about 5 minutes; server, client and export on this
host over 127.0.0.1, export on /dev/shm):

    python3 -B tools/scorecard.py --loopback --profile quick --rounds 2 --arms vb,local
    python3 -B tools/scorecard_analyze.py --verify RUN_DIR

Lab battery. Run on the client host (iml310); the server-side agent runs on
iml39 over ssh:

    python3 -B tools/scorecard.py --server-host iml39.nyp-lab.ms.com --server-ip 10.253.3.139 \
        --profile full --rounds 5 --arms vb,ssh373,ssh377x4,local --diagnostic

Useful options:

- `--export-root /var/tmp` puts the export on the server's disk (XFS on the
  lab hosts) instead of tmpfs. `--local-root` does the same for the client's
  mountpoints, token and `local` arm (default /dev/shm).
- `--cold-server-cache` evicts the read cells' backend files before each
  trial (see below).
- `--added-rtt-ms 1,5,20` adds `<arm>@rttNms` arms through the delay relay.
- `--diagnostic` adds one instrumented round for RPCs per op.
- `--cells ls-l,meta` runs a subset; `--set ls_files=20000` overrides one
  profile size; `--warmup N` (default 1) sets unmeasured warmup rounds.
- `--client-bin`/`--server-bin` (default `build/`) select the binaries. Both
  are copied into the private run roots before use and hashed there.
- `--out DIR` sets the run directory; the default is
  `$TMPDIR/vbaurfs-scorecard/<utc>-<mode>-<profile>`.

Exit status is 0 only if the run completed and every trial passed.

## Arms

|Arm|What it is|
|---|---|
|`vb`|`vbaurfs-client` with default flags plus `--vb-extra`.|
|`vb:name=X:--flag:--opt=v`|A named vb arm (`vb-X`) with extra flags, for same-binary A/B arms. Several may be given.|
|`ssh373`|Toolroot SSHFS 3.7.3, default options.|
|`ssh377x4`|Toolroot SSHFS 3.7.7 with `max_conns=4`.|
|`local`|A directory on the client host's `--local-root`; no FUSE, no network. A ceiling only.|
|`<arm>@rttNms`|The same arm through the relay with N ms of added RTT (N/2 ms each way).|

All SSHFS arms use `-o BatchMode=yes,default_permissions,idmap=user`. In
loopback mode the SSHFS target is `localhost`, else this host's FQDN; if
`ssh -o BatchMode=yes <target> true` fails for every candidate, the SSHFS
arms are skipped and the reason is recorded in `skipped_arms`. In remote mode
the target is `--ssh-target` (default `--server-host`).

Through the relay, SSHFS runs
`-p PORT -o HostName=127.0.0.1 -o HostKeyAlias=<target> -o ssh_command=ssh -oGSSAPIServerIdentity=<target>`.
ssh still authenticates the real host (its key via `HostKeyAlias`, Kerberos
via `GSSAPIServerIdentity`), but the TCP stream goes through the relay to
port 22 of the server host. SSHFS 3.7.x passes `HostName` and `HostKeyAlias`
through to ssh; `ssh_command` adds the GSSAPI option it does not know.

## Cells

Every trial gets a fresh mount (cold client cache) and a fresh directory
`tNNNNN` in the export with freshly created files. The directory is removed
after the trial. Arms are interleaved within each round, and the order rotates
and reverses from round to round.

|Cell|Workload|Rate|Integrity check|
|---|---|---|---|
|`seq-write-1`|fio, 1 job, 1 MiB `write`, psync, `end_fsync=1`|MiB/s|backend size|
|`seq-write-4`|4 jobs, separate files, same as above|MiB/s|backend sizes|
|`seq-read-1`/`-4`|fio `read`, 1 MiB, psync, `direct=0`, files pre-created on the backend|MiB/s|fio byte count|
|`rand-read-4k-qd1`/`qd32`|fio `randread`, 4 KiB, libaio, `direct=1`, fixed `number_ios`|IOPS|fio I/O count, depth reached|
|`rand-write-4k-qd1`/`qd32`|fio `randwrite`, 4 KiB, libaio, `direct=1`, `verify=crc32c` headers|IOPS|backend size plus a `verify_only` replay of every written block on the server host|
|`append-16k`|python, `O_WRONLY|O_CREAT|O_EXCL|O_APPEND`, 16 KiB writes, then `fsync`, then `close`|MiB/s|backend sha256 of tagged records|
|`meta`|python, N files: create, stat, rename, unlink phases|ops/s (4N ops)|directory empty|
|`ls-l`|N empty files created on the backend; fresh mount; `scandir` plus `lstat` of every entry|entries/s|entry count|
|`untar`|extract a deterministic tarball of N small files (0-16 KiB, 32 dirs), then `syncfs`|files/s|backend tree digest|

Random cells pre-create a file (default 64 MiB quick, 1 GiB full) and use a
fixed `--randseed`, so every arm does the same offsets. Python cells run in a
subprocess, so a hung mount cannot hang the driver.

Rate definitions:

- fio cells: `io_bytes` or `total_ios` divided by fio's group `runtime`. For
  `seq-write` the runtime includes `end_fsync`. The fio process wall (setup and
  file layout included) is published as `wall_s`.
- `append-16k`: bytes divided by open-to-close time (open, writes, fsync,
  close).
- `meta`: total ops divided by the total of the four phases.
- `ls-l`: entries divided by the time from opening the directory to the last
  `lstat`.
- `untar`: files divided by the time from the `tar` start to the end of
  `syncfs`.

Python cells also publish per-phase rows named `CELL/PHASE`:
`append-16k/{open,write,fsync,close}`, `meta/{create,stat,rename,unlink}` and
`untar/{extract,syncfs}`. A phase timed as one span per trial (append
open/fsync/close, untar extract/syncfs) has unit `span`: only `wall_s` is
published, with no rate or percentiles.

## Columns (`cells.csv`, `scorecard.md`)

Each row is one arm x cell. Medians use the measured, uninstrumented trials
that passed.

|Column|Meaning|
|---|---|
|`n`|Trials in the medians.|
|`rate_median/min/max`|Rate across rounds, in `unit`.|
|`p50/p95/p99_us`|Median across rounds of each trial's percentile. fio cells use fio completion latency (`clat`, all jobs pooled by `group_reporting`). Python cells use nearest-rank percentiles of per-call latencies: `os.write` for append, each call for `meta`, `lstat` for `ls-l`. `untar` has none.|
|`wall_s`|fio process wall, or the python cell's timed span.|
|`cpu_client_s`, `cpu_server_s`|Daemon CPU (utime+stime) during the workload, from `/proc/PID/stat` sampled just before and just after it.|
|`cpu_*_per_unit`|CPU seconds per GiB (byte cells) or per 1000 ops (op cells); `cpu_total_per_unit` is client+server.|
|`cpu_relay_s`|Relay CPU in RTT arms; it is not counted in the client total.|
|`peak_rss_*_mib`|Max over rounds of VmHWM summed over the sampled processes. The client is a fresh process per trial. The vbaurfs server's VmHWM is reset before each trial through `/proc/PID/clear_refs` (`server_hwm_reset` in the trial). SSHFS processes are fresh per mount; the sshd session's VmHWM cannot be reset by the user.|
|`rpc_per_op`|From the `--diagnostic` round only, and blank otherwise. The sum of `client.rpc.*.requests` in the client's unmount-time metrics dump, minus a mount+unmount-only baseline dump of the same arm, divided by the cell's ops. `rpc_detail` lists the busiest opcodes per op. The round is instrumented (`VBAURFS_METRICS=1`), so never use its timings.|
|`errors`|Failed trials; see the `## Errors` section.|

Which processes count as which side:

- vb arms: the `vbaurfs-client` PID we started, and the `vbaurfs-server`
  PID the agent started.
- SSHFS arms, client side: the `sshfs` PID plus every `ssh` process of this
  uid whose argv contains the mount's marker path.
- SSHFS arms, server side: each mount runs `-o sftp_server=<root>/sftp-<trial>`.
  That path is a symlink to the host's `sftp-server`, unique per mount.
  The agent finds every process of this uid whose `argv[0]` equals that path
  (one per `max_conns` connection), plus the `sshd-session`/`sshd` parent of
  each. The unprivileged per-session sshd process does the crypto and network
  I/O, so it belongs to the SSHFS server-side cost. All of this needs only
  `/proc/PID/stat`, `status` and `cmdline` of your own processes.
- `local`: no daemons, so the CPU and RSS columns are blank.

## Cold server cache

`--cold-server-cache`: before each read cell's mount, the agent runs
`fdatasync` and `posix_fadvise(POSIX_FADV_DONTNEED)` on every pre-created
file. It records `mmap`+`mincore` residency before and after in the trial's
`eviction` field, and the scorecard prints the totals. tmpfs pages cannot be
dropped (resident after = resident before), so a real cold arm needs a disk
export: `--export-root /var/tmp` (and `--local-root /var/tmp` for the local
arm).

## Delay relay

`scorecard-relay --listen 127.0.0.1:0 --target HOST:PORT --delay-us N`.
Each accepted connection gets its own upstream connection. Each direction is
an ordered FIFO of received chunks stamped `arrival + N`; a chunk is written
only when due. Per-worker epoll plus one absolute `timerfd` means no sleep
blocks other connections or the opposite direction. At `N = 0`, chunks go
straight through. Reads stop while a direction holds 64 MiB in flight
(`--max-queue-bytes`), which is the only throughput cap. The relay gets
`PR_SET_PDEATHSIG`, so it dies with the scorecard.

With `--added-rtt-ms`, the scorecard first calibrates the relay against a
TCP echo/stream peer that the agent runs on the server host. For each RTT and
for 0 ms it measures:

- the 8-byte ping-pong median RTT, direct and via the relay;
- the single-stream download rate, direct and via the relay.

The results are in `relay_calibration` and the `## Relay calibration` table.
Loopback reference on ivapp1553610 (one stream, `build/tcp-throughput`):
4795 MiB/s direct, 1988 MiB/s down / 1746 MiB/s up through the relay at 0 ms,
and 1305 MiB/s at 5 ms. Treat RTT-arm throughput above about 1.3-2 GiB/s
per stream as relay-bound.

## Outputs

`RUN_DIR/` contains:

- `results.json` - every trial (raw file path, `/proc` samples, checks,
  unmount report, derived numbers), environment (hostnames, kernels,
  loadavg, CPU, binary sha256 of client/server/fio/libaio/sshfs/relay, git
  HEAD, tar/ssh versions), each vb arm's effective `--dump-config`, mount
  lines from `/proc/self/mounts`, the server's `--dump-config` and argv, round
  orders, relay calibration and the teardown report.
- `cells.csv` and `scorecard.md` - the summary.
- `raw/` - fio JSON or python per-op JSON per trial.
- `metrics/` - diagnostic metrics dumps.
- `logs/` - client, relay and agent logs.

`scorecard_analyze.py --verify RUN_DIR` re-derives every trial from `raw/`,
the samples and `metrics/`. It rebuilds `cells.csv` and `scorecard.md`, checks
ASCII, and exits 1 on any mismatch. `--render RUN_DIR` rewrites both summary
files from `results.json`.

`scorecard_gate.py RUN_DIR CANDIDATE [--baseline vb] [--placebo vb-placebo]`
prints the paired adoption-gate table for a run with a candidate arm (for
example `vb:name=rt32:--fuse-read-threads=32`) and a same-flags placebo arm
(`vb:name=placebo`): per cell and RTT, the median of the per-round
candidate/baseline rate ratios, how many rounds favor the candidate, the
placebo's ratio and range, and both arms' median p99.

fio runs with its working directory in the run's private scratch (client)
or root (server), so `--verify` state files never land in the caller's
directory; teardown removes both.

## Teardown

The driver handles SIGINT, SIGTERM and SIGHUP; every exit path runs teardown.
Teardown:

1. Unmounts each owned mount (`fusermount3 -u`, retrying while busy, then
   `-uz` after 15 s).
2. Waits for the daemon, and signals it only if its `/proc/PID/exe` still
   matches.
3. Stops the relays.
4. Sends `shutdown` to the server agent.
5. Removes the private client roots, never while anything under them is
   mounted.

The agent stops the vbaurfs server by its recorded PID after checking
`/proc/PID/exe`, then removes its private export root. It also tears down
when its stdin closes, on SIGTERM/SIGHUP/SIGINT, and when it is reparented
(its ssh session or local driver died). The server runs under
`setpriv --pdeathsig TERM`, so it dies with the agent even if the agent is
SIGKILLed. The `teardown` record in `results.json` reports what was removed.

Run only one battery per host pair at a time; concurrent batteries distort
each other's numbers.

A SIGKILLed driver cannot run its own teardown. The agent still sees stdin
EOF, stops the server and removes the export root. The mount daemons and the
relay die through `PR_SET_PDEATHSIG`. What remains is the client-side
`<local-root>/vbaurfs-scorecard-client.*` directory (client binary copy,
token, empty mountpoints) and the empty `vbaurfs-scorecard-local.*` export;
this was observed on loopback. Remove them after checking `/proc/self/mounts`.
