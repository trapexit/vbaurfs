# Buffered large-write source isolation (2026-11-23)

This study investigates the legacy client's approximately 270 MiB/s buffered
1 MiB sequential-write ceiling. It is a source-attribution study, not a new
filesystem championship. It does not replace or reinterpret the separately
dated vbaurfs/SSHFS, NFS, Samba, or tmpfs comparisons.

All 21 retained cases wrote exactly 2 GiB and read exactly 2 GiB back through
the mount with FIO `verify=crc32c`, `verify_fatal=1`, and nonzero job/process
failure checks. FIO options, byte counts, source identities, FUSE delivery,
coalescing, and applicable retry counters are checked by
[`validate.py`](validate.py). Its five in-memory negative controls all fail
validation when injected. See [`validation.log`](validation.log) and
[`validation.exit-status`](validation.exit-status).

## Conclusion

The slow legacy path is not caused by client write coalescing. Both legacy and
current clients make 2,048 logical 1 MiB `WriteFH` requests for a 2 GiB run,
ignoring rejected-and-reissued requests. The legacy client, however, receives
524,288 4 KiB FUSE write callbacks. Two separate client-side effects combine
with legacy server admission:

1. Without `FUSE_CAP_BIG_WRITES`, the client receives 4 KiB callbacks rather
   than the requested 1 MiB callbacks. Raising that capability alone does not
   remove the large metadata-driven settle waits.
2. Remote restricted-xattr queries encounter the old whole-handle settle
   behavior. Answering those missing privilege/setid-related attributes locally
   avoids a round trip which cannot supply file contents, and removes the long
   settle signature. Existing real-read settlement and write-order/error rules
   are not removed by this experiment.
3. The original legacy server exclusively serializes concurrent positioned
   writes, even without an active append. A serialized run naturally does not
   encounter that gate. Concurrent runs do, so an earlier claim that this gate
   was irrelevant was wrong. The later shared-participation implementation
   removes that unnecessary exclusion; active append ordering still has its
   explicit gates.

The current client has big-write and local-restricted-xattr handling already.
Its measured server removes the legacy exclusive positioned/positioned conflict.
The server-only exclusive-admission control below proves that the remaining
legacy-server effect is real rather than an artifact of different clients.

## Measured configurations

The original legacy and current protocol versions are incompatible. They were
kept on matching peers, not silently cross-connected. The named variants were
built from the exact archived source and patches in [`source/`](source/).

The legacy client source SHA-256 is
`199e483de71f57d1bc3d103c440ff9cf660ec0b7313d2f425021ab928ed4720b`;
the legacy server source is
`8ced66dae7aec22c3c1a3b37c6d257091c6d67483b5a6a66938e84d67ca2c67d`.
The measured current client/server sources are respectively
`ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f` and
`cac98e8137cd00ad92ddab408ff10145c66369a0f8ff8ca790e3364d6fa170cf`.
These identify a particular measured working source, not an inferred Git tag.
The offline verifier independently checks those pins, both source archives,
and the executable identities.

All large-transfer experiments used one synchronous FIO job, `bs=1m`,
`size=2g`, `direct=0`, and `end_fsync=0`. The server and client roles were
`iml39` and `iml310` respectively on the lab LAN, with memory-backed private
exports. Rates below are MiB/s (bytes divided by 1048576), from FIO's
`write.bw_bytes`; each value is one measured execution. Medians are descriptive
three-observation medians, not confidence intervals or paired significance
statistics.

| Client/server configuration | R1 | R2 | R3 | Median | Median / legacy |
|---|---:|---:|---:|---:|---:|
| Original legacy pair, no change | 283.539 | 271.510 | 263.070 | 271.510 | 1.000x |
| Current matched pair | 1272.840 | 1267.327 | 1266.543 | 1267.327 | 4.668x |
| Legacy server; big writes only | 468.435 | 468.650 | 516.389 | 468.650 | 1.726x |
| Legacy server; local restricted xattrs only | 440.904 | 433.806 | 433.990 | 433.990 | 1.598x |
| Legacy server; big writes plus local restricted xattrs | 909.414 | 915.103 | 955.224 | 915.103 | 3.370x |
| Identical current client; legacy exclusive-admission server control | 897.852 | 855.472 | 845.233 | 855.472 | 3.151x |

The two client-change row is the explicitly archived **legacy-client**
experimental variant, not the current client. It uses
`big-write-only.patch` followed by `local-xattr-on-big-writes.patch`, or the
equivalent cumulative `combined-client.patch`, against the original legacy
client. It is not a post-hoc claim of source identity with the current tree.

