# Direct-response engagement evidence

## Scope

This bundle records a real mounted metadata workload against the source-bound
`direct01-engage` server. It proves that eligible small-payload responses took
the direct response path in that workload. It does **not** establish a
throughput improvement or imply that every response in another workload used
the direct path. Responses above the 64 KiB direct-payload limit are outside
this claim.

The full comparison used `metrics=0`. This separate engagement used
`metrics=1`; its timings must not be substituted for either configuration's
throughput results.

## Observed execution

| Quantity | Value |
|---|---:|
| Operation types observed | 14 |
| Dispatched requests | 37,786 |
| Direct response sends | 37,773 |
| Queued responses | 13 |
| Metadata payloads verified | 2,000 / 2,000 |

`server.response.direct_send_ns` has 37,773 observations, matching the number
of direct response sends. All 13 queued responses were GetAttr responses:
21,538 GetAttr requests = 21,525 direct responses + 13 queued responses. Every
response for each of the other 13 operation types was sent directly.

The snapshot timestamp is `1795255928336167458` ns. The measured metadata
trial ended at `1795255925913731370` ns, so the snapshot was written
`2422436088` ns after that trial ended. The metadata receipt reports `ok`,
2,000 files in 40 directories, and 2,000 verified payloads.

The executed server binary SHA-256 was:

```
7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff
```

The server identity is also retained in `raw/runtime/server-hashes.txt` and
`raw/runtime/server.argv`.

## Metrics-copy resolution

The harness attempts to copy the server metrics before teardown. At that point
this run's at-exit snapshot did not yet exist, so the copy failed and left the
unmodified marker file `raw/server-metrics.unavailable`.

The cleanup path then waited for the server to exit and attempted the copy
again. Its final record is `raw/cleanup-final.txt`, containing:

```
cleanup_complete label=direct01-engage
```

That record was copied from `run/direct01-engage/cleanup.txt`. It is not inside
`raw/runtime/`, because the harness copies the runtime directory into the
artifact tree before executing the cleanup trap.

Both copies below are independently preserved in this bundle:

- `raw/server-metrics.csv`: the harness-preserved copy.
- `raw/server-side-metrics.csv`: a subsequent stream read directly on iml39
  from `run/direct01-engage/server-metrics.csv`.

They are byte-identical, 6,233 bytes, with SHA-256:

```
141679ff63f3a38c01d2c30dafed8adb232267cbc7bd2d92e4098b3f5a5c8ff2
```

The stale first-attempt marker is therefore not evidence that the preserved
snapshot is missing, partial, or from an earlier run. No raw marker or receipt
has been edited to remove it.

## Verification

From this directory:

```sh
python3 analyze.py .
sha256sum --check SHA256SUMS
```

`analyze.py` checks the raw counter identities, operation coverage, snapshot
ordering, metadata payload assertions, cleanup record, and the two metric
copies. It writes `analysis.json` mechanically. No token file is included.
