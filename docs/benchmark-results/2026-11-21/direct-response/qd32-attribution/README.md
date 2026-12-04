# Direct-response QD32 attribution evidence

This bundle preserves the earlier shared-root QD32 attribution experiment: four interleaved pairs, eight cases, and 80,000 completed 4 KiB random reads. It is separate from the tmpfs-validation work and from the completed 14-opcode engagement evidence.

## Reports and raw inputs

- `interleave-read-attribution.json` is the final corrected machine-readable report.
- `interleave-read-attribution.md` is the final corrected human-readable report.
- `raw/complete-comparison/artifacts/` contains all 48 fio, metrics, trial-order, and runtime inputs recorded by the report's SHA256 manifest.
- `raw/complete-comparison/run/` contains the eight server-metrics copies used for artifact/run byte-identity checks.

Original absolute paths are retained only as historical provenance. The verifier resolves packaged raw inputs relative to this directory and does not use those original paths as inputs. No token file, private key, export/work fixture, or build product is included. Runtime argv may contain historical token pathnames, but no credential contents.

## Execution order

Order is derived independently for every pair by sorting the two qd32 `trial-order.jsonl` records by `start_epoch_ns`:

1. base -> candidate
2. candidate -> base
3. base -> candidate
4. candidate -> base

## Interpretation boundaries

Backend pread means have large variability and outliers; means must not be confused with maxima or added to direct-send means to predict serial QD32 throughput. Direct-send means cover all direct response opcodes and are not necessarily all cryptography. These results do not establish a universal direct-response speedup or completion of all 17 metrics. The independent tmpfs replay was pending when the preserved report was written and is not part of this bundle.

## Verification

From this directory:

```sh
python3 verify.py
sha256sum -c SHA256SUMS
```

`verify.py` checks all raw report hashes, paired case assignment, fio correctness and counts, metrics and unit conversions, direct-frame behavior, runtime bindings, artifact/run identity, snapshot timing, and timestamp-derived execution order. `SHA256SUMS` covers every bundle file except itself.