## Direct mechanism evidence

`client.write.fh.accepted_bytes` counts bytes delivered by FUSE callbacks;
`client.write.async_bytes` counts logical coalesced writes. These are different
layers and must not be conflated. All non-counter-probe entries below have
three measured executions.

| Configuration | FUSE payload per callback | Client WriteFH RPC count | Mean in-flight depth by rep | Mean getxattr latency by rep | Mean in-flight wait by rep |
|---|---:|---:|---:|---:|---:|
| Original legacy | 4096 B | 2048, 2048, 2048 | 1.000, 1.000, 1.000 | 1293.100, 1421.151, 1181.523 us | 1301.070, 1430.282, 1189.264 us |
| Big writes only | 1048576 B | 2048, 2048, 2048 | 1.000, 1.000, 1.000 | 1253.091, 1286.995, 1117.104 us | 1260.847, 1295.979, 1124.492 us |
| Local restricted xattrs only | 4096 B | 2048, 2049, 2049 | 1.000, 1.0034, 1.0044 | 0.250, 0.242, 0.241 us | 0.962, 0.878, 1.138 us |
| Both client changes, legacy server | 1048576 B | 2287, 2251, 2256 | 2.8516, 2.9185, 2.8882 | 0.217, 0.217, 0.219 us | 1.066, 0.988, 0.946 us |
| Current matched pair | 1048576 B | 2048, 2048, 2048 | 3.1826, 3.4404, 3.1445 | 0.579, 0.356, 0.402 us | 1.393, 1.542, 1.380 us |

The WriteFH RPC counts include rejected/reissued calls. The validated count of
accepted logical writes remains 2048 in every case. The local-xattr-only trials
still show one rejected/reissued request in two of three repetitions. Their original server does not register the later gate
counter, so that missing counter is not represented as an observed zero.
`legacy-serial-control` is specifically an uninstrumented serialized comparator,
not a positive counter experiment.

This workload caused about 2,064 client xattr calls in the legacy runs. This
report does not claim a kernel-stack profile of their origin. Counters measure
actual client latency and in-flight state; no fixed sleep duration is inferred
by subtracting unrelated benchmark times.

## Counter and negative controls

### Legacy server: serialized versus concurrent

The serialized instrumented control entered the original write-gate site 2,048
times. The combined-client instrumented control entered it 2,391 times, because
343 WriteFH requests were rejections/retries in addition to the 2,048 logical
writes.

| Control | Client RPC count | Extra RPCs | Client synchronous reissues | Instrumented server counter |
|---|---:|---:|---:|---|
| Serialized old client/server | 2048 | 0 | 0 | gate entries=2048; no busy observation |
| Combined-client probe | 2391 | 343 | 343 | gate entries=2391; busy=343 |

These controls make two distinct points: the serialized case does not encounter
concurrent-write exclusion, but the concurrent case does. `legacy-entry-control`
is the instrumented serialized positive control; `combined-gate-counter` is the
matching concurrent control. Their isolated counter-instrumented bandwidths are
not mixed into the performance medians.

### Current client, deliberately exclusive server

A second control starts with the current server and makes only the archived
server-side positioned-write exclusive-admission/counter change. It does not
introduce an arbitrary fixed delay. Its client SHA-256 is
`3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`,
identical to the current control build's client. The server source differs.

For repetitions 1, 2, and 3 respectively:

- `server.write.retry_before_write` is 340, 419, and 383;
- the excess of client WriteFH requests over 2048 is 340, 419, and 383;
- `client.write.remote_sync_request_bytes` count is 340, 419, and 383.

Thus both direction of causal reasoning agree: server rejection produces an
extra client RPC and the corresponding synchronous reissue. The default current
pair has no such retry observations. This is not merely a comparison of two
unrelated wall-clock rates.

## Semantics and regression checks

The client experiments retain real-read settlement, overlap ordering,
independent disjoint-write completion, and deferred write errors. The local
restricted-xattr response is not treated as permission to answer reads from
stale data, discard payload bytes, or turn asynchronous completion into a
storage-durability acknowledgement.

[`source/focused-regression.log`](source/focused-regression.log) records 12
passing focused checks against the unchanged current client/server binary pair:

- reader visibility with the writer still open;
- close, later-write, and fsync delivery of asynchronous EFBIG;
- waiting and ordered readback for overlapping writes;
- independent completion and correct readback for disjoint writes;
- waiting, fsync, and correct readback for O_SYNC and O_DSYNC.

