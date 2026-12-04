# Broader workload and protocol closeout: 2026-11-21

This bundle supplements [Network Filesystems: Performance and Linux Filesystem
Semantics](../../../network-filesystem-comparison.md). It is separate from the
original comparison and from the two-leg direct-response validation listed in
the repository README. It does not merge results from those independent
experiments or establish universal performance dominance.

The [later current-client validation](../current-client-validation/README.md)
repeats the byte-identical workload definition with the rebuilt overlap-corrected
client and a hash-matching server. It is a separate observational rerun, not an
isolated performance A/B of that correction. The outcome descriptions and table
below belong to the preserved earlier batch. For that later run, SSHFS has four
higher medians and vbaurfs three; its raw receipts and explicit QD32 variability
are retained in the new bundle. Do not cite the earlier two-loss summary as the
current-client result.

## Scope and outcomes

- `discovery-v3-summary.json` summarizes seven additional workloads, three
  measured repetitions per arm, and 147 measured runs after excluding warm-ups
  and capability checks. The archived reference actually selected the minimum
  median across all four SSHFS arms on all seven workloads, although it was
  labeled strongest. The [reference correction](discovery-v3-reference-correction.json)
  redoes that selection as the literal maximum while preserving every raw
  measurement and the original summary byte-for-byte; the parent table uses
  that corrected reference. The derived [source and workload
  provenance](discovery-v3-provenance.json) records the measured pre-overlap-fix
  client/source identities, the separate later fixed client, all three-run
  ranges, and the exact single-job QD1/QD32 definitions. All 42 corresponding
  FIO receipts contain one job with error zero. These workload timings are not
  a performance A/B of the ordering correction.
- Two of those seven workloads still favor SSHFS: append and QD1 4 KiB random
  write. The complete seven-row result is in the parent report; it is not a
  universal win/loss count.
- `discovery-v3-results.tar.gz` preserves the raw result input directory (550
  archive entries) rather than only its medians. Authentication-token files and
  transient mount/export fixtures are excluded.
- `closeout-source.tar` (193 archive entries) preserves the actual working
  source snapshot used for this closeout, including uncommitted changes. Its
  SHA-256 is recorded in `source-identity.txt`. A Git commit ID alone is not
  sufficient to identify this source.
- `vbaurfs-client` and `vbaurfs-server` are the exact rebuilt binaries whose
  hashes are in `binary-identities.txt`. They are evidence binaries, not a
  promise of portable deployment to a different host/toolchain.

## Deferred-write ordering regression

The new regression uses a separate mount with a 4 KiB coalescing threshold,
opens files before pausing server responses, and then checks overlap and
non-overlap behavior. Overlap must wait for the earlier in-flight response;
a disjoint write does not have to wait. It resumes paused responses and checks
fsync and ordered readback, not just return values.

`baseline.log` records the pristine implementation's red witness:

```text
FAIL: overlap: return-before-response=True, expected False
```

`candidate.log` and `main-integrated.log` record its correction by checking the
complete buffered interval against in-flight write ranges with overflow-safe
ordered differences. `client.cpp.diff` preserves the exact source delta and
`test-deferred-write-error.sh.diff` preserves the fixture delta. The disjoint
fast path and deferred-error delivery tests remain green.

`vbaurfs-client.pristine` preserves the negative-control binary, and
`client-hashes.sha256` records the pristine-versus-fixed pair. Checksum/identity
paths use this bundle, so they remain useful after scratch cleanup.

The full FUSE/POSIX gate also passed its 32 x 16 MiB and 32 x 64 KiB
two-mount append schedules with complete per-writer and size checks.

## Protocol controls: what they do and do not establish

`sftp-write-ack-4k.json` is a single-outstanding OpenSSH SFTP protocol-v3
4 KiB sequential write/status acknowledgement measurement from `iml310` to
`iml39`, with no FUSE layer. It records 4,096 measured replies plus 64 real
warm-up writes. Every reply was checked, the server exited normally, and final
size plus SHA-256 verified all 17,039,360 resulting bytes. An independent
package replay recomputed the hash and sample count successfully.

