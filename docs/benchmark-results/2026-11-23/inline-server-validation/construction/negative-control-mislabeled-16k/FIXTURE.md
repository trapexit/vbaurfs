# Negative control: block-size mismatch

This is a deliberately constructed apparatus test, not an accepted measurement batch.

The valid `control-r1` case from `append/` was copied into the `control-r2` position.
The case directory and the `mode=` value in `config.txt` were changed accordingly.
The original 16 KiB operation results and archived receipt members were not altered.
The driver log contains no case selector, so its contents also remain unchanged.

The validator must reject this case: `r2` requires a 32768-byte block and 2048
iterations, while the preserved operation and configuration use 16384 bytes and
4096 iterations. The first control case is valid and is exercised before the
mismatch. Later cases are intentionally absent because validation must stop at
the mismatch. No controller acceptance evidence is claimed for this fixture.

The complete capture set for the earlier genuinely mislabeled exploratory batch
was not retained in the remaining staging material. Its marker alone is retained
at `../original-rejected-16k-batch-id.txt`; it is not treated as an equivalent
complete rejected-data package and is not part of the accepted measurements.