Its final teardown reports both clients and server reaped with no fixture mount.
The recorded command exit status is zero in
[`source/focused-regression.exit-status`](source/focused-regression.exit-status).
The exact executable and staged harness identities are in
[`source/focused-regression-inputs.sha256`](source/focused-regression-inputs.sha256).
The only staged-harness-only modification changes temporary-wrapper placement
to `${TMPDIR:-/tmp}`; that one-line path change is preserved in
[`source/patches/focused-test-tmpdir.patch`](source/patches/focused-test-tmpdir.patch)
and is not a product-source edit.

No production source was edited to make these measurements. The source variants
were isolated staging trees, and the evidence is left uncommitted in the user's
working documentation tree.

## Limitations

- This is a buffered, sequential, 2 GiB, memory-backed lab-LAN write test, not
  a physical-disk, fsync-durability, WAN, small-random-write, or CPU-limit
  prediction.
- The full current-versus-legacy difference is not allocated entirely among
  these three mechanisms. The current source includes other changes; this study
  attributes only the isolated variants and the direct counter controls.
- There are three measured executions per main configuration. Rates are
  descriptive observations; counts and source binding carry the main causal
  attribution. Microsecond means are not independent latency distributions.
- Counter probes are a separate observation class. Counter registration in one
  source variant does not retroactively instrument an original server.
- The server-exclusive control deliberately restores an adverse admission rule;
  it is not a proposed production patch and does not remove ordering guarantees.
- No claim is made about Samba, NFS, SSHFS, other current write paths, or every
  append/overlap/access pattern. The focused suite covers the listed cases, not
  every possible second-reader, cache-invalidation, or server-failure timeline.

## Package contents

- `raw/`: 21 preserved cases, including FIO JSON, process status, client and
  server metrics, effective role configuration, argv, logs, and lock files where
  produced. Authentication-token contents and multi-gigabyte verify-state files
  are intentionally not included.
- `source/legacy-source.tar.gz` and `source/current-source.tar.gz`: buildable
  product/test/tool source with build outputs excluded.
- `source/runtime-inputs.sha256`: exact executable identities, including the
  identical current/client-control hash. Focused-build receipts are beside it.
- [`source/per-arm-input-hashes/`](source/per-arm-input-hashes/): all 17
  per-arm and probe identity manifests, preserving each phase's exact source
  and executable bindings, including the big-write, combined-client, and
  instrumented counter-server variants.
- [`source/control-source/`](source/control-source/): the standalone flag-only
  client source and the preserved instrumented client/server sources. The
  phase-specific input manifests are authoritative when sequential counter-probe
  edits produced different source and executable identities.
- `source/patches/`: surgical client/server/control changes, with original
  staging paths retained in headers for provenance.
- `harness/`: the exact staged run wrappers and shared driver. Their original
  absolute paths, hosts, external-tool root, and backend are invocation records,
  not a claim that the bundle is a relocatable one-command benchmark.
- `validate.py`: Python-standard-library-only offline verifier. No mounts,
  network access, or production source tree are needed.
- `SHA256SUMS`: hashes of every other file in this bundle, excluding itself.

## Reproduction

### Offline validation

From this directory:

```sh
python3 validate.py
python3 validate.py --self-test
( cd . && sha256sum --check SHA256SUMS )
```

The verifier checks both complete 2 GiB transfer directions, source/binary
identities, FUSE granularity and payload totals, settle signatures, RPC/retry
relationships, and positive/negative counter controls. The injected cases test a
short verification read, a wrong FUSE size, a missing gate-entry counter,
removed server busy accounting, and removed client sync accounting. They never
modify the stored raw files.

### Rebuilding the source variants

The harness requires an `iml310` controller and an `iml39` server in the original
lab environment. The following commands rebuild the source/recipe layer; they
are not a claim of a cross-version, cross-toolchain reproducible binary. Review
and replace the preserved external FIO/SSHFS tool root, free ports, backend
path, and mount path in `harness/run-write-cause.sh` before running live tests.
Use fresh, owned private paths, not another session's mount or export.

Run from this bundle directory:

