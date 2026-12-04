# Copyright (c) 2026

CXX ?= g++
MKDIR ?= mkdir
RM ?= rm

BUILD ?= release
ifeq ($(BUILD),release)
BUILDDIR := build
else
BUILDDIR := build/$(BUILD)
endif
LIBFUSE := vendored/libfuse/build/libfuse.a

# Fixture helpers must use this checkout even if the caller exported
# VBAURFS_BUILD_DIR for another build.
export VBAURFS_BUILD_DIR := $(abspath $(BUILDDIR))

# CT-025 / PR-103: VERSION feeds the wire-protocol Hello banner and both
# binaries' --version output. `?=` let an ambient env VERSION silently
# override it; `:=` pins the single source to this file. Release flow:
# bump here, rename CHANGELOG [Unreleased] to the same version, tag.
VERSION := 3.0.0
CPPFLAGS ?=
REQUIRED_CPPFLAGS := -D_FILE_OFFSET_BITS=64 -DVBAURFS_VERSION=\"$(VERSION)\"
REQUIRED_CXXFLAGS := -std=c++17 -Wall -Wextra -Wpedantic -MMD -MP -pipe
REQUIRED_LDFLAGS := -Wl,-O1 -Wl,--as-needed -Wl,--gc-sections

# PGO profile data, shared by BUILD=pgo-gen (writer) and BUILD=pgo-use
# (reader); `make pgo` runs the whole cycle.
PGO_PROFILE_DIR := $(abspath build/pgo-profile)

ifeq ($(BUILD),debug)
DEFAULT_CXXFLAGS := -O0 -g3 -fno-omit-frame-pointer
DEFAULT_LDFLAGS :=
else ifeq ($(BUILD),asan)
DEFAULT_CXXFLAGS := -O1 -g3 -fsanitize=address,undefined -fno-omit-frame-pointer
DEFAULT_LDFLAGS := -fsanitize=address,undefined
else ifeq ($(BUILD),release)
DEFAULT_CXXFLAGS := -O3 -flto=auto -fno-plt -fomit-frame-pointer -fvisibility=hidden -ffunction-sections -fdata-sections
DEFAULT_LDFLAGS :=
else ifeq ($(BUILD),native-release)
DEFAULT_CXXFLAGS := -O3 -march=native -mtune=native -flto=auto -fdevirtualize-at-ltrans -fipa-pta -fopenmp-simd -fno-plt -fomit-frame-pointer -fvisibility=hidden -ffunction-sections -fdata-sections
DEFAULT_LDFLAGS :=
else ifeq ($(BUILD),pgo-gen)
# PGO step 1: release flags plus instrumentation. Profiles land in
# PGO_PROFILE_DIR; atomic counter updates because both daemons are threaded.
# -fprofile-prefix-path strips the flavor's build dir from the mangled .gcda
# names so pgo-use (a different object dir) finds pgo-gen's profiles.
DEFAULT_CXXFLAGS := -O3 -flto=auto -fno-plt -fomit-frame-pointer -fvisibility=hidden -ffunction-sections -fdata-sections -fprofile-generate=$(PGO_PROFILE_DIR) -fprofile-update=atomic -fprofile-prefix-path=$(abspath $(BUILDDIR))
DEFAULT_LDFLAGS := -fprofile-generate=$(PGO_PROFILE_DIR) -fprofile-update=atomic
else ifeq ($(BUILD),pgo-use)
# PGO step 2: release flags optimized with the profiles from pgo-gen.
DEFAULT_CXXFLAGS := -O3 -flto=auto -fno-plt -fomit-frame-pointer -fvisibility=hidden -ffunction-sections -fdata-sections -fprofile-use=$(PGO_PROFILE_DIR) -fprofile-correction -Wno-missing-profile -fprofile-prefix-path=$(abspath $(BUILDDIR))
DEFAULT_LDFLAGS := -fprofile-use=$(PGO_PROFILE_DIR) -fprofile-correction
else
$(error unknown BUILD '$(BUILD)' (expected debug, asan, release, native-release, pgo-gen, or pgo-use))
endif

CXXFLAGS ?= $(DEFAULT_CXXFLAGS)
LDFLAGS ?= $(DEFAULT_LDFLAGS)
# Link libatomic portably: -l:libatomic.a resolves through the linker's own
# search path (no host-absolute path embedded in link lines or in
# build/.build-flags) and keeps the historical static-archive linkage. The
# previous -print-file-name=libatomic.a probe embedded a host-absolute path
# and failed outright on hosts where the archive is a separate package (gcc
# returns the bare name, which ld cannot open). Plain -latomic is not used
# because some static-only toolchains ship no libatomic.so linker symlink.
LDLIBS_COMMON := -l:libatomic.a -lrt -pthread
INC_FLAGS := -Isrc -Ivendored -Ivendored/libfuse/include

