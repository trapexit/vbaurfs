# License notes for the vendored libfuse fork

The vendored libfuse snapshot is a fork (mergerfs lineage) of libfuse, not a
specific upstream release. The fork-root COPYING.LIB (LGPL-2.1) and COPYING
(GPL-2.0) cover the tree; many fork files carry their own per-file header,
but 26 files - mostly small fork-authored headers and a few fork-authored
lib sources - open with bare `#pragma once` or a bare include and carry NO
per-file notice. This file states which license applies to them; it does not
modify any upstream-licensed file.

- Files WITH a FUSE copyright header (e.g. lib/fuse.cpp, include/fuse.h):
  LGPL-2.1 per their own header text ("can be distributed under the terms of
  the GNU LGPLv2. See the file COPYING.LIB").
- include/fuse_kernel.h: dual-licensed
  (GPL-2.0 WITH Linux-syscall-note) OR BSD-2-Clause, per its own SPDX line.
- ALL OTHER files in lib/ and include/ - including the per-file-unnoted
  files (fuse_cfg.cpp, fuse_dirents.cpp, fuse_loop.cpp, fuse_req.cpp,
  maintenance_thread.cpp, node.cpp, pin_threads.cpp, and the include/
  files without a notice) - are fork-authored or fork-modified works
  distributed under LGPL-2.1, per the fork-root COPYING.LIB that governs
  the vendored tree as a whole.
- util/ files (util/fusermount.cpp, util/mount.mergerfs.cpp): GPL-2.0 per
  their own notices (GPL, not LGPL - see COPYING). They are built only by
  the vendored Makefile's explicit `utils` target, are NOT part of
  libfuse.a or the vbaurfs distribution, and a `make install` inside the
  vendored tree installs the setuid-root mergerfs-fusermount helper - a
  deployment decision the vbaurfs project does not take on your behalf.
  [PR-012 / review 2026-11-05]

Redistributors must satisfy LGPL-2.1 for the library as a whole (see the
README's Third-party components section for the static-link obligations);
include/fuse_kernel.h recipients additionally elect between its two
licenses as its header states.