```sh
set -euo pipefail
BUNDLE=$PWD
root=$(mktemp -d "${TMPDIR:?}/vbaurfs-bigwrite-repro.XXXXXX")
mkdir -p "$root/legacy" "$root/current"
tar -xzf "$BUNDLE/source/legacy-source.tar.gz" -C "$root/legacy"
tar -xzf "$BUNDLE/source/current-source.tar.gz" -C "$root/current"

cp -a "$root/legacy" "$root/legacy-big-write-only"
cp -a "$root/legacy" "$root/legacy-local-xattr-only"
cp -a "$root/legacy" "$root/instrumented"
cp -a "$root/current" "$root/server-exclusive-current"
ln -s current "$root/variant"

patch --batch --no-backup-if-mismatch \
  "$root/legacy-big-write-only/src/client.cpp" \
  < "$BUNDLE/source/patches/big-write-only.patch"
patch --batch --no-backup-if-mismatch \
  "$root/legacy-local-xattr-only/src/client.cpp" \
  < "$BUNDLE/source/patches/local-xattr-only.patch"
patch --batch --no-backup-if-mismatch \
  "$root/instrumented/src/client.cpp" \
  < "$BUNDLE/source/patches/legacy-gate-counters-client.patch"
patch --batch --no-backup-if-mismatch \
  "$root/instrumented/src/server.cpp" \
  < "$BUNDLE/source/patches/legacy-gate-counters-server.patch"
patch --batch --no-backup-if-mismatch \
  "$root/server-exclusive-current/src/server.cpp" \
  < "$BUNDLE/source/patches/server-exclusive-control.patch"

# This exact linker override is for the measured RHEL9 lab hosts.
# On another host, resolve the appropriate atomic library explicitly.
for tree in legacy current legacy-big-write-only legacy-local-xattr-only \
            instrumented server-exclusive-current; do
  make -B -j16 -C "$root/$tree" all \
    LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread' \
    > "$root/build-$tree.log" 2>&1
done

# After reviewing fresh host/path/tool settings in the shared driver:
cp "$BUNDLE/harness/"*.sh "$root/"
bash "$root/run-protocol-matched.sh"
bash "$root/run-big-write-only.sh"
bash "$root/run-client-isolation.sh" local-xattr-only

# run-client-isolation.sh and run-combined-busy-probe.sh both use this path.
# Extend the exact flag-only tree after its measurements have completed.
patch --batch --no-backup-if-mismatch \
  "$root/legacy-big-write-only/src/client.cpp" \
  < "$BUNDLE/source/patches/local-xattr-on-big-writes.patch"
make -B -j16 -C "$root/legacy-big-write-only" all \
  LDLIBS_COMMON='/usr/lib64/libatomic.so.1 -lrt -pthread' \
  > "$root/build-combined.log" 2>&1
printf '%s  %s\n' \
  f9881fdc826eea5ff9d1dbbdbd3c1e302b6eea3f574a0f3b6e27ae98187e8372 \
  "$root/legacy-big-write-only/src/client.cpp" \
  40aaf834e75bd5c19ee06a9166d513275e1c29aaf300c7ecb26ca796c5f413f3 \
  "$root/legacy-big-write-only/build/vbaurfs-client" \
  | sha256sum -c -
bash "$root/run-client-isolation.sh" combined
bash "$root/run-server-exclusive-current.sh"

# Counter controls, not alternate timing samples. These are the identities
# from the preserved final instrumented tree and exact recorded toolchain.
printf '%s  %s\n' \
  6ec0898749a4c2dee1221fe0a443ddf338c42e9f70a4745e21e788beb116d8ac \
  "$root/instrumented/src/client.cpp" \
  acd8674175b6ecf423f75c08e640c62f147a7b5be25a917dbd91cfdf5e2ce3b5 \
  "$root/instrumented/build/vbaurfs-client" \
  997aa2ceb61cd575870465ee4e4f338d4ff0325a629a9c514fe233e66c9fc410 \
  "$root/instrumented/src/server.cpp" \
  a3f251eb2cdae853c3187444764d462acac1d150905ebedac44a6fd2d9bc7f1e \
  "$root/instrumented/build/vbaurfs-server" \
  | sha256sum -c -
bash "$root/run-busy-probe.sh"
bash "$root/run-combined-busy-probe.sh"
```

The corrected `source/patches/legacy-gate-counters-{client,server}.patch`
files are applied above to `$root/instrumented`. Both busy-probe wrappers need
that tree; the combined-busy wrapper additionally uses the combined client at
`$root/legacy-big-write-only`. Sequential probe edits retained their distinct
identities in `source/per-arm-input-hashes/`, so compare each regenerated probe
with the manifest for its specific role rather than treating every instrumented
hash as interchangeable. Counter runs are not substitutes for the main,
non-counter-probe performance runs.

For this reproduction correction, fresh disposable builds on `iml310` with
the recorded GCC 11.5.0 compiler and linker input matched all six asserted
source/binary identities above. No additional performance samples were used.

Always verify
actual script paths and process IDs before cleanup, unmount owned FUSE fixtures
before deleting their backing paths, and never use a broad process-name kill.