SHARED_SRC := src/common.cpp src/connection_pool.cpp src/metrics.cpp
SHARED_OBJS := $(SHARED_SRC:src/%.cpp=$(BUILDDIR)/.objs/%.o)
SERVER_OBJS := $(SHARED_OBJS) $(BUILDDIR)/.objs/server.o
CLIENT_OBJS := $(SHARED_OBJS) $(BUILDDIR)/.objs/client.o
TCP_THROUGHPUT_OBJ := $(BUILDDIR)/.objs/tcp-throughput.o
MICROBENCH_OBJ := $(BUILDDIR)/.objs/microbench.o
BUILD_FLAGS_STAMP := $(BUILDDIR)/.build-flags
PRODUCT_BINS := $(BUILDDIR)/vbaurfs-server $(BUILDDIR)/vbaurfs-client
TOOL_BINS := $(BUILDDIR)/tcp-throughput $(BUILDDIR)/microbench
TEST_BINS := $(BUILDDIR)/vbaurfs-tests
INSTALL_BINS := $(PRODUCT_BINS) $(BUILDDIR)/tcp-throughput
# Tests link against src/common.cpp (pure-functional wire-format helpers) and,
# since CT-033, src/connection_pool.cpp (the transport error-path suite in
# tests/test_transport.cpp drives ConnectionPool over real sockets). Test objs
# land in build/.objs/tests/ to keep them separate from src objs.
TEST_SRC := tests/test_main.cpp tests/test_common.cpp tests/test_raw_buffer.cpp \
            tests/test_opcode.cpp tests/test_cascade.cpp tests/test_wire.cpp \
            tests/test_fix_verification.cpp tests/test_transport.cpp \
            tests/test_fuse_identity_index.cpp
TEST_OBJS := $(TEST_SRC:tests/%.cpp=$(BUILDDIR)/.objs/tests/%.o) \
             $(BUILDDIR)/.objs/common.o $(BUILDDIR)/.objs/metrics.o \
             $(BUILDDIR)/.objs/connection_pool.o
DEPS := $(SERVER_OBJS:.o=.d) $(CLIENT_OBJS:.o=.d) $(TCP_THROUGHPUT_OBJ:.o=.d) \
        $(MICROBENCH_OBJ:.o=.d) $(TEST_OBJS:.o=.d)

.PHONY: all
all: products tools test-binaries

.PHONY: products tools test-binaries
products: $(PRODUCT_BINS)

tools: $(TOOL_BINS)

test-binaries: $(TEST_BINS)

$(BUILDDIR)/stamp:
	$(MKDIR) -p $(BUILDDIR)/.objs
	$(MKDIR) -p $(BUILDDIR)/.objs/tests
	@touch $@

$(BUILD_FLAGS_STAMP): FORCE Makefile | $(BUILDDIR)/stamp
	@{ \
	  printf '%s\n' 'BUILD=$(BUILD)'; \
	  printf '%s\n' 'CXX=$(CXX)'; \
	  printf '%s\n' 'CPPFLAGS=$(CPPFLAGS)'; \
	  printf '%s\n' 'REQUIRED_CPPFLAGS=$(REQUIRED_CPPFLAGS)'; \
	  printf '%s\n' 'CXXFLAGS=$(CXXFLAGS)'; \
	  printf '%s\n' 'REQUIRED_CXXFLAGS=$(REQUIRED_CXXFLAGS)'; \
	  printf '%s\n' 'INC_FLAGS=$(INC_FLAGS)'; \
	  printf '%s\n' 'LDFLAGS=$(LDFLAGS)'; \
	  printf '%s\n' 'REQUIRED_LDFLAGS=$(REQUIRED_LDFLAGS)'; \
	  printf '%s\n' 'LDLIBS_COMMON=$(LDLIBS_COMMON)'; \
	} > $@.tmp
	@if test -r $@ && cmp -s $@.tmp $@; then $(RM) $@.tmp; else mv $@.tmp $@; fi

.PHONY: FORCE
FORCE:

$(BUILDDIR)/.objs/%.o: src/%.cpp $(BUILD_FLAGS_STAMP) | $(BUILDDIR)/stamp
	$(CXX) $(CPPFLAGS) $(REQUIRED_CPPFLAGS) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(INC_FLAGS) -c $< -o $@

$(BUILDDIR)/.objs/tests/%.o: tests/%.cpp $(BUILD_FLAGS_STAMP) | $(BUILDDIR)/stamp
	$(CXX) $(CPPFLAGS) $(REQUIRED_CPPFLAGS) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(INC_FLAGS) -Itests -c $< -o $@

$(TCP_THROUGHPUT_OBJ): tools/tcp-throughput.cpp $(BUILD_FLAGS_STAMP) | $(BUILDDIR)/stamp
	$(CXX) $(CPPFLAGS) $(REQUIRED_CPPFLAGS) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(INC_FLAGS) -c $< -o $@

$(MICROBENCH_OBJ): tools/microbench.cpp $(BUILD_FLAGS_STAMP) | $(BUILDDIR)/stamp
	$(CXX) $(CPPFLAGS) $(REQUIRED_CPPFLAGS) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(INC_FLAGS) -c $< -o $@

# PR-002 (review 2026-11-05): the vendored libfuse TU set pulls in the
# sibling vendored helper headers (fmt/moodycamel/scope_guard) through
# the -Ivendored include path, but only lib/* and include/* were listed
# as dependencies, so editing a helper header left libfuse.a stale.
# Resolved compile-time configuration (including FUSERMOUNT_DIR) is tracked
# separately by the vendored makefile, whose stamp is content-updated.
LIBFUSE_CONFIG_STAMP := $(dir $(LIBFUSE)).build-flags

# Do not let NDEBUG=1 silently select an uninstrumented libfuse for ASan.
# Matching sanitizer semantics and no-LTO builds keep the coverage explicit.
LIBFUSE_BUILD_ARGS := NDEBUG=1 LTO=1
ifeq ($(BUILD),asan)
LIBFUSE_BUILD_ARGS := NDEBUG=0 SANITIZE=address,undefined,leak LTO=0
endif

$(LIBFUSE_CONFIG_STAMP): FORCE | $(BUILDDIR)/stamp
	$(MAKE) -C vendored/libfuse PREFIX="$(PREFIX)" $(LIBFUSE_BUILD_ARGS) build/.build-flags

