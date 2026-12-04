# Bounded server-wakeup latency experiment: 2026-11-23

## Decision

The proposed bounded multi-worker notification did **not** demonstrate a performance improvement in the controlled QD32 comparison. Its median candidate/baseline ratios were 0.9883 for IOPS, 1.0164 for mean completion latency, and 1.0510 for p95 completion latency. Latency ratios above one and throughput ratios below one are worse for the candidate.

This is a limited-lane result, not proof of a universal regression and not a claim that the behavior-preserving source change is incorrect. It means the measured win required for promotion is absent. The broader baseline's advantages over SSHFS are properties of the pinned baseline build in this fixture, not improvements caused by the candidate.

The current working tree already contained the exact candidate server-source change when compared with the preserved before-source archive. It was left unchanged. The private before/after binaries and source snapshots, rather than a moving working-tree path, are the experimental subjects. No commit was made.

## Actual change

The change replaces a single conditional worker notification with:

```text
min(requests_admitted_in_this_batch, currently_waiting_workers)
```

notifications. It retains one notification attempt for a single waiter and introduces no attempts when none are observed waiting. The complete one-hunk diff is in [bounded-worker-wake.patch](bounded-worker-wake.patch).

## Paired evidence

The [QD32 comparison](qd32-wake-paired/comparison.md) contains all five alternating server-binary pairs. The [machine-readable result](qd32-wake-paired/comparison.json) records both members' server and client hashes, raw receipt hashes, completion statistics, and per-pair ratios. Every case completed 10,000 direct 4 KiB reads using FIO `libaio`, with no job errors, short I/O, dropped I/O, or missing completion samples. Primary pairing had metrics disabled.

The baseline server is `7aaa46a005b538cd9e087cfb20e34852777e4fd9a711aac752725a17150dccff`; the candidate server is `ec44bd24a6b5daa8aadec32250fdc3a32912a689c11339d9a80cd8cd7ac1d979`. Both measured the same client executable, `3b1d1f9b15eb198f1f94de20228b3761a7f161eac62715093dcc3fb4fa7d1749`. The runtime source archive preserves a client-source snapshot, but every paired case binds the actual retained client binary, not a rebuild of the moving shared working-tree client. This was not a hidden client A/B.

## Mechanism check

The separate metrics-enabled candidate case recorded 10,000 `ReadFH` dispatches. Its CSV is [candidate-metrics/server-metrics.csv](qd32-wake-paired/candidate-metrics/server-metrics.csv), with the schema `# type,name,count,total,min,max`.

- `server.scheduler.wake_workers`: 9,372 observations, total 5,787, minimum 0, maximum 3.
- `server.session.active_workers`: 18,815 observations, total 15,174, minimum 0, maximum 4.
- `server.dispatch.ReadFH.latency_ns`: 10,000 observations, total 62,253,306 ns, minimum 2,254 ns, maximum 80,180 ns.
- `server.read.handle.requested_bytes` and `.returned_bytes`: both total 40,960,000 bytes across 10,000 reads; `server.read.handle.returned_bytes` independently records every request's byte count.

These counters have narrower meanings than their names may suggest:

- `server.scheduler.wake_workers` is emitted once per observed submission batch, after the loop, and records its **computed loop bound**. Thus 9,372 is the number of bound observations and 5,787 is the sum of those bounds, not either an actual notification count or an awakened-worker count. `notify_if_needed()` writes the eventfd only when `_consumer_may_sleep` is true (`src/server.cpp:4965-4973`). A worker whose double-check dequeues work calls `cancel_sleep()` and can continue draining work without an eventfd write (`src/server.cpp:5669-5683`); a normal sleep return does not perform that cancellation. The eventfd uses `EFD_SEMAPHORE`, so tokens are pooled rather than assigned to individual workers.
- `server.session.active_workers` is a per-session outstanding-request lifecycle gauge, not a running-thread gauge. Receive increments it by the coalesced batch size before submission; workers decrement it after responses are directly sent, queued, or intentionally dropped on session closure (`src/server.cpp:5581-5595`, `src/server.cpp:6233-6253`). Its count includes both increment and decrement observations. Maximum 4 therefore does not establish four simultaneously active worker threads: requests may be queued, awaiting admission, executing in one worker, or mixed across those states.

