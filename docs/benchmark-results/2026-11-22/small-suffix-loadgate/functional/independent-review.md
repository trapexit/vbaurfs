# Independent static review: load-gated small-suffix sends

## Scope and verdict

An independent read-only reviewer inspected the current transport code and its relevant tests while the paired timing study ran. It reported **no confirmed correctness blockers** in the reviewed paths. This was static review: the reviewer did not run the tests or the lab measurements. Those results are separately preserved in the parent timing, build, unit-test, and deferred-error receipts.

## Checked routes

- Zero-payload behavior is unchanged. The suffix-size-zero case bypasses `_in_flight == 1`, while retaining the sending claim, empty-outbox, and 64 KiB admission conditions. See `src/connection_pool.cpp:565-568` and the original no-suffix send call at `:623-627`.
- For a non-empty suffix, the current request is already included in `_in_flight` before admission (`:525-537`). Together with `!_sending` and an empty outbox, `_in_flight == 1` means that this is the sole outstanding request. The claim and outbox checks occur under `_outbox_mutex`; the sender uses the same claim and mutex (`:550-571`, `:713-733`).
- A non-empty suffix under concurrent load retains sender-thread execution (`:565-597`, `:822-858`). A fresh sender does not clear another thread's claim: its `claimed` flag starts false (`:713-727`).
- A partial direct send creates an owned contiguous unsent remainder (`src/common.cpp:490-559`), inserts it at the front of the outbox, and later sends it as a frame tail without another header (`src/connection_pool.cpp:637-657`, `:797-807`). The sending claim remains held while the tail is installed. A would-block result writes nothing and queues the original payload owners.
- Failure routes fail the transport rather than replaying frames. The failure path shuts down the fd, drains pending requests, and records the error (`:1190-1245`). After a fatal partial TCP write, how many bytes the peer consumed is unknowable; abandoning the connection avoids an application-level duplicate replay or use-after-free. This does not assert stronger end-to-end transactional semantics.

## Why the metric tests discriminate

The tests control the request population instead of treating an aggregate global counter as general proof that each live workload took a particular path.

- The boundary test distinguishes 64 KiB from 64 KiB+1 and checks full prefix and suffix bytes (`tests/test_transport.cpp:875-937`, `:957-983`).
- The outstanding-request case withholds the first response until both frames arrive and compares those full ordered frames (`:1005-1060`). The first zero-payload frame is direct; the suffix frame must queue. Its scoped direct-send delta must therefore be exactly +1 (`:1070-1098`). Removing the load gate produces +2.
- The partial-send test forces a small-socket partial path and checks exact prefix/suffix bytes followed by the next request (`:1105-1174`, `:1185-1213`). Its deferred-send counter distinguishes direct-then-deferred behavior from the older sender-only route.
- Existing fresh-connection tests exercise the shared sender-claim startup issue (`:1227-1351`), but there is no dedicated fresh-connection small-suffix test. That is an explicit test-coverage boundary, not a demonstrated defect.

The aggregate send counters are not treated as a general per-operation proof of suffix engagement. The load-gated timing evidence instead binds the exact binary and source and uses the controlled fake-peer cases for route correctness.
