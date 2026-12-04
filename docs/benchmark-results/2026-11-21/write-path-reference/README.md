# Matched QD1 comparison against SSHFS 3.7.7 (2026-11-21)

## Scope and result

This separate study compares the final candidate vbaurfs client against two
explicit SSHFS 3.7.7 configurations. It preserves every measured repetition and
does not replace or rewrite any earlier comparison result.

All three arms used the same iml39 export and iml310 client roles, private
tmpfs backing, frozen server, candidate binary, FIO binary and workload shape.
The candidate client hash is
`6ae3b817a772550970778b1e1840365e35ad3fedb8849182cfd68753f3585f2d`, matching
the paired baseline/candidate study and the current-tree final-build receipt.
The exact client and SSHFS hashes are also in `runtime/client-hashes.txt`; the
shared server hash is in `runtime/server-hashes.txt`.

| Arm | Median MiB/s | Observed minimum | Observed maximum |
|---|---:|---:|---:|
| vbaurfs candidate | 149.094 | 130.644 | 161.415 |
| SSHFS 3.7.7, default cache settings | 112.897 | 38.485 | 133.776 |
| SSHFS 3.7.7, uncached metadata configuration | 115.570 | 39.259 | 130.644 |

| Comparison | Median of nine per-repetition ratios | Observed ratio range | vb faster / slower / tied |
|---|---:|---:|---:|
| vbaurfs / default SSHFS | 1.224 | 1.010 to 3.395 | 9 / 0 / 0 |
| vbaurfs / uncached SSHFS | 1.299 | 1.031 to 3.328 | 9 / 0 / 0 |

The ratio of the three arm medians is separately available in `summary.json` as
`ratio_of_arm_medians`: 1.321 against default SSHFS and 1.290 against uncached
SSHFS. It is not the same calculation as the median of adjacent pair ratios
shown above. These are observed ranges, not confidence intervals.

The first repetition is about 40 MiB/s on each SSHFS arm while vbaurfs is
130.644 MiB/s. That observation is retained, not removed. It contributes to the
large maximum pair ratios but is not representative of most SSHFS repetitions.
The smallest pair advantages, 1.010x and 1.031x, are also retained. Nine wins
out of nine therefore do not mean a uniform 20 to 30 percent advantage on every
repetition or under a different host load.

## Exact configurations

Each arm performs one FIO `sync`-engine job with these effective options,
validated from every raw JSON record:

- `randwrite`, 4 KiB blocks, direct I/O, queue depth one;
- 10,000 completed writes into a 1 GiB file extent, exactly 40,960,000 bytes;
- `randrepeat=1`, `norandommap=1`, `buffer_pattern=0x5a`, `end_fsync=0`;
- seed 73000 plus the repetition number;
- zero FIO errors, no reads or trims, zero short or dropped write I/Os, and a
  positive measured write runtime.

Every arm creates a distinct per-repetition file. The two SSHFS arms use the
same pinned SSHFS 3.7.7 binary and the same controlled OpenSSH server endpoint.
They differ in the mounted cache configuration:

| Arm | Relevant mount options |
|---|---|
| `ssh377` | `BatchMode=yes,default_permissions,idmap=user` |
| `ssh377-uncached` | The common options plus `dir_cache=no,dcache_timeout=0,entry_timeout=0,attr_timeout=0,negative_timeout=0` |

The second arm is called uncached metadata in this report because those are
the explicit cache options recorded in its mount command. The name does not
assert that every kernel, transport, or server-side data cache is bypassed.
It is the configuration that produced the strongest QD1 SSHFS median in the
earlier seven-workload closeout, not an arbitrary weaker SSHFS setup.

Odd repetitions run vb/default/uncached; even repetitions reverse the whole
arm order. Each repetition of a pair is therefore adjacent in execution order,
with no other selected workload between it and its reference. This is a matched
observational measurement, not a claim of simultaneous execution or an isolated,
noise-free laboratory.

This run does not add a new matched comparison for SSHFS 3.7.3, `ssh377x4`, NFS,
Samba, a physical-disk export, a WAN, or the fsync-terminating append workload.
Earlier results for those cases remain separate and retain their own limits.
No universal fastest-filesystem claim follows.

## Validation and cleanup

The independent validator requires exactly 27 successful measured trials and
189 explicit records for unselected phases. It recomputes all per-arm medians,
minimums and maxima, each per-repetition ratio, the arm-median ratios, the
alternating order and the complete nine-repetition coverage. A removed raw FIO
record is a failure, not an ignored workload.

| Check | Result |
|---|---|
| Selected measured trials | 27: nine per arm |
| Explicit unselected-phase records | 189 |
| FIO errors | Zero |
| Short or dropped writes | Zero |
| Original cleanup receipt | `cleanup_complete label=disjoint09-qd1-three` |
| Partial-artifact negative control | Rejected with nonzero status; see `negative-control.log` |

The post-exit cleanup receipt is deliberately copied into this directory. It
is not replaced by a synthetic success line. Authentication material is not
retained. Exact FIO and SSHFS executables and the microbenchmark helper expected
by the captured workload script are in `tools/`, with tool hashes and the common
whole-bundle `SHA256SUMS` manifest.

No outlier is silently removed. No placebo range is reused as a confidence
interval, and no result is converted into a general guarantee about every
filesystem, server load, cache policy, or durability requirement.

## Reproduction and links

Run the offline checks from this directory:

```sh
sha256sum --quiet -c SHA256SUMS
python3 verify-only-qd1.py . --include-uncached --verify-only \
  > "$TMPDIR/write-path-reference-verification.txt"
```

`TMPDIR` must name an existing, owned scratch directory outside this bundle.
`--verify-only` recomputes the result and requires both retained summaries to
match; it does not rewrite them. Do not redirect verification output back into
this directory after sealing its manifest. The retained
`offline-verification.txt` is the pre-seal closure log.

The captured invocation, effective configuration, exact scripts, connection
helper, tool versions, raw FIO JSON, trial order and final cleanup record are
under `runtime/` and `receipts/`. Replaying the live measurement requires fresh,
owned private mounts and exports matching those records and the recorded
binary identities. The raw source paths identify where the original run took
place; they are not instructions to reuse an existing production mount.

The related [frozen-baseline/candidate/placebo study](../write-path-paired/README.md)
has its own QD1 and append controls. The broader comparison is in
[Network Filesystems: Performance and Linux Filesystem Semantics](../../../network-filesystem-comparison.md).