A receive batch is checked for admission, then enqueued item by item. A worker may dequeue up to 32 items and serially dispatch its local vector, but different workers can dequeue subsets of a session's submitted work. Extra notification attempts cannot split an already-dequeued local batch, and these counter aggregates establish neither actual concurrent dispatch nor a change in request-ordering behavior.

The separate case establishes metric emission, the expected dispatch count, and complete returned-byte accounting. It does not measure actual wakeups, the size of a parked-worker burst, concurrent dispatch, or response ordering. No permanent lost wake or ordering defect was established by this review, but a theoretical queue-ordering concern should not be converted into either a claimed bug or a safety proof without a targeted ordering experiment. The performance decision rests on the matched timings and checked I/O, not on a claim that these counters exhaustively close the broader scheduling mechanism.

## Correctness evidence

The candidate passed the complete `make check` command on `iml310` with `CHECK_RC=0`. The POSIX portion reported `21 ok, 2 gaps, 0 unverified`, retaining the documented legacy direct-I/O mmap gap and ACL/PL3 gap. The complete output and build logs are in [build/](build/). This supports the existing correctness checks; it is not a proof that arbitrary workloads, races, or durable-media behavior are unchanged.

The baseline separately verifies all 2,000 metadata-helper file payloads per repetition and all FIO write trials' final touched-block CRC32C state. The focused QD32 decision probe is read-only; its 10,000 read-byte counts and completion samples are checked directly from each raw receipt.

## Broader controlled baseline

The [baseline report](baseline/README.md), [comparison](baseline/comparison.md), and [raw result](baseline/comparison.json) cover 240 measurements across 48 workload/arm combinations, with five repetitions each.

The pinned baseline is faster against cache-matched SSHFS in these I/O and metadata tests, but those tests include short fixed-count bursts rather than sustained 8-15 second FIO throughput phases. The [baseline report](baseline/README.md) records those observed per-job durations and their limits. Its QD32 absolute latency still justifies profiling. Cached-default SSHFS is not the same comparison as the explicit zero-timeout arms; neither result should be presented without naming the cache policy.

The fixture uses independent server-side tmpfs storage on `iml39.nyp-lab.ms.com` and clients on `iml310.nyp-lab.ms.com`. It measures network, protocol, kernel/FUSE, and client-caching behavior, not a shared local disk or durable-media latency. Five pairs are enough to reject this particular clear-win proposal over the captured window, not to establish a universal ranking or a zero-effect equivalence bound.

## Reproduction and provenance

- Baseline analysis, source archive, and harnesses: [baseline/](baseline/).
- Paired analysis, raw receipts, exact arguments, runtime hashes, per-trial validation, and teardown: [qd32-wake-paired/](qd32-wake-paired/).
- Exact server-source patch: [bounded-worker-wake.patch](bounded-worker-wake.patch).
- Preserved measured executables: [before-server](executables/vbaurfs-server-before), [after-server](executables/vbaurfs-server-after), and [control client](executables/vbaurfs-client-control). All three copied files passed SHA-256 checks against the runtime identity records before the lab roots were deleted.
- Build and check outputs: [build/](build/).

The preserved source archive is a pre-change reference snapshot. It is not a claim that every file in it identifies a released or committed version. A later build must not be substituted for the recorded executables. Shared-secret tokens were removed before artifact transfer and were not included in the local evidence archive. Each surviving case has a cleanup-complete receipt; final endpoint and owned-tree cleanup is separate from these per-run receipts.