`tcp-echo-4k.json` is a distinct TCP echo control: 4,096 measured 4 KiB
requests and verified 8-byte replies, plus 64 warm-ups. It is not a filesystem
protocol or a persisted-file operation. Both controls explicitly indicate that
their measurements are not FIO-throughput substitutes.

The initial SFTP attempt from a different frontend path is deliberately not
part of this package's comparable result. It verified writes but did not match
the benchmark controller/network path.

No claim is made that these controls isolate the complete append or QD1
random-write deficits. They do not cover equivalent packet framing, FIO state,
random offsets, FUSE delivery, or an SSHFS mount's complete I/O lifecycle.
Inferring a single server or network bottleneck from subtracting timings from
different hosts/processes would likewise be invalid. Queue wakeups and sender
handoffs remain plausible contributing costs, not demonstrated single causes.

## Test status and failed attempt disclosure

`unit-and-posix-gate.log` is a fresh `make -j16 check` run on this exact source.
It exited 0. Its full POSIX summary was **21 OK, two documented gaps, zero
unverified**: the legacy direct-I/O mmap case (`P01`, with default mmap passing
separately) and the documented `FUSE_POSIX_ACL` limitation (`PL3`). The test
script explicitly accepts those two documented gaps and rejects any other gap
or unverified verdict.

`not-passing-concurrent-posix-attempt.log` is retained as a failed, differently
rooted concurrent invocation: **12 OK, two documented gaps, eight unverified**,
exit 1. It is not counted as verification and does not turn unverified cases
into passes. Its cause is not asserted without retained evidence. Do not run
concurrent FUSE validation suites and assume their results are independent.

`owned-resource-audit.txt` records the completed audit on `iml39`, `iml310`,
and the frontend. It contains no exact vbaurfs-server/client or SFTP-server
matches, no matching campaign paths, and no owned mount entries; UID 340883
was the test owner. This is a point-in-time audit, not a claim that other users
had no activity. `bounded-runtime-logs.tar.gz` preserves 23 small entries from
the bounded source probes, excluding transient export/mount data and tokens.

## Replaying the protocol probes

These commands are for the retained private lab topology. The output directory
must be visible from the frontend and `iml310`. Run the TCP controller on the
frontend (it starts its client and server on the lab hosts), then run the SFTP
controller on `iml310`. The scripts terminate their own subprocesses and remove
the SFTP fixture.

```sh
out="$(mktemp -d "${TMPDIR}/vbaurfs-protocol-replay.XXXXXX")"
cp probe_tcp_echo.py probe_sftp_ack.py "$out/"
python3 "$out/probe_tcp_echo.py" 4096 > "$out/tcp-console.txt"
ssh -T -o BatchMode=yes -o ConnectTimeout=5 iml310.nyp-lab.ms.com \
  "env VBAURFS_PROBE_DIR=$out python3 -" \
  < "$out/probe_sftp_ack.py" > "$out/sftp-console.txt"
```

To replay the source build on this host/toolchain, use a fresh extraction and
run the full gate serially:

```sh
src_root="$(mktemp -d "${TMPDIR}/vbaurfs-closeout-source.XXXXXX")"
tar -xf closeout-source.tar -C "$src_root"
make -C "$src_root" -j16 check \
  LDLIBS_COMMON='/ms/dist/mstk/PROJ/rhdevtoolset/14.0-rhel9-1/.exec/@sys/lib/gcc/x86_64-redhat-linux/14/libatomic.a -lrt -pthread'
```

See [`source-identity.txt`](source-identity.txt) and the
[test log](unit-and-posix-gate.log) for the captured source/toolchain bindings.

`admits overlap=false` is an admission-order outcome, not a stable storage
acknowledgement guarantee.

## Integrity

Every regular file in this directory except `SHA256SUMS` is listed in the
manifest. Verify with `sha256sum --check SHA256SUMS` from this directory. No
commit was created by this closeout.
