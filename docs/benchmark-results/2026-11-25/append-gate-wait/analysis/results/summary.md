# Append-wait paired analysis

Overall decision: **DO NOT ADOPT**

All rates below are recomputed from wall_ns with exact fractions. The helper rate is not used.

## Pre-registered gates

| Gate | Observed | Requirement | Pass |
|---|---:|---:|:---:|
| Corpus integrity and proofs | 36 arms, 9+9 pairs | complete | true |
| Candidate wait engagement | every candidate arm positive | 9/9 arms | true |
| Shared pooled relative gain | 1.805197277349% | >= 1.5% | true |
| Shared positive candidate pair deltas | 6/9 | >= 8/9 | false |
| Shared median candidate delta vs placebo bound | 1.105440424296 vs 24.778558355216 MiB/s | strict > | false |
| Shared client busy-retry reduction | 100% (506 -> 0) | >= 90% | true |
| Single median delta safety | 4.263601223133 >= -39.366390334468 MiB/s | >= negative placebo bound | true |

Shared pooled medians: control A = 179.868472772463 MiB/s; candidate B = 183.115453545761 MiB/s.
Single placebo maximum absolute pair delta = 39.366390334468 MiB/s.

## Per-arm four-trial medians and counters

Rates are MiB/s. Retries are shared client a+b. Server counters cover both modes.

| Series | Pair | Side | Variant | Seq | Shared median | Single median | Shared retries | Waits | Timeouts |
|---|---:|:---:|---|---:|---:|---:|---:|---:|---:|
| candidate | 00 | a | baseline | 0 | 179.990611280894 | 93.61006367362 | 13 | 0 | 0 |
| candidate | 00 | b | candidate | 1 | 184.027285384778 | 94.730493088171 | 0 | 191 | 0 |
| candidate | 01 | a | baseline | 3 | 179.499513639805 | 95.412410788283 | 33 | 0 | 0 |
| candidate | 01 | b | candidate | 2 | 179.992678372577 | 106.12916633943 | 0 | 358 | 0 |
| candidate | 02 | a | baseline | 4 | 177.917573134523 | 94.253606372437 | 36 | 0 | 0 |
| candidate | 02 | b | candidate | 5 | 177.354315055687 | 100.531784123011 | 0 | 41 | 0 |
| candidate | 03 | a | baseline | 7 | 177.155601147763 | 102.830672106684 | 39 | 0 | 0 |
| candidate | 03 | b | candidate | 6 | 182.391988972104 | 128.968134176569 | 0 | 476 | 0 |
| candidate | 04 | a | baseline | 8 | 190.455128965859 | 97.949647000983 | 160 | 0 | 0 |
| candidate | 04 | b | candidate | 9 | 186.93144532323 | 105.155494206729 | 0 | 1018 | 0 |
| candidate | 05 | a | baseline | 11 | 179.551481489807 | 101.303803434057 | 45 | 0 | 0 |
| candidate | 05 | b | candidate | 10 | 186.103360883893 | 97.373287816665 | 0 | 336 | 0 |
| candidate | 06 | a | baseline | 12 | 188.482498843821 | 99.163373341989 | 6 | 0 | 0 |
| candidate | 06 | b | candidate | 13 | 183.567295975064 | 98.821518355214 | 0 | 1281 | 0 |
| candidate | 07 | a | baseline | 15 | 178.105081952633 | 96.52851445668 | 12 | 0 | 0 |
| candidate | 07 | b | candidate | 14 | 187.612651314859 | 97.745899629873 | 0 | 25 | 0 |
| candidate | 08 | a | baseline | 16 | 177.901111562542 | 99.399567332556 | 162 | 0 | 0 |
| candidate | 08 | b | candidate | 17 | 179.006551986838 | 103.663168555689 | 0 | 7 | 0 |
| placebo | 00 | a | baseline | 18 | 192.386267390237 | 99.257721515123 | 134 | 0 | 0 |
| placebo | 00 | b | baseline | 19 | 191.675815882849 | 97.224378512213 | 446 | 0 | 0 |
| placebo | 01 | a | baseline | 21 | 185.889986301708 | 133.127240384166 | 360 | 0 | 0 |
| placebo | 01 | b | baseline | 20 | 184.106145265949 | 93.760850049698 | 48 | 0 | 0 |
| placebo | 02 | a | baseline | 22 | 192.029180190195 | 104.339524286856 | 27 | 0 | 0 |
| placebo | 02 | b | baseline | 23 | 191.038324623058 | 102.028483501627 | 62 | 0 | 0 |
| placebo | 03 | a | baseline | 25 | 204.156566805243 | 101.349940732329 | 282 | 0 | 0 |
| placebo | 03 | b | baseline | 24 | 179.378008450027 | 103.001018241849 | 43 | 0 | 0 |
| placebo | 04 | a | baseline | 26 | 184.911053105493 | 98.623261043716 | 60 | 0 | 0 |
| placebo | 04 | b | baseline | 27 | 183.088531058345 | 98.387564307473 | 22 | 0 | 0 |
| placebo | 05 | a | baseline | 29 | 179.238324342094 | 89.810149811278 | 63 | 0 | 0 |
| placebo | 05 | b | baseline | 28 | 170.987381819255 | 104.950828769601 | 58 | 0 | 0 |
| placebo | 06 | a | baseline | 30 | 193.940166594351 | 102.643133688955 | 31 | 0 | 0 |
| placebo | 06 | b | baseline | 31 | 190.036643276997 | 124.273063133564 | 34 | 0 | 0 |
| placebo | 07 | a | baseline | 33 | 187.827274133184 | 96.972283229305 | 441 | 0 | 0 |
| placebo | 07 | b | baseline | 32 | 198.281006432426 | 95.853980819081 | 585 | 0 | 0 |
| placebo | 08 | a | baseline | 34 | 182.967568414214 | 101.334556147281 | 22 | 0 | 0 |
| placebo | 08 | b | baseline | 35 | 195.515992306235 | 94.936403850468 | 399 | 0 | 0 |