$(LIBFUSE): $(LIBFUSE_CONFIG_STAMP) $(wildcard vendored/libfuse/lib/*.cpp) $(wildcard vendored/libfuse/lib/*.c) \
            $(wildcard vendored/libfuse/lib/*.h) $(wildcard vendored/libfuse/lib/*.hpp) \
            $(wildcard vendored/libfuse/include/*) \
            $(wildcard vendored/fmt/*) $(wildcard vendored/moodycamel/*) \
            $(wildcard vendored/scope_guard/*) vendored/libfuse/Makefile
	$(MAKE) -C vendored/libfuse PREFIX="$(PREFIX)" $(LIBFUSE_BUILD_ARGS) build/libfuse.a

$(BUILDDIR)/vbaurfs-server: $(SERVER_OBJS) $(BUILD_FLAGS_STAMP)
	$(CXX) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(SERVER_OBJS) -o $@ $(LDFLAGS) $(REQUIRED_LDFLAGS) $(LDLIBS_COMMON)

$(BUILDDIR)/vbaurfs-client: $(CLIENT_OBJS) $(LIBFUSE) $(BUILD_FLAGS_STAMP) $(LIBFUSE_CONFIG_STAMP)
	$(CXX) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(CLIENT_OBJS) -o $@ $(LDFLAGS) $(REQUIRED_LDFLAGS) $(LDLIBS_COMMON) $(LIBFUSE)

$(BUILDDIR)/tcp-throughput: $(TCP_THROUGHPUT_OBJ) $(BUILD_FLAGS_STAMP)
	$(CXX) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(TCP_THROUGHPUT_OBJ) -o $@ $(LDFLAGS) $(REQUIRED_LDFLAGS) $(LDLIBS_COMMON)

$(BUILDDIR)/microbench: $(BUILDDIR)/.objs/common.o $(MICROBENCH_OBJ) $(BUILD_FLAGS_STAMP)
	$(CXX) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(BUILDDIR)/.objs/common.o $(MICROBENCH_OBJ) -o $@ $(LDFLAGS) $(REQUIRED_LDFLAGS) $(LDLIBS_COMMON)

# Test binary links test-only TUs with the shared wire-format, metrics, and
# transport objects.
# `make test` runs the suite with its ordinary settings, then repeats it with
# metrics enabled so transport-routing counter deltas are enforced too. CI can
# grep "0 failed" or rely on either invocation's non-zero exit status.
$(BUILDDIR)/vbaurfs-tests: $(TEST_OBJS) $(BUILD_FLAGS_STAMP)
	$(CXX) $(CXXFLAGS) $(REQUIRED_CXXFLAGS) $(TEST_OBJS) -o $@ $(LDFLAGS) $(REQUIRED_LDFLAGS) $(LDLIBS_COMMON)

.PHONY: test
test: $(BUILDDIR)/vbaurfs-tests
	$<
	VBAURFS_METRICS=1 $<
.PHONY: test-malformed-frame
test-malformed-frame: $(BUILDDIR)/vbaurfs-server
	VBAURFS_SERVER="$<" tools/test-malformed-frame.sh

.PHONY: test-confined-paths
test-confined-paths: $(BUILDDIR)/vbaurfs-server
	VBAURFS_SERVER="$<" tools/test-confined-paths.sh

.PHONY: test-loopback
test-loopback: $(BUILDDIR)/vbaurfs-server $(BUILDDIR)/vbaurfs-client
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" \
	VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" tools/test-loopback.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-loopback: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-fh-ebadf-retry
test-fh-ebadf-retry: $(BUILDDIR)/vbaurfs-server $(BUILDDIR)/vbaurfs-client
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" \
	VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" tools/test-fh-ebadf-retry.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-fh-ebadf-retry: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-cap-shedding
test-cap-shedding: $(BUILDDIR)/vbaurfs-server
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-cap-shedding.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-cap-shedding: skipped (python3 unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-guard-pins
test-guard-pins: $(BUILDDIR)/vbaurfs-server
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-guard-pins.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-guard-pins: skipped (python3 unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-fh-revalidate
test-fh-revalidate: $(BUILDDIR)/vbaurfs-server $(BUILDDIR)/vbaurfs-client
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" \
	VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" tools/test-fh-revalidate.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-fh-revalidate: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-handshake-deadline
test-handshake-deadline: $(BUILDDIR)/vbaurfs-client
	VBAURFS_CLIENT="$<" tools/test-handshake-deadline.sh

.PHONY: test-io-timeout
test-io-timeout: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-io-timeout.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-io-timeout: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-readdir-rewind
test-readdir-rewind: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_BUILD_DIR="$(BUILDDIR)" \
	VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-readdir-rewind.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-readdir-rewind: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-deferred-write-error
test-deferred-write-error: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-deferred-write-error.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-deferred-write-error: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-client-preset-roundtrip
# A clamped default minimum must also be captured in dumped, reloadable INI.
test-client-preset-roundtrip: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" \
	VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" python3 -B tools/test-client-preset-roundtrip.py; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-client-preset-roundtrip: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-fuse-read-restart
test-fuse-read-restart: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-fuse-read-restart.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-fuse-read-restart: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-read-eof-memo
test-read-eof-memo: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-read-eof-memo.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-read-eof-memo: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-posix-compat test-ct027
test-posix-compat: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-posix-compat.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-posix-compat: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-ct027
test-ct027: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" tools/test-ct027-drain-efbig.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-ct027: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: test-buffered-append test-hardlink-visibility test-open-modes
test-buffered-append: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" python3 -B tools/test-buffered-append.py; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-buffered-append: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

test-hardlink-visibility: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@VBAURFS_CLIENT="$(BUILDDIR)/vbaurfs-client" \
	VBAURFS_SERVER="$(BUILDDIR)/vbaurfs-server" python3 -B tools/test-hardlink-visibility.py; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-hardlink-visibility: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

test-open-modes: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@python3 -B tools/test-open-modes.py "$(BUILDDIR)/vbaurfs-server" "$(BUILDDIR)/vbaurfs-client"; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-open-modes: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

# Per-step client RPC counts on a loopback mount must stay within
# tools/rpc-counts.golden (throughput is too noisy for CI; counts are not).
.PHONY: test-rpc-counts
test-rpc-counts: $(BUILDDIR)/vbaurfs-client $(BUILDDIR)/vbaurfs-server
	@python3 -B tools/test-rpc-counts.py "$(BUILDDIR)/vbaurfs-server" "$(BUILDDIR)/vbaurfs-client"; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "test-rpc-counts: skipped (FUSE unavailable)" >&2; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi

.PHONY: check check-serial
# CT-024 / PR-101: legs pick ports via bind-then-release probes, so two
# concurrent legs can race the same port before rebinding. GNU Make < 4.4
# serializes the whole makefile when .NOTPARALLEL has prerequisites, so the
# parallel BUILD is done as a normal prerequisite and only the leg runs are
# forced serial via a recursive sub-make.
# PR-001 (review 2026-11-05): in CI the FUSE legs silently skip-77 and
# `make check` still passes, hiding missing coverage. With the flag set,
# `check` tees the serial leg run to $(BUILDDIR)/check-all.log and fails
# if any wrapper printed a FUSE-unavailability skip ("skipped (FUSE
# unavailable)"). Missing-python3 skips still skip: they do not gate
# FUSE coverage, and CI preflights python3 separately.
check: test-binaries $(PRODUCT_BINS) $(LIBFUSE)
	@if [ -n "$(CHECK_FUSE_REQUIRED)" ]; then \
	  $(MAKE) -j1 check-serial > $(BUILDDIR)/check-all.log 2>&1; rc=$$?; \
	  cat $(BUILDDIR)/check-all.log; \
	  if grep -q ": skipped (FUSE unavailable)" $(BUILDDIR)/check-all.log; then \
	    echo "CHECK_FUSE_REQUIRED=1: a FUSE test leg skipped ($(BUILDDIR)/check-all.log) - FUSE coverage is required" >&2; \
	    exit 1; \
	  fi; \
	  if [ $$rc -ne 0 ]; then exit $$rc; fi; \
	  echo "CHECK_FUSE_REQUIRED=1: no FUSE leg skipped, full FUSE coverage ran"; \
	else \
	  $(MAKE) -j1 check-serial; \
	fi

check-serial: test test-malformed-frame test-confined-paths test-loopback test-handshake-deadline test-io-timeout test-readdir-rewind test-fh-revalidate test-guard-pins test-cap-shedding test-fh-ebadf-retry test-deferred-write-error test-client-preset-roundtrip test-fuse-read-restart test-read-eof-memo test-ct027 test-posix-compat test-buffered-append test-hardlink-visibility test-open-modes test-rpc-counts

PREFIX ?= /usr/local
DESTDIR ?=

.PHONY: install
install: $(INSTALL_BINS)
	$(MKDIR) -p $(DESTDIR)$(PREFIX)/bin
	install -m 755 $(BUILDDIR)/vbaurfs-server $(DESTDIR)$(PREFIX)/bin/vbaurfs-server
	install -m 755 $(BUILDDIR)/vbaurfs-client $(DESTDIR)$(PREFIX)/bin/vbaurfs-client
	install -m 755 $(BUILDDIR)/tcp-throughput $(DESTDIR)$(PREFIX)/bin/tcp-throughput
	@echo "installed from $(BUILDDIR) (built with BUILD=$(BUILD)); pass the same BUILD when installing a non-default flavor"

.PHONY: clean
clean:
	$(RM) -rf $(BUILDDIR)
	$(MAKE) -C vendored/libfuse clean

# Profile-guided optimization: build the instrumented pgo-gen products, run
# the mounted loopback workload (I/O, metadata, readdir) to write profiles
# into $(PGO_PROFILE_DIR), then build the optimized products. Final
# binaries: build/pgo-use/vbaurfs-{server,client}. Stale profiles are
# removed first so every cycle trains only on the current source.
.PHONY: pgo
pgo:
	$(RM) -rf $(PGO_PROFILE_DIR) build/pgo-use
	$(MAKE) BUILD=pgo-gen products
	@VBAURFS_BUILD_DIR="$(abspath build/pgo-gen)" \
	VBAURFS_SERVER="$(abspath build/pgo-gen)/vbaurfs-server" \
	VBAURFS_CLIENT="$(abspath build/pgo-gen)/vbaurfs-client" tools/test-loopback.sh; \
	status=$$?; \
	if [ $$status -eq 77 ]; then \
	  echo "pgo: FUSE unavailable, cannot train profiles" >&2; exit 1; \
	elif [ $$status -ne 0 ]; then \
	  exit $$status; \
	fi
	@test -n "$$(find $(PGO_PROFILE_DIR) -name '*.gcda' 2>/dev/null)" || { echo "pgo: no profiles in $(PGO_PROFILE_DIR)" >&2; exit 1; }
	$(MAKE) BUILD=pgo-use products
	@echo "pgo: optimized binaries in build/pgo-use"

-include $(DEPS)
