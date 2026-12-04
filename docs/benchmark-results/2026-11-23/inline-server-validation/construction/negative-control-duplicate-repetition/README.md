# Negative fixture: duplicate arm/repetition identity

This is a synthetic verifier input, not a performance measurement. It starts with a
preserved valid `control-r1` case from the append study. Exactly one line in its
`trials.jsonl` was changed: the `ssh377`, repetition-2 row was replaced with the
repetition-1 row.

The file therefore still contains 12 rows, but there are two `('ssh377', 1)` rows
and no `('ssh377', 2)` row. The receipt archive, content hashes, operation counters,
and binary bindings were retained from the accepted case. The prescribed rejection
is incomplete four-arm by three-repetition coverage, before archive aggregation or
any performance conclusion; the unchanged archive distinguishes that guard from a
wrong payload-size check. `analysis/negative-control.json` records the actual
rejection text and confirms the fixture retained its intended defect.