## All pair deltas (logical B-arm median minus A-arm median)

| Series | Pair | Shared delta MiB/s | Single delta MiB/s |
|---|---:|---:|---:|
| candidate | 00 | 4.036674103884 | 1.120429414551 |
| candidate | 01 | 0.493164732772 | 10.716755551147 |
| candidate | 02 | -0.563258078835 | 6.278177750574 |
| candidate | 03 | 5.236387824341 | 26.137462069885 |
| candidate | 04 | -3.523683642629 | 7.205847205746 |
| candidate | 05 | 6.551879394086 | -3.930515617391 |
| candidate | 06 | -4.915202868757 | -0.341854986775 |
| candidate | 07 | 9.507569362226 | 1.217385173193 |
| candidate | 08 | 1.105440424296 | 4.263601223133 |
| placebo | 00 | -0.710451507388 | -2.03334300291 |
| placebo | 01 | -1.78384103576 | -39.366390334468 |
| placebo | 02 | -0.990855567137 | -2.311040785229 |
| placebo | 03 | -24.778558355216 | 1.651077509519 |
| placebo | 04 | -1.822522047148 | -0.235696736243 |
| placebo | 05 | -8.250942522839 | 15.140678958324 |
| placebo | 06 | -3.903523317354 | 21.629929444609 |
| placebo | 07 | 10.453732299242 | -1.118302410224 |
| placebo | 08 | 12.548423892021 | -6.398152296814 |

## Trial-level data

The machine JSON contains every measured wall_ns and recomputed rate, every warmup, all per-arm medians, and all nine pair deltas for each series and mode.

## Evidence boundaries

- All paired arms enabled metrics; these are metrics-enabled paired results.
- Server counters are one final snapshot covering both modes and are not split by mode.
- Loadavg and unique runtime receipts are freshness evidence, not exclusive-host proof.
- Single safety is a smoking-gun bound and carries no statistical significance claim.
- No general, WAN, durable, O_SYNC, or single-client-launch claim follows.
- If adopted, production metrics-off A/B measurement remains required.
