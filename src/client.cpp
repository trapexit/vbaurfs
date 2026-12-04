/*
  SPDX-License-Identifier: GPL-3.0-only

  Copyright (c) 2026, Antonio SJ Musumeci <trapexit@spawn.link>

  This program is free software: you can redistribute it and/or modify it
  under the terms of the GNU General Public License as published by the
  Free Software Foundation, version 3 of the License.

  This program is distributed in the hope that it will be useful, but
  WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General
  Public License for more details.

  You should have received a copy of the GNU General Public License along
  with this program. If not, see <https://www.gnu.org/licenses/>.
*/

#include "common.hpp"
#include "connection_pool.hpp"
#include "metrics.hpp"
#include "scope_guard/scope_guard.hpp"
#include "raw_buffer.hpp"
#include "open_mode_registry.hpp"
#include "CLI11.hpp"

#include "fuse.h"
#include "fuse_attr.h"
#include "fuse_cfg.hpp"
#include "fuse_direntplus.h"
#include "fuse_dirents.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstdlib>
#include <exception>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <deque>
#include <dirent.h>
#include <fcntl.h>
#include <limits>
#include <list>
#include <memory>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string>
#include <sys/xattr.h>
#include <type_traits>
#include <unordered_map>
#include <unordered_set>
#include <unistd.h>
#include <utility>
#include <vector>

namespace vbaurfs
{
std::array<timespec,2>
copy_timespec_pair(const struct timespec tv[2])
{
  return {tv[0],tv[1]};
}

void
write_timespec_pair(BufferWriter *writer,
                    const std::array<timespec,2> &tv)
{
  for(const auto &ts : tv)
    {
      writer->i64(ts.tv_sec);
      writer->i64(ts.tv_nsec);
    }
}

void
populate_fuse_statx(struct fuse_statx *out, const StatxData &in)
{
  // Callers provide zero-initialized storage; field-by-field assignment below
  // covers every non-reserved member and leaves reserved fields zeroed.
  out->mask = in.mask;
  out->blksize = in.blksize;
  out->attributes = in.attributes;
  out->nlink = in.nlink;
  out->uid = in.uid;
  out->gid = in.gid;
  out->mode = in.mode;
  out->ino = in.ino;
  out->size = in.size;
  out->blocks = in.blocks;
  out->attributes_mask = in.attributes_mask;
  out->atime.tv_sec = in.atime.tv_sec;
  out->atime.tv_nsec = in.atime.tv_nsec;
  out->btime.tv_sec = in.btime.tv_sec;
  out->btime.tv_nsec = in.btime.tv_nsec;
  out->ctime.tv_sec = in.ctime.tv_sec;
  out->ctime.tv_nsec = in.ctime.tv_nsec;
  out->mtime.tv_sec = in.mtime.tv_sec;
  out->mtime.tv_nsec = in.mtime.tv_nsec;
  out->rdev_major = in.rdev_major;
  out->rdev_minor = in.rdev_minor;
  out->dev_major = in.dev_major;
  out->dev_minor = in.dev_minor;
}

void
populate_fuse_attr(fuse_attr_t *out, const struct stat &in)
{
  // Assignment below covers every member, including the reserved _padding
  // word, so callers need not pre-zero the attr block.
  out->ino = in.st_ino;
  out->size = in.st_size;
  out->blocks = in.st_blocks;
  out->atime = in.st_atim.tv_sec;
  out->mtime = in.st_mtim.tv_sec;
  out->ctime = in.st_ctim.tv_sec;
  out->atimensec = in.st_atim.tv_nsec;
  out->mtimensec = in.st_mtim.tv_nsec;
  out->ctimensec = in.st_ctim.tv_nsec;
  out->mode = in.st_mode;
  out->nlink = in.st_nlink;
  out->uid = in.st_uid;
  out->gid = in.st_gid;
  out->rdev = in.st_rdev;
  out->blksize = in.st_blksize;
  out->_padding = 0;
}

size_t
align_dirent_record(const size_t size)
{
  return (size + sizeof(uint64_t) - 1) & ~(sizeof(uint64_t) - 1);
}

size_t
dirent_record_size(const size_t namelen)
{
  return align_dirent_record(offsetof(fuse_dirent_t,name) + namelen);
}

size_t
direntplus_record_size(const size_t namelen)
{
  return align_dirent_record(offsetof(fuse_direntplus_t,dirent.name) + namelen);
}

constexpr size_t kClientDirectoryBufferMaxBytes = 1024ULL * 1024ULL * 1024ULL;
static_assert(kClientDirectoryBufferMaxBytes <=
              static_cast<size_t>(std::numeric_limits<uint32_t>::max()),
              "directory buffer offsets are stored as uint32_t");

// Out-of-line growth path; the per-entry callers below check capacity inline
// and only call this when the buffer must actually grow.
__attribute__((noinline)) bool
grow_dirent_records(fuse_dirents_t *buf, const size_t size)
{
  const size_t current_size = kv_size(buf->data);
  if(current_size > kClientDirectoryBufferMaxBytes ||
     size > (kClientDirectoryBufferMaxBytes - current_size))
    throw RpcError(EOVERFLOW,"directory listing exceeds client buffer limit");

  const size_t desired_size = current_size + size;
  if(desired_size <= kv_max(buf->data))
    return true;

  size_t new_size = kv_max(buf->data);
  if(new_size == 0)
    new_size = 32U * 1024U;
  while(new_size < desired_size)
    {
      if(new_size >= (kClientDirectoryBufferMaxBytes / 2))
        {
          new_size = kClientDirectoryBufferMaxBytes;
          break;
        }
      new_size *= 2;
    }

  auto *new_data = static_cast<char *>(std::realloc(buf->data.a,new_size));
  if(new_data == nullptr)
    return false;
  buf->data.a = new_data;
  buf->data.m = new_size;
  return true;
}

inline bool
reserve_dirent_record(fuse_dirents_t *buf, const size_t size)
{
  // kv_max never exceeds kClientDirectoryBufferMaxBytes, so fitting in the
  // current allocation also satisfies the client buffer limit.
  if(__builtin_expect(size <= (kv_max(buf->data) - kv_size(buf->data)),1))
    return true;
  return grow_dirent_records(buf,size);
}

// Out-of-line growth for the per-record vectors (offsets and the
// READDIRPLUS dev sidecar); the per-entry callers below check capacity
// inline and only call this when one more slot is needed.
template<typename Vec>
__attribute__((noinline)) bool
grow_dirent_vector(Vec *vec)
{
  using Elem = std::remove_pointer_t<decltype(vec->a)>;
  if(kv_size(*vec) == std::numeric_limits<size_t>::max())
    return false;
  const size_t desired_size = kv_size(*vec) + 1;
  if(desired_size <= kv_max(*vec))
    return true;
  if(desired_size > (std::numeric_limits<size_t>::max() / sizeof(Elem)))
    return false;

  size_t new_size = kv_max(*vec);
  if(new_size == 0)
    new_size = 2;
  while(new_size < desired_size)
    {
      if(new_size > (std::numeric_limits<size_t>::max() / 2))
        {
          new_size = desired_size;
          break;
        }
      new_size *= 2;
    }
  if(new_size > (std::numeric_limits<size_t>::max() / sizeof(Elem)))
    return false;

  auto *new_elems =
    static_cast<Elem *>(std::realloc(vec->a,sizeof(Elem) * new_size));
  if(new_elems == nullptr)
    return false;
  vec->a = new_elems;
  vec->m = new_size;
  return true;
}

inline bool
reserve_dirent_offset(fuse_dirents_t *buf)
{
  if(__builtin_expect(kv_size(buf->offs) < kv_max(buf->offs),1))
    return true;
  return grow_dirent_vector(&buf->offs);
}

inline bool
reserve_dirent_dev(fuse_dirents_t *buf)
{
  if(__builtin_expect(kv_size(buf->devs) < kv_max(buf->devs),1))
    return true;
  return grow_dirent_vector(&buf->devs);
}

// Zero the final 8-byte word of a record before its fields are written: it
// holds the alignment tail after the name (at most 7 bytes) and nothing that
// is not subsequently overwritten, so the kernel never sees stale heap bytes
// without paying for a memset of the whole record.
inline void
zero_dirent_record_tail(char *record, const size_t record_size)
{
  const uint64_t zero = 0;
  std::memcpy(record + record_size - sizeof(zero),&zero,sizeof(zero));
}

bool
fuse_dirents_add_raw(fuse_dirents_t *buf,
                     const char *name,
                     const size_t namelen,
                     const uint64_t ino,
                     const uint32_t mode)
{
  const size_t record_size = dirent_record_size(namelen);
  if(!reserve_dirent_record(buf,record_size) || !reserve_dirent_offset(buf))
    return false;

  char *raw = &kv_end(buf->data);
  zero_dirent_record_tail(raw,record_size);
  auto *record = reinterpret_cast<fuse_dirent_t *>(raw);
  kv_size(buf->data) += record_size;

  record->off = kv_size(buf->offs);
  kv_push(uint32_t,buf->offs,kv_size(buf->data));
  record->ino = ino;
  record->namelen = namelen;
  record->type = IFTODT(mode);
  std::memcpy(record->name,name,namelen);
  return true;
}

// Each record's backend st_dev goes to the buffer's dev sidecar: the lib
// links a delivered record to a registered nodeid keyed by (st_dev,st_ino),
// with per-record lookup accounting, and otherwise sends it with the nodeid
// 0 written here so the kernel looks the name up on first use.
bool
fuse_dirents_add_plus_raw(fuse_dirents_t *buf,
                          const char *name,
                          const size_t namelen,
                          const struct stat &st,
                          const fuse_timeouts_t &timeouts)
{
  const size_t record_size = direntplus_record_size(namelen);
  if(!reserve_dirent_record(buf,record_size) ||
     !reserve_dirent_offset(buf) ||
     !reserve_dirent_dev(buf))
    return false;

  char *raw = &kv_end(buf->data);
  zero_dirent_record_tail(raw,record_size);
  auto *record = reinterpret_cast<fuse_direntplus_t *>(raw);
  kv_size(buf->data) += record_size;

  // A raw backend ino must never reach the kernel node namespace: the lib
  // writes the registered nodeid of each record it links. Userspace still
  // sees the real inode via dirent.ino below.
  record->entry.nodeid = 0;
  record->entry.generation = 0;
  record->entry.entry_valid = timeouts.entry;
  record->entry.attr_valid = timeouts.attr;
  record->entry.entry_valid_nsec = 0;
  record->entry.attr_valid_nsec = 0;
  populate_fuse_attr(&record->attr,st);
  record->dirent.off = kv_size(buf->offs);
  kv_push(uint32_t,buf->offs,kv_size(buf->data));
  record->dirent.ino = st.st_ino;
  record->dirent.namelen = namelen;
  record->dirent.type = IFTODT(st.st_mode);
  std::memcpy(record->dirent.name,name,namelen);
  kv_push(uint64_t,buf->devs,static_cast<uint64_t>(st.st_dev));
  return true;
}

// The earlier single-stream sweeps favored a fixed 4 MiB read-ahead. For
// sequential reads the automatic policy below also bounds refill latency;
// positive --read-ahead-size values retain fixed-size prefetching.
// Historical cross-host settings for the other knobs:
//   prefetch     2      (1: 1.58 GB/s, 2: 2.83, 4: 2.72, 16: 2.85 single
//                        stream; 8-reader aggregate 2.91 at both 1 and 2)
//   coalesce   1 MiB, in-flight 16 (single 4 GiB writer, time-to-close,
//                        no-drain write window: 1M/16 2.40-2.58 GB/s,
//                        1M/32 2.42-2.48, 1M/64 2.47-2.84, 1M/8 2.35-2.52,
//                        512K/16 2.30-2.45, 256K/8 2.10-2.18; the old
//                        drain-per-call design peaked at 1.17 with 256K/8.
//                        8-writer aggregate 2.89 either way.)
// write() returns once its data is coalesced or in flight; the window is
// retired by the next write that needs a slot, by any other operation's
// settle pass, or by close. A byte budget bounds outstanding positioned-write
// payload independently of the coalesced request size and request count.
constexpr uint32_t kAutoReadAheadMin = 512U * 1024U;
constexpr uint32_t kAutoReadAheadMax = 1024U * 1024U;
constexpr uint32_t kClientWriteCoalesceSize = 1024U * 1024U;
constexpr size_t kClientReadPrefetchMaxDepth = 2;
constexpr size_t kClientWriteMaxInFlight = 128;
constexpr uint64_t kClientWriteMaxInFlightBytes = 16ULL * 1024U * 1024U;
constexpr size_t kClientReadPrefetchMaxDepthLimit = 64;
// Cap total outstanding prefetch bytes per handle so a deep window at a large
// read-ahead size cannot pin hundreds of MiB (depth 64 x 8 MiB = 512 MiB).
constexpr size_t kClientReadPrefetchMaxOutstandingBytes = 64ULL * 1024 * 1024;
// Max prefetch buffers retained per handle for reuse (avoids re-allocating the
// read-ahead buffer on every prefetch churn).
constexpr size_t kClientReadPrefetchBufferPoolMax = 8;
constexpr size_t kClientWriteMaxInFlightLimit = 1024;
// Opt-in O_APPEND acceptance keeps one owned staging group and one owned
// BEGIN|END flight per active handle. One group never exceeds the wire write
// limit, so a coalesced group is exactly one server-selected EOF transaction.
constexpr uint32_t kBufferedAppendCoalesceSize = 256U * 1024U;
constexpr size_t kBufferedAppendMaxWorkers = 16;
static_assert(kBufferedAppendCoalesceSize <= kMaxWriteSize,
              "buffered append groups must fit one WriteFH RPC");
constexpr uint32_t kClientReadAheadSequentialHits = 2;
constexpr size_t kClientMetadataCacheMaxEntries = 256;
constexpr size_t kClientMetadataNegativeCacheMaxEntries = 256;
constexpr auto kClientMetadataNegativeCacheTtl = std::chrono::milliseconds(250);
constexpr size_t kClientXattrNegativeCacheMaxEntries = 256;
constexpr auto kClientXattrNegativeCacheTtl = std::chrono::milliseconds(250);
constexpr size_t kReadFHRequestPayloadSize = sizeof(uint64_t) + sizeof(int64_t) + sizeof(uint32_t);
constexpr size_t kWriteFHRequestHeaderSize =
  3 * sizeof(uint64_t) + sizeof(int64_t) + 2 * sizeof(uint32_t);
// Tuned for single-stream reads on 4 KiB-page kernels (512 * 4 KiB = 2 MiB
// <= kMaxWriteSize, checked in validate_client_config). The shipped default
// is page-size dependent: vbaurfs::default_fuse_max_pages() clamps it at
// config assembly so the invariant holds on 64 KiB-page kernels too.
constexpr uint32_t kFuseMaxPages = 512;

// Both the flock and F_SETLKW blocking retry loops share the
// _blocking_lock_waiters cap: 20 ms between retries, at most 4
// concurrent blocking waiters per client.
constexpr auto kBlockingLockRetryDelay = std::chrono::milliseconds(20);
constexpr size_t kMaxConcurrentBlockingLockWaiters = 4;
// RAII release of a _blocking_lock_waiters slot (flock / F_SETLKW loops).
struct BlockingLockWaiterGuard
{
  std::atomic<size_t> &counter;
  ~BlockingLockWaiterGuard()
    {
      counter.fetch_sub(1,std::memory_order_acq_rel);
    }
};


thread_local RequestCredentials g_request_credentials;

uint64_t
fuse_max_read_bytes(const uint32_t max_pages)
{
  const long page_size = sysconf(_SC_PAGESIZE);
  if(page_size <= 0)
    throw std::runtime_error("failed to query system page size");

  return static_cast<uint64_t>(max_pages) * static_cast<uint64_t>(page_size);
}

class RequestCredentialsScope
{
public:
  explicit
RequestCredentialsScope(const fuse_req_ctx_t *ctx)
    : _previous(g_request_credentials)
  {
    if(ctx == nullptr)
      g_request_credentials = {};
    else
      {
        g_request_credentials.uid = static_cast<uint32_t>(ctx->uid);
        g_request_credentials.gid = static_cast<uint32_t>(ctx->gid);
      }
  }

  ~RequestCredentialsScope()
  {
    g_request_credentials = _previous;
  }

private:
  RequestCredentials _previous;
};

struct ClientConfig
{
  Endpoint endpoint{"",0};
  std::string mountpoint;
  size_t min_connections = 16;
  size_t max_connections = 16;
  uint64_t idle_connection_timeout = 60;
  // Per-request steady-state RPC deadline (ms). 0 disables: requests wait
  // for the response or a transport failure indefinitely (trusted-server
  // behavior, the default).
  uint64_t request_deadline_ms = 0;
  // Steady-state socket stall bound (ms). Armed once per connection as a
  // fixed SO_RCVTIMEO/SO_SNDTIMEO after the handshake. A timeout is fatal to
  // the connection (fail_transport) whenever any request is outstanding —
  // a response/payload read is in progress or a send blocks — which also
  // bounds response latency; only a fully idle header wait (no bytes read,
  // nothing in flight) retries, so healthy idle pooled connections survive
  // long server silences. 0 disables (unbounded blocking, historical
  // default).
  uint64_t io_timeout_ms = 0;
  int tcp_send_buffer_size = kDefaultTcpSocketBufferSize;
  int tcp_recv_buffer_size = kDefaultTcpSocketBufferSize;
  uint64_t attr_timeout = 1;
  uint64_t entry_timeout = 1;
  // EOF memoization trust window. Sentinel: UINT64_MAX = unset (follows
  // attr_timeout at runtime-config assembly); an explicit value, including
  // 0 (disable), always wins.
  static constexpr uint64_t kEofTrustTimeoutUnset = UINT64_MAX;
  uint64_t eof_trust_timeout = kEofTrustTimeoutUnset;
  uint64_t metadata_cache_timeout = 0;
  uint32_t read_ahead_size = 0; // 0 selects a callback-sized, bounded refill
  size_t read_prefetch_max_depth = kClientReadPrefetchMaxDepth;
  uint32_t write_coalesce_size = kClientWriteCoalesceSize;
  size_t write_max_in_flight = kClientWriteMaxInFlight;
  uint64_t write_max_in_flight_bytes = kClientWriteMaxInFlightBytes;
  uint32_t fuse_max_pages = kFuseMaxPages;
  // Kernel default for max_background is 12, which throttles the per-mount
  // writeback pipeline aggregate across all open files. With 8 parallel
  // writers that becomes ~1.5 in-flight per writer, capping aggregate
  // throughput. 256 lets each writer pipeline tens of writes without
  // bumping into the kernel cap.
  int fuse_max_background = 256;
  int fuse_congestion_threshold = 192;
  // The 2026-05-29 single-stream param sweep found read-threads=1 the single
  // biggest read lever: ~1305 MiB/s vs ~585 at 64 (2.2x), verified transferring
  // the full file. Direct-I/O reads are dispatched by the kernel to the FUSE
  // channel one request at a time per reader thread; with one reader a
  // sequential dd pays the full round trip per 1 MiB kernel request. 8 reader
  // threads let the kernel issue concurrent reads for overlapping/pipelined
  // access patterns. The per-handle SharedHandleScope admits concurrent
  // readers; contention is a short mutex tick, not the network.
  int fuse_read_threads = 8;
  int fuse_process_threads = -1;
  int fuse_process_thread_queue_depth = 2;
  // After each request a FUSE reader polls /dev/fuse this long before
  // blocking. The kernel wakes the longest-sleeping reader, so with several
  // readers a synchronous stream (one dd at 128K/1M, a metadata walk) woke a
  // cold thread per request. Cross-host A/B (iml39 -> iml310, 8 readers, 5
  // alternating reps, medians): 128K reads 1.56 -> 2.87 GB/s, 128K writes
  // 1.45 -> 1.94; 8M and 8-stream legs unchanged. 0 disables.
  uint64_t fuse_read_spin_us = 50;
  // Clone the /dev/fuse fd per read thread (FUSE_DEV_IOC_CLONE) so each FUSE
  // reader gets its own kernel processing queue, removing the per-connection
  // lock contention that otherwise forces fuse_read_threads low. The number
  // of /dev/fuse fds tracks --fuse-read-threads: worker 0 reuses the master
  // fd, workers 1..N-1 each clone. Inert at --fuse-read-threads 1 (one fd,
  // zero clones); its payoff comes with several read threads
  // for concurrent/aggregate workloads. Default on; --no-clone-fd disables it
  // (also a safe no-op on kernels lacking the ioctl, which fall back per
  // worker to the shared master fd).
  bool clone_fd = true;
  // P-15 (docs/posix.md): mount the FUSE filesystem read-only. The kernel
  // then refuses every mutating syscall locally with EROFS and never sends
  // mutating requests to the server (which independently enforces
  // --read-only as the real boundary).
  bool mount_read_only = false;
  std::string benchmark_mode;
  uint64_t benchmark_mib = 256;
  uint64_t benchmark_chunk = kMaxWriteSize;
  bool readdir_cache = true;
  bool keep_cache = false;
  // Sweep-optimal: direct_read improves single-stream reads by bypassing the
  // client read-ahead/cache copy into the FUSE read buffer. Pass
  // --no-direct-read to use the copy path.
  bool direct_read = true;
  // When true (default), write-only file handles bypass the kernel
  // page/writeback cache (FOPEN_DIRECT_IO + FOPEN_PARALLEL_DIRECT_WRITES).
  // This sidesteps the kernel BDI writeback path, which serializes flushes
  // per-mount and causes aggregate throughput to collapse with concurrent
  // writers (peaked-then-fall bell curve at 4+ streams). Each kernel write()
  // goes straight to write_fh in parallel; we still coalesce small writes
  // up to the configured write-coalesce size (1 MiB by default) before the
  // network so we don't pay extra round-trips.
  // Only applies to O_WRONLY opens so read paths keep the page cache. On a
  // 12-core / 64 GiB host this lifts 16-stream aggregate from ~895 MiB/s to
  // ~4400 MiB/s and 32-stream from ~714 MiB/s to ~4575 MiB/s. Set the
  // !--no-direct-write inverse flag to fall back to the writeback path when
  // the workload is single-stream and benefits from kernel-side merging.
  bool direct_write = true;
  // Pre-6.6 kernels (no DIRECT_IO_ALLOW_MMAP) never drop cached pages on a
  // direct write, so by default write-only handles there stay on the page
  // cache alongside readable handles. Opt-in: make every write-only handle
  // direct anyway and accept that an already-open cached reader of the same
  // file can read stale data.
  bool fast_write_only = false;
  // Opt-in local acceptance for ordinary small O_APPEND writes. The strict
  // synchronous append path remains the default and handles every bypass.
  bool buffered_append = false;
  // Opt-in: writeback preserves mount-local metadata, so correct multi-mount
  // append sizes require the non-writeback path. --no-direct-write alone
  // must not implicitly enable this cache.
  bool kernel_writeback_cache = false;
  // True when the user passed --kernel-writeback-cache (or its no-form) on
  // the command line. Computed after parse via app.count(); consumed by the
  // P-13 resolution (--direct-write + unset writeback cache => writeback
  // auto-disabled, docs/posix.md P-13).
  bool kernel_writeback_cache_explicit = false;
  std::string auth_token;
  std::string auth_token_file;
  // Deprecated: the client always runs in the foreground now (the pool's
  // sender/reader threads cannot survive libfuse's daemonize fork). Kept as a
  // no-op so existing launch scripts and the documented --foreground /
  // VBAURFS_CLIENT_FOREGROUND invocations keep parsing instead of failing with
  // an unknown-option error on upgrade.
  bool foreground = true;
};

struct DirectoryPageResult
{
  int64_t next_cookie = 0;
  bool has_more = false;
};

struct RemoteHandle
{
  struct PendingWrite
  {
    uint64_t offset;
    size_t size;
    // CT-047: retained for the EBADF reopen-retry (the async request's
    // payload owner holds the same buffer; this shared_ptr is a second
    // reference so the retry path can re-issue the payload after a
    // restart wipes the handle).
    uint64_t fh = 0;
    std::shared_ptr<RawByteBuffer> payload;
    RequestCredentials credentials;
    ClientRequest request;
  };

  struct ReadPrefetch
  {
    uint64_t offset;
    uint64_t generation;
    uint64_t fh;   // CT-012: the remote fh the prefetch was issued against
    std::shared_ptr<RawByteBuffer> buffer;
    ClientRequest request;
  };

  RemoteHandle(std::string _path, const int _flags, const uint64_t _nodeid)
    : path(std::move(_path)),
      flags(_flags),
      nodeid(_nodeid)
  {}

  std::string path;
  int flags;
  // Atomic because the lib may consolidate a node to a shared nodeid after
  // the handle was opened: with_metadata_handle reconciles the recorded
  // value under handle->mutex while the fh==0 registry scan reads it under
  // the registry lock.
  std::atomic<uint64_t> nodeid;
  uint64_t remote_fh;
  // True once remote_fh names a live server handle. Explicit flag rather than
  // a remote_fh==0 sentinel so a server handle id of 0 is not treated as
  // "not open".
  bool remote_fh_open = false;
  // CT-012: set once the first open succeeds; reopen paths use it to strip
  // O_TRUNC/O_CREAT|O_EXCL so a post-restart reopen cannot re-truncate or
  // fail O_EXCL on an existing file.
  bool had_remote_fh = false;
  // O_APPEND callbacks are synchronous transactions from BEGIN through
  // END/ABORT. This mutex deliberately does not protect the remaining handle
  // state: handle->mutex does that, and is never held across an append RPC.
  std::mutex append_mutex;
  uint64_t append_next_tx_id = 0;
  bool append_tx_active = false;
  uint64_t append_tx_id = 0;
  uint64_t append_logical_size = 0;
  RequestCredentials append_credentials;
  // --buffered-append: one owned staging group and at most one owned flight.
  // The detached worker exits as soon as staging is empty; worker_running is
  // a lifetime pin, not part of the data-pending predicate. A failed flight
  // permanently rejects further append delivery on this handle.
  RawByteBuffer buffered_append_buffer;
  RequestCredentials buffered_append_credentials;
  off_t buffered_append_offset = 0;
  bool buffered_append_inflight = false;
  // Producer holds this across epoch preparation, staging, and dispatch.
  // It is both pending data and a condition that pauses an existing worker.
  bool buffered_append_admitting = false;
  bool buffered_append_worker_running = false;
  bool buffered_append_failed = false;
  std::mutex mutex;
  std::condition_variable state_cv;
  size_t active_shared_ops = 0;
  // Number of write_fh calls currently inside the function (some holding the
  // lock briefly, others doing lock-free memcpy or RPC dispatch). Exclusive
  // operations (close/truncate/rename/fallocate) wait for this to drain to 0.
  size_t active_writers = 0;
  bool exclusive_pending = false;
  bool closing = false;
  bool opening_remote_fh = false;
  uint64_t read_offset = 0;
  uint64_t read_cache_generation = 0;
  // One-way latch: set before cached file data can be accepted or any
  // read/prefetch RPC can be issued. Never reset during the handle lifetime,
  // so alias invalidation needs no inactive-flag lifecycle synchronization.
  std::atomic<bool> read_path_started{false};
  RawByteBuffer read_buffer;
  RawByteBuffer read_spare_buffer;
  std::deque<ReadPrefetch> read_prefetches;
  // Freed prefetch buffers held for reuse. Entries may still be referenced by
  // an in-flight RPC (use_count() > 1); reuse only claims those down to a
  // single reference. Bounded by kClientReadPrefetchBufferPoolMax.
  std::vector<std::shared_ptr<RawByteBuffer>> read_prefetch_free;
  size_t read_prefetch_depth = 1;
  size_t read_sequential_hits = 0;
  bool read_sequence_valid = false;
  uint64_t read_sequence_next = 0;
  // EOF memoization: set when a read returned fewer bytes than requested
  // (server pread short read = end of file at that offset). Subsequent
  // reads at/after that offset are answered locally with 0 bytes, saving
  // a full RPC round trip for the kernel's EOF-probe read. Every buffer
  // invalidation clears the memo (eof_known); eof_trust_ns bounds the
  // window because another host's client can grow the file without this
  // client seeing it.
  bool eof_known = false;
  uint64_t eof_offset = 0;
  std::chrono::steady_clock::time_point eof_expires_at;
  bool read_cache_mutation_pending = false;
  // Backend identity that scopes read-cache gating, settle passes and alias
  // read-buffer invalidation to one inode. Published once before the kernel
  // sees the handle (fuse_open_cb/register_and_open_handle) and never changed
  // afterwards; gate_ino 0 means unknown, and an unknown handle is treated as
  // possibly aliasing every inode (mount-wide gating, the old behavior).
  std::atomic<uint64_t> gate_dev{0};
  std::atomic<uint64_t> gate_ino{0};
  // Key this handle's pending epoch was counted under; guarded by
  // RemoteFilesystem::_read_cache_mutations_mutex like the pending flag.
  bool read_cache_mutation_keyed = false;
  uint64_t read_cache_mutation_dev = 0;
  uint64_t read_cache_mutation_ino = 0;
  uint64_t write_offset = 0;
  RequestCredentials write_credentials;
  RawByteBuffer write_buffer;
  std::deque<PendingWrite> write_inflights;
  uint64_t write_inflight_bytes = 0;
  // In an ordered window, the last write ends at the highest issued offset.
  // Otherwise even a write contiguous with the last may overlap an older one.
  bool write_ranges_ordered = true;
  // No-drain write window: a non-O_APPEND write_fh returns once its data is
  // queued as async WriteFH RPCs (at most --write-max-in-flight per handle)
  // or held in write_buffer. write_deferred marks such a handle so path
  // operations that must observe completed writes (reads/stats/truncates/
  // opens/listings of the same path through other handles) can settle it
  // first (settle_deferred_writes). write_error latches a failure retired by
  // someone other than the writer until the writer's next
  // write/flush/fsync/close reports it.
  std::atomic<bool> write_deferred{false};
  std::exception_ptr write_error;
  // settle_deferred_writes pins; guarded by _open_handles_mutex, and
  // unregister_handle waits for it to reach zero before the handle dies.
  size_t settle_holds = 0;
  // Protocol 15 Create returns the fstat data already fetched by the
  // server. Libfuse immediately asks for these attributes to construct its
  // create entry. Consume them exactly once, so later fstats cannot serve
  // stale open-time attributes.
  std::optional<struct stat> create_attrs;

  // Reopen-target identity: backend dev/ino of the inode this handle's
  // remote fh named. Captured without an extra RPC from the lib's per-open
  // expected identity (fuse_file_info_t, armed under f.lock before
  // ops.open) or from the Create reply attrs; a shared open with no armed
  // identity adopts the by-fh verified fstat instead. Every reopen
  // re-validates the fresh fh by-fh against it and fails closed with
  // ESTALE when the path now names a different inode, instead of silently
  // re-targeting accepted writes at a replacement file.
  bool reopen_identity_known = false;
  dev_t reopen_identity_dev = 0;
  ino_t reopen_identity_ino = 0;

};

// Generic TTL + LRU cache shared by the metadata, metadata-negative, and
// xattr-negative caches. Holds the map, the LRU list, its mutex, and a
// reference to the generation atomic that guards stale inserts/invalidations.
// The metadata positive and negative caches deliberately reference the same
// generation atomic; the xattr-negative cache has its own. Callers hold
// mutex() across the *_locked primitives and emit their own (per-cache-named)
// metrics.
template<typename Key, typename Value, typename KeyHash>
class TtlLruCache
{
public:
  using Clock = std::chrono::steady_clock;
  using TimePoint = Clock::time_point;

  enum class Outcome { Miss, ExpiredMiss, Hit };

  struct RememberOutcome
  {
    size_t inserts = 0;
    size_t updates = 0;
    size_t lru_evictions = 0;
  };

  struct Entry
  {
    Value value;
    TimePoint expires_at;
    typename std::list<Key>::iterator lru_it;
  };

  using Map = std::unordered_map<Key,Entry,KeyHash>;

  TtlLruCache(std::atomic<uint64_t> &generation, const size_t max_entries)
    : _generation(generation),
      _max_entries(max_entries)
  {}

  std::mutex &mutex() noexcept { return _mutex; }
  size_t size() const noexcept { return _map.size(); }
  void reserve(const size_t n) { _map.reserve(n); }

  uint64_t generation() const noexcept
  {
    return _generation.load(std::memory_order_acquire);
  }

  void bump_generation() noexcept
  {
    _generation.fetch_add(1,std::memory_order_acq_rel);
  }

  // Probe under a held mutex(). On a live hit copies the stored value into
  // *out and refreshes LRU order; on expiry erases the entry.
  Outcome try_get_locked(const Key &probe, const TimePoint now, Value *out)
  {
    const auto it = _map.find(probe);
    if(it == _map.end())
      return Outcome::Miss;
    if(it->second.expires_at <= now)
      {
        (void)erase_locked(it);
        return Outcome::ExpiredMiss;
      }
    *out = it->second.value;
    touch_locked(it);
    return Outcome::Hit;
  }

  // Insert or update under a held mutex(). `key` is consumed only on insert
  // (moved into the LRU); the update path leaves it untouched so callers can
  // reuse a thread-local probe key without paying an allocation per hit.
  void remember_locked(Key &&key,
                       const Value &value,
                       const TimePoint expires_at,
                       RememberOutcome *outcome)
  {
    const auto it = _map.find(key);
    if(it != _map.end())
      {
        it->second.value = value;
        it->second.expires_at = expires_at;
        touch_locked(it);
        outcome->updates++;
        return;
      }

    while(_map.size() >= _max_entries)
      {
        if(evict_lru_locked())
          outcome->lru_evictions++;
        else
          break;
      }

    _lru.emplace_back(std::move(key));
    const auto lru_it = std::prev(_lru.end());
    _map.emplace(*lru_it,Entry{value,expires_at,lru_it});
    outcome->inserts++;
  }

  void clear_locked() noexcept
  {
    _map.clear();
    _lru.clear();
  }

  // Erase every entry whose expires_at has passed. Returns the count.
  size_t prune_expired_locked(const TimePoint now)
  {
    return remove_if_locked([now](const Key &,const Entry &entry) {
      return entry.expires_at <= now;
    });
  }

  // Erase every entry satisfying pred. Returns the count.
  template<typename Predicate>
  size_t remove_if_locked(Predicate &&pred)
  {
    size_t erased = 0;
    for(auto it = _map.begin(); it != _map.end();)
      {
        if(!pred(it->first,it->second))
          {
            ++it;
            continue;
          }
        it = erase_locked(it);
        ++erased;
      }
    return erased;
  }

  typename Map::iterator erase_locked(const typename Map::iterator it)
  {
    _lru.erase(it->second.lru_it);
    return _map.erase(it);
  }

  // Returns true if an LRU eviction actually erased an entry; false if the LRU
  // list was empty or its front was stale.
  bool evict_lru_locked()
  {
    if(_lru.empty())
      return false;
    const auto it = _map.find(_lru.front());
    if(it == _map.end())
      {
        _lru.pop_front();
        return false;
      }
    (void)erase_locked(it);
    return true;
  }

  void touch_locked(const typename Map::iterator it)
  {
    _lru.splice(_lru.end(),_lru,it->second.lru_it);
  }

private:
  std::mutex _mutex;
  Map _map;
  std::list<Key> _lru;
  std::atomic<uint64_t> &_generation;
  const size_t _max_entries;
};

class RemoteFilesystem
{
  enum class XattrNegativeCacheOp : uint8_t
  {
    Get,
    List,
  };

public:
  struct BenchmarkResult
  {
    std::string mode;
    uint64_t bytes;
    uint64_t chunk_bytes;
    double seconds;
    double mib_per_second;
  };

  explicit
  RemoteFilesystem(const ClientConfig &config)
    : _pool(config.endpoint.host,config.endpoint.port,config.min_connections,
            config.max_connections,config.idle_connection_timeout,
            config.auth_token),
      _metadata_cache_ttl(std::chrono::seconds(config.metadata_cache_timeout)),
      _direct_read(config.direct_read),
      _read_ahead_size(config.read_ahead_size),
      _read_prefetch_max_depth(config.read_prefetch_max_depth),
      _write_coalesce_size(config.write_coalesce_size),
      _write_max_in_flight(config.write_max_in_flight),
      _write_max_in_flight_bytes(config.write_max_in_flight_bytes),
      _buffered_append(config.buffered_append),
      _eof_trust(std::chrono::seconds(config.eof_trust_timeout))
  {
    _metadata_cache.reserve(kClientMetadataCacheMaxEntries);
    _metadata_negative_cache.reserve(kClientMetadataNegativeCacheMaxEntries);
    _xattr_negative_cache.reserve(kClientXattrNegativeCacheMaxEntries);
    _pool.warmup();
    (void)request(Opcode::Hello,BufferWriter().take());
  }

  ~RemoteFilesystem() noexcept
  {
    // Buffered append is the only source of detached worker threads and
    // staged handle state. With the feature off (the default) teardown must
    // not snapshot or lock the handle registry at all.
    if(!_buffered_append)
      return;
    try
      {
        std::vector<RemoteHandle *> handles;
        {
          std::lock_guard<std::mutex> lock(_open_handles_mutex);
          handles.assign(_open_handles.begin(),_open_handles.end());
        }
        for(auto *handle : handles)
          {
            std::unique_lock<std::mutex> lock(handle->mutex);
            try
              {
                while(handle->buffered_append_worker_running ||
                      !handle->buffered_append_buffer.empty())
                  {
                    if(handle->buffered_append_worker_running)
                      {
                        handle->state_cv.wait(lock,[handle] {
                          return !handle->buffered_append_worker_running;
                        });
                        continue;
                      }
                    flush_buffered_append_inline_locked(handle,&lock);
                  }
              }
            catch(...)
              {
                if(!lock.owns_lock())
                  lock.lock();
                // Destruction cannot report a delayed error. Discarding only
                // undelivered staging is safe; no accepted group is replayed.
                handle->buffered_append_buffer = RawByteBuffer{};
              }
          }
      }
    catch(...)
      {
        // Registry allocation/shutdown races are not recoverable here. The
        // worker barrier below still prevents any pool or handle access after
        // member teardown begins.
      }

    std::unique_lock<std::mutex> lock(_buffered_append_workers_mutex);
    _buffered_append_workers_cv.wait(lock,[this] {
      return _buffered_append_workers == 0;
    });
  }

  BenchmarkResult benchmark_transfer(const std::string &mode,
                                     const uint64_t bytes,
                                     const uint64_t chunk_bytes)
  {
    if(bytes == 0)
      throw std::invalid_argument("benchmark byte count must be > 0");
    if((chunk_bytes == 0) || (chunk_bytes > kMaxPayloadSize))
      throw std::invalid_argument("benchmark chunk must be between 1 and max payload size");

    const auto start = std::chrono::steady_clock::now();
    if(mode == "upload")
      benchmark_upload(bytes,static_cast<uint32_t>(chunk_bytes));
    else if(mode == "download")
      benchmark_download(bytes,static_cast<uint32_t>(chunk_bytes));
    else
      throw std::invalid_argument("benchmark mode must be upload or download");
    const auto end = std::chrono::steady_clock::now();

    const double seconds =
      std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
    const double mib_per_second =
      seconds > 0.0 ? (static_cast<double>(bytes) / 1048576.0) / seconds : 0.0;
    return BenchmarkResult{mode,bytes,chunk_bytes,seconds,mib_per_second};
  }

  struct stat getattr(const std::string_view path)
  {
    // Default-initialised: try_get_cached_attr writes `*st = entry.st`
    // on hit (full struct copy) and returns false without reading on
    // miss, so per-call value-init memset is wasted on the hot path.
    struct stat cached;
    if(try_get_cached_attr(path,&cached))
      return cached;
    throw_if_cached_metadata_negative(path,"cached getattr");

    BufferWriter writer;
    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());

    const uint64_t cache_generation = metadata_cache_generation();
    RawByteBuffer response;
    try
      {
        response = request(Opcode::GetAttr,writer.take());
      }
    catch(const RpcError &error)
      {
        remember_metadata_negative_if_generation(path,error.errnum(),cache_generation);
        throw;
      }
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);

    reader.expect_end();
    remember_attr_if_generation(path,st,cache_generation);
    invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
    return st;
  }

  std::string readlink(const std::string_view path)
  {
    throw_if_cached_metadata_negative(path,"cached readlink");

    BufferWriter writer;
    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());

    const uint64_t cache_generation = metadata_cache_generation();
    RawByteBuffer response;
    try
      {
        response = request(Opcode::ReadLink,writer.take());
      }
    catch(const RpcError &error)
      {
        remember_metadata_negative_if_generation(path,error.errnum(),cache_generation);
        throw;
      }
    BufferReader reader(response);
    std::string target = reader.string();
    reader.expect_end();
    invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
    return target;
  }

  void readdir(const std::string_view path, fuse_dirents_t *buf)
  {
    throw_if_cached_metadata_negative(path,"cached readdir");

    const uint64_t cache_generation = metadata_cache_generation();
    read_directory_pages(
      path,
      cache_generation,
      Opcode::ReadDir,
      [path](BufferWriter *writer, const int64_t cookie)
      {
        writer->reserve(sizeof(uint32_t) + path.size() + sizeof(uint64_t));
        writer->string(path.data(),path.size());
        writer->i64(cookie);
      },
      [this,path,buf](BufferReader *reader)
      {
        return deserialize_dir_entries_into(path,reader,buf);
      },
      [this,path,cache_generation](const RpcError &error)
      {
        remember_metadata_negative_if_generation(path,error.errnum(),cache_generation);
      });
  }

  void readdirplus(const std::string_view path,
                   fuse_dirents_t *buf,
                   const fuse_timeouts_t &timeouts)
  {
    throw_if_cached_metadata_negative(path,"cached readdirplus");

    const uint64_t cache_generation = metadata_cache_generation();
    read_directory_pages(
      path,
      cache_generation,
      Opcode::ReadDirPlus,
      [path](BufferWriter *writer, const int64_t cookie)
      {
        writer->reserve(sizeof(uint32_t) + path.size() + sizeof(uint64_t));
        writer->string(path.data(),path.size());
        writer->i64(cookie);
      },
      [this,path,buf,&timeouts,cache_generation](BufferReader *reader)
      {
        return deserialize_dir_entries_plus_into(path,reader,buf,timeouts,cache_generation);
      },
      [this,path,cache_generation](const RpcError &error)
      {
        remember_metadata_negative_if_generation(path,error.errnum(),cache_generation);
      });
  }

  // Shared body of readdir_fh/readdirplus_fh: snapshot the handle state, fall
  // back to the path-based op when no remote fd exists, otherwise page through
  // the handle opcode and fall back on ENOSYS (old server without the FH
  // opcodes). DeserializePage(page_path,reader)->size_t; PathFallback() is the
  // path-based routine to run when the FH opcode is unsupported.
  template<typename DeserializePage,typename PathFallback>
  void read_directory_fh_pages(RemoteHandle *handle,
                               const Opcode fh_opcode,
                               DeserializePage &&deserialize_page,
                               PathFallback &&fallback)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated, so it remains valid after the lock is unlocked. Same
    // reasoning as the other handle->path snapshot sites in this class.
    const std::string_view path = handle->path;
    const uint64_t remote_fh = handle->remote_fh;
    const bool remote_fh_open = handle->remote_fh_open;

    if(!remote_fh_open)
      {
        lock.unlock();
        fallback();
        return;
      }

    try
      {
        const uint64_t cache_generation = metadata_cache_generation();
        lock.unlock();
        read_directory_pages(
          path,
          cache_generation,
          fh_opcode,
          [remote_fh](BufferWriter *writer, const int64_t cookie)
          {
            writer->reserve(sizeof(uint64_t) + sizeof(uint64_t));
            writer->u64(remote_fh);
            writer->i64(cookie);
          },
          [path,&deserialize_page](BufferReader *reader)
          {
            return deserialize_page(path,reader);
          },
          [](const RpcError &)
          {});
        return;
      }
    catch(const RpcError &error)
      {
        if(error.errnum() != ENOSYS)
          throw;
      }

    fallback();
  }

  void readdir_fh(RemoteHandle *handle, fuse_dirents_t *buf)
  {
    read_directory_fh_pages(
      handle,
      Opcode::ReadDirFH,
      [this,buf](const std::string_view page_path,BufferReader *reader)
      {
        return deserialize_dir_entries_into(page_path,reader,buf);
      },
      [this,handle,buf]()
      {
        readdir(handle->path,buf);
      });
  }

  void readdirplus_fh(RemoteHandle *handle,
                      fuse_dirents_t *buf,
                      const fuse_timeouts_t &timeouts)
  {
    // One generation snapshot for the whole paging sequence, matching the
    // pre-template code (the deserialize lambda must observe a fixed value
    // across pages, not a fresh read per page).
    const uint64_t cache_generation = metadata_cache_generation();
    read_directory_fh_pages(
      handle,
      Opcode::ReadDirPlusFH,
      [this,buf,&timeouts,cache_generation](const std::string_view page_path,BufferReader *reader)
      {
        return deserialize_dir_entries_plus_into(page_path,
                                                 reader,
                                                 buf,
                                                 timeouts,
                                                 cache_generation);
      },
      [this,handle,buf,&timeouts]()
      {
        readdirplus(handle->path,buf,timeouts);
      });
  }

  size_t read_fh(RemoteHandle *handle,
                 char *out,
                 const uint64_t offset,
                 const uint32_t size)
  {
    if(size == 0)
      return 0;

    // Keep the first marker store ahead of the pending-mutation wait, all
    // cached-buffer/EOF returns, direct reads, and prefetch issuance.
    if(!handle->read_path_started.load(std::memory_order_seq_cst))
      handle->read_path_started.store(true,std::memory_order_seq_cst);

    wait_for_read_cache_mutations_drained(handle);

    const bool metrics = metrics_enabled();
    const uint64_t method_start_ns = metrics ? metric_now_ns() : 0;
    metric_observe("client.read.fh.requested_bytes",size);
    size_t out_size = 0;
    // Accumulate maintain_read_prefetch_locked() issue counts across the
    // chunked read loop so metrics are emitted once after handle->mutex
    // releases. prefetch_stale_drops_total combines pops from both stale-drop
    // callsites into one post-unlock metric_count.
    size_t prefetch_issued_total = 0;
    size_t prefetch_stale_drops_total = 0;
    // The chunked-read loop can update several counters per iteration.
    // Accumulate them locally and emit one batched metric_count per non-zero
    // counter after lock.unlock() so metrics work does not run under
    // handle->mutex. The eof counter is folded into the same post-unlock block
    // for consistency.
    size_t buffer_hits_total = 0;
    size_t prefetch_hits_total = 0;
    size_t prefetch_misses_total = 0;
    size_t prefetch_skipped_concurrent_total = 0;
    size_t prefetch_skipped_noncontiguous_total = 0;
    size_t eof_local_total = 0;
    bool eof_seen = false;

    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope read_scope(handle,&lock);

    const uint64_t flush_start_ns = metrics ? metric_now_ns() : 0;
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    wait_for_read_cache_mutations_drained_locked(handle,&lock);
    // Capture the flush duration while flush_start_ns is live, but publish the
    // histogram after unlocking. The value is independent of handle state, and
    // metric_observe does not need to run under handle->mutex.
    const uint64_t flush_before_read_ns = metrics ? (metric_now_ns() - flush_start_ns) : 0;

    // Bookend metric emission shared by the direct and buffered paths. The
    // handle mutex must be released first: the SharedHandleScope dtor will
    // re-lock to decrement active_shared_ops, and holding the mutex through
    // the histogram bumps would pin every other read_fh on this handle
    // behind atomic ops on the metric counters. Each metric carries
    // its own atomic and is independent of handle state. Callers must
    // compute any final_prefetch_depth snapshot before unlocking.
    const auto finish_read_metrics = [&](const size_t returned_bytes)
    {
      lock.unlock();
      if(eof_local_total > 0)
        metric_count("client.read.eof_local",eof_local_total);
      metric_observe("client.read.fh.returned_bytes",returned_bytes);
      if(metrics)
        {
          metric_observe("client.read.flush_before_read_ns",flush_before_read_ns);
          metric_observe("client.read.fh.latency_ns",metric_now_ns() - method_start_ns);
        }
    };

    // EOF memoization: a prior short read proved the file ends at
    // handle->eof_offset. A read at/after that offset returns 0 (the
    // kernel's EOF encoding for a read reply) without any RPC. Trust
    // window applies (0 disables); every buffer invalidation clears
    // eof_known, so a concurrent invalidation cannot be missed.
    if(_eof_trust.count() != 0 && handle->eof_known &&
       (offset >= handle->eof_offset) &&
       (std::chrono::steady_clock::now() < handle->eof_expires_at))
      {
        ++eof_local_total;
        finish_read_metrics(0);
        return 0;
      }

    if(_direct_read)
      {
        // Sequential-continuation fall-through: when this read continues a
        // sequence the buffered tail already tracks, take the buffered path
        // so its prefetch engine (maintain_read_prefetch_locked) overlaps the
        // kernel's inter-call round trip - the direct path pays one full RTT
        // per 1 MiB kernel request (measured ~820us; probe 2026-10-12).
        // Non-sequential/first reads still take the direct path and reset the
        // sequence, exactly as before.
        if(!(handle->read_sequence_valid && offset == handle->read_sequence_next))
          {
            out_size = read_fh_direct_locked(handle,out,offset,size,&lock);
            finish_read_metrics(out_size);
            return out_size;
          }
        // Otherwise fall through to the buffered tail below; the
        // SharedHandleScope and bookkeeping lambda above are already
        // established.
      }

    const uint32_t read_ahead = _read_ahead_size != 0 ? _read_ahead_size :
      std::clamp(size,kAutoReadAheadMin,kAutoReadAheadMax);
    while(out_size < size)
      {
        const uint64_t current_offset = offset + out_size;
        const bool concurrent_read = handle->active_shared_ops > 1;
        if(read_cache_mutations_pending(handle))
          {
            wait_for_read_cache_mutations_drained_locked(handle,&lock);
            continue;
          }
        if(concurrent_read)
          _reset_read_sequence_locked(handle);
        if((current_offset >= handle->read_offset) &&
           (current_offset < (handle->read_offset + handle->read_buffer.size())))
          {
            // Compute buffer_size once from read_buffer.size() and reuse it
            // for the available cached-byte calculation.
            const size_t buffer_size = handle->read_buffer.size();
            const size_t cached_offset = static_cast<size_t>(current_offset - handle->read_offset);
            const size_t available = buffer_size - cached_offset;
            const size_t copy = std::min<size_t>(size - out_size,available);

            ++buffer_hits_total;
            metric_observe("client.read.buffer_hit_bytes",copy);
            const uint64_t copy_start_ns = metrics ? metric_now_ns() : 0;
            std::memcpy(out + out_size,
                        handle->read_buffer.data() + cached_offset,
                        copy);
            if(metrics)
              metric_observe("client.read.copy_to_fuse_ns",metric_now_ns() - copy_start_ns);
            out_size += copy;
            if(!concurrent_read)
              {
                handle->read_sequence_valid = true;
                handle->read_sequence_next = current_offset + copy;
              }
            // Once the cached bytes through a known EOF are consumed, return
            // this short read immediately. The original short ReadFH path
            // does the same; a separate zero-byte RPC adds no file data.
            // The EOF memo's freshness policy still governs later reads.
            if(handle->eof_known && (current_offset + copy == handle->eof_offset))
              break;
            continue;
          }

        const uint32_t need = static_cast<uint32_t>(size - out_size);
        const bool contiguous_read =
          handle->read_sequence_valid && (current_offset == handle->read_sequence_next);
        if(!contiguous_read || concurrent_read)
          {
            if(concurrent_read)
              ++prefetch_skipped_concurrent_total;
            else if(handle->read_sequence_valid)
              ++prefetch_skipped_noncontiguous_total;
            _clear_read_prefetches_locked(handle);
            handle->read_sequential_hits = concurrent_read ? 0 : 1;
            handle->read_prefetch_depth = 1;
          }
        const bool use_read_ahead =
          contiguous_read &&
          !concurrent_read &&
          (handle->read_sequential_hits >= kClientReadAheadSequentialHits);
        const uint32_t requested = use_read_ahead ?
          std::max<uint32_t>(need,read_ahead) : need;
        const uint32_t chunk = std::min<uint32_t>(kMaxReadRequestSize,requested);
        RemoteHandle::ReadPrefetch prefetch;
        const uint64_t read_cache_generation = handle->read_cache_generation;
        const bool have_prefetch =
          _try_take_read_prefetch_locked(handle,
                                         current_offset,
                                         read_cache_generation,
                                         &prefetch,
                                         &prefetch_stale_drops_total);
        RawByteBuffer buffer;
        if(have_prefetch)
          ++prefetch_hits_total;
        else
          {
            ++prefetch_misses_total;
            (void)ensure_remote_fh_locked(handle,&lock);
            buffer.swap(handle->read_spare_buffer);
          }

        lock.unlock();
        // chunk is a clamped local with no relation to handle state; emit its
        // histogram after unlocking so metrics work does not serialize the
        // next concurrent read_fh lock acquisition.
        metric_observe("client.read.requested_bytes",chunk);
        // A prefetched buffer was sized at submission, possibly for a
        // different callback. Snapshot its requested size before wait_size().
        size_t generated_request_size = have_prefetch ? prefetch.buffer->size() : chunk;

        bool prefetch_ok = have_prefetch;
        if(have_prefetch)
          {
            const uint64_t wait_start_ns = metrics ? metric_now_ns() : 0;
            try
              {
                prefetch.buffer->resize_uninitialized(prefetch.request.wait_size());
              }
            catch(const RpcError &error)
              {
                // CT-012 / PR-072: a prefetched read whose server fh died
                // (EBADF) poisons the prefetch; clear the stale fh (only if
                // no newer open replaced it) and fall through to the
                // synchronous guarded path below, which reopens and retries.
                if(error.errnum() != EBADF)
                  throw;
                prefetch_ok = false;
                lock.lock();
                _clear_used_fh_locked(handle,prefetch.fh);
                lock.unlock();
              }
            if(metrics)
              metric_observe("client.read.prefetch_wait_ns",metric_now_ns() - wait_start_ns);
            if(prefetch_ok)
              buffer.swap(*prefetch.buffer);
          }
        if(!prefetch_ok)
          {
            // The fallback path re-reads at `chunk`, not the prefetch's
            // `_read_ahead_size`; the short-read (EOF) check below must
            // compare against the size this iteration's RPC actually asked
            // for or a full non-EOF chunk would seed a false EOF.
            generated_request_size = chunk;
            // CT-012 / PR-072: on EBADF (server lost the handle) clear the
            // stale fh and reopen, then retry the read once. EBADF only: the
            // server never started the op, so a retry is safe; EIO is passed
            // through (ambiguous - the op may have reached the server).
            lock.lock();
            const uint64_t remote_fh2 = ensure_remote_fh_locked(handle,&lock);
            lock.unlock();
            try
              {
                read_fh_remote_into(remote_fh2,current_offset,chunk,&buffer);
              }
            catch(const RpcError &error)
              {
                if(error.errnum() != EBADF)
                  throw;
                lock.lock();
                _clear_used_fh_locked(handle,remote_fh2);
                const uint64_t fresh_fh = ensure_remote_fh_locked(handle,&lock);
                lock.unlock();
                read_fh_remote_into(fresh_fh,current_offset,chunk,&buffer);
              }
          }

        lock.lock();
        if((read_cache_generation != handle->read_cache_generation) ||
           read_cache_mutations_pending(handle))
          {
            handle->read_sequence_valid = false;
            continue;
          }
        handle->read_offset = current_offset;
        handle->read_spare_buffer = std::move(handle->read_buffer);
        handle->read_buffer = std::move(buffer);
        // The buffer is not mutated again in this iteration; the follow-up
        // checks all consult the same size value.
        const size_t fetched_size = handle->read_buffer.size();
        if(fetched_size == 0)
          {
            eof_seen = true;
            handle->read_sequential_hits = 0;
            handle->read_prefetch_depth = 1;
            handle->read_sequence_valid = false;
            break;
          }

        const size_t copy = std::min<size_t>(size - out_size,fetched_size);
        const uint64_t copy_start_ns = metrics ? metric_now_ns() : 0;
        std::memcpy(out + out_size,handle->read_buffer.data(),copy);
        if(metrics)
          metric_observe("client.read.copy_to_fuse_ns",metric_now_ns() - copy_start_ns);
        out_size += copy;
        handle->read_sequence_valid = true;
        handle->read_sequence_next = current_offset + copy;
        // A short server read proves EOF at current_offset + fetched_size;
        // memoize it for the kernel's follow-up EOF-probe read. Compare
        // against the size actually requested, not this callback's quantum.
        if(_eof_trust.count() != 0 && (fetched_size < generated_request_size) &&
           (handle->read_cache_generation == read_cache_generation))
          {
            handle->eof_known = true;
            handle->eof_offset = current_offset + fetched_size;
            handle->eof_expires_at = std::chrono::steady_clock::now() + _eof_trust;
          }
        if(fetched_size == generated_request_size)
          {
            if(!concurrent_read && contiguous_read)
              {
                handle->read_sequential_hits = std::min(handle->read_sequential_hits + 1,
                                                        _read_prefetch_max_depth * 2);
                if(have_prefetch)
                  handle->read_prefetch_depth = std::min(_read_prefetch_max_depth,
                                                         1 + (handle->read_sequential_hits / 2));
              }
            else if(!concurrent_read)
              handle->read_sequential_hits = 1;
            else
              handle->read_sequential_hits = 0;

            if(!concurrent_read && (handle->read_sequential_hits >= kClientReadAheadSequentialHits))
              prefetch_issued_total +=
                maintain_read_prefetch_locked(handle,
                                              current_offset + fetched_size,
                                              read_ahead,
                                              &prefetch_stale_drops_total);
          }
        else
          {
            handle->read_sequential_hits = 0;
            handle->read_prefetch_depth = 1;
            handle->read_sequence_valid = false;
          }
      }

    const size_t final_prefetch_depth = handle->read_prefetches.size();
    finish_read_metrics(out_size);
    if(prefetch_issued_total > 0)
      {
        metric_count("client.read.prefetch_issued",prefetch_issued_total);
        metric_observe("client.read.prefetch_depth",final_prefetch_depth);
      }
    if(prefetch_stale_drops_total > 0)
      metric_count("client.read.prefetch_stale_drops",prefetch_stale_drops_total);
    if(buffer_hits_total > 0)
      metric_count("client.read.buffer_hits",buffer_hits_total);
    if(prefetch_hits_total > 0)
      metric_count("client.read.prefetch_hits",prefetch_hits_total);
    if(prefetch_misses_total > 0)
      metric_count("client.read.prefetch_misses",prefetch_misses_total);
    if(prefetch_skipped_concurrent_total > 0)
      metric_count("client.read.prefetch_skipped_concurrent",prefetch_skipped_concurrent_total);
    if(prefetch_skipped_noncontiguous_total > 0)
      metric_count("client.read.prefetch_skipped_noncontiguous",prefetch_skipped_noncontiguous_total);
    if(eof_seen)
      metric_count("client.read.eof");
    return out_size;
  }

  struct statvfs statfs(const std::string_view path)
  {
    BufferWriter writer;
    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());

    const auto response = request(Opcode::StatFs,writer.take());
    BufferReader reader(response);
    struct statvfs st = deserialize_statvfs(&reader);
    reader.expect_end();
    return st;
  }

  void mkdir(const std::string_view path, const mode_t mode)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(uint32_t));
    writer.string(path.data(),path.size());
    writer.u32(mode);
    (void)request(Opcode::Mkdir,writer.take());
    invalidate_created_path(path,false);
  }

  void unlink(const std::string_view path)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());
    (void)request(Opcode::Unlink,writer.take());
    invalidate_created_path(path,false);
  }

  void rmdir(const std::string_view path)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());
    (void)request(Opcode::Rmdir,writer.take());
    invalidate_created_path(path,true);
  }

  void rename(const std::string_view from,
              const std::string_view to,
              const uint32_t flags = 0)
  {
    // Protocol v11: the Rename payload gained a trailing u32 flags
    // field (renameat2 RENAME_NOREPLACE / RENAME_EXCHANGE); the
    // version bump in common.hpp gates mixed-version peers at the
    // handshake so an old client can never feed a flag-less payload
    // to this server.
    BufferWriter writer;

    writer.reserve(3 * sizeof(uint32_t) + from.size() + to.size());
    writer.string(from.data(),from.size());
    writer.string(to.data(),to.size());
    writer.u32(flags);
    (void)request(Opcode::Rename,writer.take());
    invalidate_attr_cache_path(from,true);
    invalidate_attr_cache_path(to,true);
    invalidate_attr_cache_path(parent_remote_path(from),false);
    invalidate_attr_cache_path(parent_remote_path(to),false);
    invalidate_xattr_negative_cache_path(from,true);
    invalidate_xattr_negative_cache_path(to,true);
  }

  void truncate(const std::string_view path, const off_t size)
  {
    // CT-013 / PR-073: a path-based truncate mutates the file server-side,
    // so it must be ordered after any already-buffered client write data for
    // the same file (or aliases). Without this wait the truncate RPC can be
    // served before in-flight WriteFH data lands, re-shrinking the file and
    // surfacing stale/lost writes. write_fh holds the gate mark; waiting here
    // (with no handle lock held) drains it before the Truncate RPC. Mirrors
    // the fh-based truncate path, which flushes before the RPC.
    wait_for_read_cache_mutations_drained(GateKey{});
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(int64_t));
    writer.string(path.data(),path.size());
    writer.i64(size);
    (void)request(Opcode::Truncate,writer.take());
    invalidate_all_alias_read_buffers_except(nullptr);
    invalidate_attr_cache_path(path,false);
  }

  uint64_t open(const std::string_view path,
                const int flags,
                RemoteHandle *identity_handle = nullptr,
                const bool verify_shared = false)
  {
    // Per-open shared-node contract (lib's fuse_file_info_t
    // verify_shared_identity, set for any node an alias binding was ever
    // added to): verify the leased fh by-fh before any use and defer
    // O_TRUNC past that verification — an unverified replacement inode is
    // never truncated and never adopted. The handle's identity was seeded
    // from the lib's expected identity by the caller (scalar copies only),
    // so the ordinary open path is the production path plus nothing.
    const bool defer_trunc = verify_shared && ((flags & O_TRUNC) != 0);

    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(int32_t));
    writer.string(path.data(),path.size());
    writer.i32(defer_trunc ? (flags & ~O_TRUNC) : flags);
    const auto response = request(Opcode::Open,writer.take());
    BufferReader reader(response);
    const uint64_t remote_fh = reader.u64();

    reader.expect_end();
    invalidate_metadata_negative_cache_path(path,false);

    if(verify_shared)
      {
        // One fresh-FD fgetattr closes the verify-then-open window a
        // path-level check cannot: on identity mismatch the fresh fh is
        // released untouched and the open fails closed. A shared handle
        // that carries no armed identity adopts the verified fstat as its
        // reopen identity instead (this thread is the only identity writer
        // until the handle is published to the kernel).
        try
          {
            const struct stat st = getattr_fh_remote(remote_fh);
            if(identity_handle != nullptr)
              {
                if(identity_handle->reopen_identity_known)
                  {
                    if((st.st_dev != identity_handle->reopen_identity_dev) ||
                       (st.st_ino != identity_handle->reopen_identity_ino))
                      throw RpcError(ESTALE,
                                     "open target differs from expected shared identity");
                  }
                else
                  seed_reopen_identity(identity_handle,st);
              }
            if(defer_trunc)
              {
                truncate_fh_remote(remote_fh,0);
                invalidate_attr_cache_path(path,false);
              }
          }
        catch(...)
          {
            try
              {
                release_fh_remote(remote_fh);
              }
            catch(...)
              {
                // The ESTALE/truncate error remains authoritative.
              }
            throw;
          }
      }
    return remote_fh;
  }

  uint64_t open_read_fh(const std::string_view path,
                        const int flags,
                        RemoteHandle *handle,
                        const bool verify_shared = false)
  {
    // OpenReadFH may both issue a server-side read and populate read_buffer
    // before the first read_fh callback, so it enters the one-way latch too.
    if(!handle->read_path_started.load(std::memory_order_seq_cst))
      handle->read_path_started.store(true,std::memory_order_seq_cst);

    // This handle is registered before OpenReadFH is sent. Alias invalidation
    // can therefore reach it during the response wait. Do not accept bytes
    // from before an outstanding mutation or across a changed generation.
    wait_for_read_cache_mutations_drained(handle);
    std::unique_lock<std::mutex> cache_lock(handle->mutex);
    const uint64_t read_cache_generation = handle->read_cache_generation;
    cache_lock.unlock();

    BufferWriter writer;
    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(int32_t));
    writer.string(path.data(),path.size());
    writer.i32(flags);
    const auto response = request(Opcode::OpenReadFH,writer.take());
    BufferReader reader(response);
    const uint64_t remote_fh = reader.u64();
    bool committed = false;
    SCOPE_EXIT {
      if(cache_lock.owns_lock())
        cache_lock.unlock();
      if(committed)
        return;
      // Parsing/allocation failed after the server opened a real handle.
      // Best-effort Release prevents a per-owner handle leak; the original
      // protocol error remains authoritative over any close error. It must
      // not run under handle->mutex after a response-allocation failure.
      try
        {
          BufferWriter release;
          release.u64(remote_fh);
          (void)request(Opcode::Release,release.take());
        }
      catch(...) {}
    };
    const uint32_t available = reader.u32();
    const size_t initial_size = reader.u32();
    if(available > 1 || initial_size > kOpenReadPrefetchSize ||
       (available == 0 && initial_size != 0))
      throw std::runtime_error("invalid OpenReadFH response");
    const uint8_t *initial = reader.bytes_view(initial_size);
    reader.expect_end();

    if(verify_shared)
      {
        // Shared read-only open: verify the leased fh by-fh BEFORE any
        // prefetch byte is accepted, so a replacement inode's server-side
        // read is discarded together with the open (the SCOPE_EXIT above
        // releases the fh). A shared handle with no armed identity adopts
        // the verified fstat as its reopen identity.
        const struct stat st = getattr_fh_remote(remote_fh);
        if(handle->reopen_identity_known)
          {
            if((st.st_dev != handle->reopen_identity_dev) ||
               (st.st_ino != handle->reopen_identity_ino))
              throw RpcError(ESTALE,
                             "open target differs from expected shared identity");
          }
        else
          seed_reopen_identity(handle,st);
      }

    cache_lock.lock();
    size_t accepted_prefetch_bytes = 0;
    if((available == 1) &&
       (handle->read_cache_generation == read_cache_generation) &&
       !read_cache_mutations_pending(handle))
      {
        handle->read_buffer.resize_uninitialized(initial_size);
        if(initial_size != 0)
          std::memcpy(handle->read_buffer.data(),initial,initial_size);
        handle->read_offset = 0;
        handle->read_sequence_next = 0;
        handle->read_sequence_valid = true;
        if(initial_size < kOpenReadPrefetchSize)
          {
            handle->eof_known = true;
            handle->eof_offset = initial_size;
            handle->eof_expires_at = std::chrono::steady_clock::now() + _eof_trust;
          }
        accepted_prefetch_bytes = initial_size;
      }
    cache_lock.unlock();
    committed = true;
    invalidate_metadata_negative_cache_path(path,false);
    metric_observe("client.open.prefetch_bytes",accepted_prefetch_bytes);
    return remote_fh;
  }

  uint64_t create(const std::string_view path,
                  const mode_t mode,
                  const int flags,
                  RemoteHandle *create_handle)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(uint32_t) + sizeof(int32_t));
    writer.string(path.data(),path.size());
    writer.u32(mode);
    writer.i32(flags);
    const auto response = request(Opcode::Create,writer.take());
    BufferReader reader(response);
    const uint64_t remote_fh = reader.u64();
    bool committed = false;
    SCOPE_EXIT {
      if(committed)
        return;
      // Match OpenReadFH: if parsing a successful open response fails,
      // close the server handle that has not been handed to the caller.
      try
        {
          BufferWriter release;
          release.u64(remote_fh);
          (void)request(Opcode::Release,release.take());
        }
      catch(...) {}
    };
    create_handle->create_attrs.emplace(deserialize_stat(&reader));
    // The server fetched this fstat for the freshly leased fh, so it is the
    // backend identity of the inode the fh names — recorded without any
    // extra RPC. Every later stale-fh reopen validates against it.
    seed_reopen_identity(create_handle,*create_handle->create_attrs);
    reader.expect_end();
    invalidate_created_path(path,false);
    committed = true;
    return remote_fh;
  }

  // Shared write-abort recovery: normalize the buffer, then finish the
  // read-cache mutation invalidation if no write data is still pending.
  void abort_read_cache_mutation_locked(RemoteHandle *handle,
                                        std::unique_lock<std::mutex> *lock)
  {
    if(!lock->owns_lock())
      lock->lock();
    // CT-027 / PR-115: drain-and-drop every remaining write inflight before
    // deciding whether the flag can clear. Previously, leftover inflights
    // kept has_pending_write_data_locked true and the flag stayed set
    // forever, so every later read on THIS handle blocked indefinitely
    // before reaching its own drain. Draining waits each inflight with the
    // mutex dropped (they may complete or fail with the transport already
    // broken; either way the data is discarded), pops them, then normalizes
    // state so the flag always clears.
    while(!handle->write_inflights.empty())
      {
        auto inflight = std::move(handle->write_inflights.front());
        handle->write_inflights.pop_front();
        handle->write_inflight_bytes -= inflight.size;
        lock->unlock();
        try
          {
            inflight.request.wait();
          }
        catch(...)
          {
            // Swallow: the transport is already failing; this data is
            // being discarded.
          }
        lock->lock();
      }
    if(!has_pending_write_data_locked(handle))
      {
        invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
        clear_read_cache_mutation_pending_locked(handle);
      }
  }

  // One WriteFH RPC for an append transaction or its ABORT. A busy reply is
  // the server's explicit proof that no byte was written, so only that reply
  // is retried. Transport errors remain ambiguous and are never replayed.
  uint32_t append_write_rpc(const uint64_t remote_fh,
                            const char *data,
                            const size_t size,
                            const off_t off,
                            const uint64_t txid,
                            const uint64_t logical_size,
                            const uint32_t tx_flags,
                            const RequestCredentials &credentials,
                            std::shared_ptr<RawByteBuffer> payload_owner = nullptr)
  {
    bool retry_immediately = true;
    for(;;)
      {
        BufferWriter writer;
        writer.reserve(kWriteFHRequestHeaderSize);
        writer.u64(remote_fh);
        writer.i64(off);
        writer.u32(static_cast<uint32_t>(size));
        writer.u64(txid);
        writer.u64(logical_size);
        writer.u32(tx_flags);
        const auto response = request(Opcode::WriteFH,
                                      writer.take(),
                                      reinterpret_cast<const uint8_t *>(data),
                                      size,
                                      credentials,
                                      payload_owner);
        BufferReader reader(response);
        const uint32_t wrote = reader.u32();
        const uint32_t retry_before_write = reader.u32();
        reader.expect_end();
        if(retry_before_write == 0)
          {
            if(wrote > size)
              throw RpcError(EIO,"overlong remote append write");
            return wrote;
          }
        if((retry_before_write != 1) || (wrote != 0))
          throw RpcError(EIO,"invalid busy append response");
        metric_count("client.append.retry_before_write",1);
        if(std::exchange(retry_immediately,false))
          continue;
        std::this_thread::sleep_for(std::chrono::microseconds(50));
      }
  }

  void abort_append_rpc(const uint64_t remote_fh,
                        const uint64_t txid,
                        const uint64_t logical_size,
                        const RequestCredentials &credentials) noexcept
  {
    try
      {
        (void)append_write_rpc(remote_fh,nullptr,0,0,txid,logical_size,
                               kWriteAppendAbort,credentials);
      }
    catch(...)
      {
        // The original (possibly ambiguous) RPC error remains authoritative.
        // Release/server disconnect cleanup owns any gate left by a failed
        // best-effort ABORT; replaying the original data would be unsafe.
      }
  }

  uint64_t prepare_append_write_locked(RemoteHandle *handle,
                                       std::unique_lock<std::mutex> *lock)
  {
    begin_write_epoch_locked(handle,lock);
    invalidate_attr_cache_path(handle->path,false);
    try
      {
        return ensure_remote_fh_locked(handle,lock);
      }
    catch(...)
      {
        abort_read_cache_mutation_locked(handle,lock);
        throw;
      }
  }

  // Deliver one owned or borrowed payload as an ordered EOF transaction.
  // Caller has admitted the write and prepared the mutation epoch; no handle
  // mutex or WriterHandleScope is acquired here. Buffered workers therefore
  // drain independently of producers, flush, and release waiters.
  int append_write_fh_payload(RemoteHandle *handle,
                              const uint64_t remote_fh,
                              const char *data,
                              const size_t size,
                              const off_t off,
                              const RequestCredentials &credentials,
                              std::shared_ptr<RawByteBuffer> payload_owner = nullptr)
  {
    std::unique_lock<std::mutex> lock(handle->mutex,std::defer_lock);
    // This is held across RPCs deliberately: it is the per-handle append
    // call serializer, not handle->mutex and not the server's gate mutex.
    std::lock_guard<std::mutex> append_lock(handle->append_mutex);
    lock.lock();
    uint64_t txid = ++handle->append_next_tx_id;
    if(txid == 0)
      txid = ++handle->append_next_tx_id;
    handle->append_tx_id = txid;
    handle->append_logical_size = size;
    handle->append_credentials = credentials;
    handle->append_tx_active = true;
    lock.unlock();

    size_t total = 0;
    bool short_write = false;
    // Buffered groups are one BEGIN|END RPC. The server always closes that
    // transaction on a definitive short/error reply, while disconnect cleanup
    // owns an ambiguous one. Sending ABORT after the latter could reuse the
    // old numeric fh against a reconnected server.
    const bool self_terminating_single_rpc =
      (payload_owner != nullptr) && (size <= kMaxWriteSize);
    try
      {
        while(total < size)
          {
            const uint32_t chunk = read_write_chunk_size(size - total,kMaxWriteSize);
            uint32_t flags = 0;
            if(total == 0)
              flags |= kWriteAppendBegin;
            if(total + chunk == size)
              flags |= kWriteAppendEnd;
            const uint32_t wrote = append_write_rpc(
              remote_fh,data + total,chunk,off + static_cast<off_t>(total),
              txid,size,flags,credentials,payload_owner);
            if(wrote > chunk)
              throw RpcError(EIO,"overlong remote append write");
            total += wrote;
            if(wrote < chunk)
              {
                short_write = true;
                break;
              }
          }
      }
    catch(...)
      {
        const std::exception_ptr error = std::current_exception();
        if(!self_terminating_single_rpc)
          abort_append_rpc(remote_fh,txid,size,credentials);
        lock.lock();
        handle->append_tx_active = false;
        handle->append_tx_id = 0;
        handle->append_logical_size = 0;
        handle->append_credentials = {};
        abort_read_cache_mutation_locked(handle,&lock);
        if(total > 0)
          return static_cast<int>(total);
        std::rethrow_exception(error);
      }

    if(short_write && !self_terminating_single_rpc)
      abort_append_rpc(remote_fh,txid,size,credentials);
    lock.lock();
    handle->append_tx_active = false;
    handle->append_tx_id = 0;
    handle->append_logical_size = 0;
    handle->append_credentials = {};
    finish_read_cache_mutation_if_drained_locked(handle,&lock);
    lock.unlock();
    if(short_write && (total == 0))
      throw RpcError(EIO,"short remote append write");
    return static_cast<int>(total);
  }

  int append_write_fh(RemoteHandle *handle,
                      const char *data,
                      const size_t size,
                      const off_t off,
                      const int write_flags)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    WriterHandleScope writer_scope(handle,&lock);
    throw_latched_write_error_locked(handle);
    if(handle->buffered_append_failed)
      throw RpcError(EIO,"buffered append delivery previously failed");
    const RequestCredentials credentials = g_request_credentials;
    if(_buffered_append)
      return buffered_append_write_fh_locked(handle,data,size,off,write_flags,
                                             credentials,&lock);

    const uint64_t remote_fh = prepare_append_write_locked(handle,&lock);
    lock.unlock();
    return append_write_fh_payload(handle,remote_fh,data,size,off,credentials);
  }

  void release_buffered_append_worker() noexcept
  {
    std::lock_guard<std::mutex> lock(_buffered_append_workers_mutex);
    --_buffered_append_workers;
    // Notify before unlocking: unlocking this mutex is the worker's final
    // filesystem access, so teardown cannot destroy the CV beneath a later
    // notifier call.
    _buffered_append_workers_cv.notify_all();
  }

  bool start_buffered_append_worker_locked(RemoteHandle *handle)
  {
    if(handle->buffered_append_worker_running ||
       handle->buffered_append_buffer.empty())
      return handle->buffered_append_worker_running;

    {
      std::lock_guard<std::mutex> lock(_buffered_append_workers_mutex);
      if(_buffered_append_workers >= kBufferedAppendMaxWorkers)
        return false;
      ++_buffered_append_workers;
    }
    handle->buffered_append_worker_running = true;
    try
      {
        std::thread([this,handle] { buffered_append_worker_main(handle); }).detach();
      }
    catch(...)
      {
        handle->buffered_append_worker_running = false;
        release_buffered_append_worker();
        return false;
      }
    return true;
  }

  void fail_buffered_append_locked(RemoteHandle *handle,
                                   const std::exception_ptr error,
                                   std::unique_lock<std::mutex> *lock,
                                   const bool response_completed)
  {
    handle->buffered_append_failed = true;
    handle->buffered_append_inflight = false;
    handle->buffered_append_buffer = RawByteBuffer{};
    if(!handle->write_error)
      handle->write_error = error;

    // A transport/parse failure has an indeterminate backend outcome. Never
    // reopen or reuse that server handle through a later pool connection.
    bool remote_fh_ambiguous = !response_completed;
    if(!response_completed)
      {
        try
          {
            std::rethrow_exception(error);
          }
        catch(const RpcError &rpc_error)
          {
            remote_fh_ambiguous = (rpc_error.errnum() == EBADF) ||
                                  (rpc_error.errnum() == EIO) ||
                                  (rpc_error.errnum() == EPROTO);
          }
        catch(...)
          {
          }
      }
    if(remote_fh_ambiguous)
      {
        handle->remote_fh_open = false;
        handle->remote_fh = 0;
      }
    abort_read_cache_mutation_locked(handle,lock);
    handle->state_cv.notify_all();
  }

  // Move the staged group into an owned payload and deliver it as one
  // ordered server-EOF transaction. Shared by the detached worker and the
  // synchronous inline fallback so both use identical owned-transport and
  // exact-reply rules. Caller holds handle->mutex; it is dropped for the RPC
  // and reacquired before return. On failure the group is discarded (never
  // replayed) and latched via fail_buffered_append_locked; *error_out then
  // carries the failure to a caller that reports it directly.
  void deliver_staged_buffered_append_locked(RemoteHandle *handle,
                                             std::unique_lock<std::mutex> *lock,
                                             std::exception_ptr *error_out)
  {
    *error_out = nullptr;
    std::shared_ptr<RawByteBuffer> payload;
    try
      {
        payload = std::make_shared<RawByteBuffer>();
        *payload = std::move(handle->buffered_append_buffer);
      }
    catch(...)
      {
        // Ownership allocation failed before delivery. These bytes were not
        // acknowledged by a returned callback; never leave them for a later
        // flush to send as if the failed admission had succeeded.
        *error_out = std::current_exception();
        fail_buffered_append_locked(handle,*error_out,lock,true);
        return;
      }
    const RequestCredentials credentials = handle->buffered_append_credentials;
    const off_t offset = handle->buffered_append_offset;
    const uint64_t remote_fh = handle->remote_fh;
    handle->buffered_append_inflight = true;
    // A producer waiting for staging headroom can now own the next group
    // while this delivery is the sole flight on the handle.
    handle->state_cv.notify_all();
    lock->unlock();

    bool response_completed = false;
    try
      {
        const int wrote = append_write_fh_payload(
          handle,remote_fh,reinterpret_cast<const char *>(payload->data()),
          payload->size(),offset,credentials,payload);
        response_completed = true;
        if(wrote < 0 || static_cast<size_t>(wrote) != payload->size())
          throw RpcError(EIO,"inexact buffered append write");
      }
    catch(...)
      {
        *error_out = std::current_exception();
      }

    lock->lock();
    handle->buffered_append_inflight = false;
    // Wake pending-data waiters even on success: an inline caller is not
    // necessarily a scope owner whose release would broadcast, and this is
    // the moment inflight stops holding has_pending_write_data_locked true.
    handle->state_cv.notify_all();
    if(*error_out)
      fail_buffered_append_locked(handle,*error_out,lock,response_completed);
  }

  void buffered_append_worker_main(RemoteHandle *handle) noexcept
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    try
      {
        for(;;)
          {
            handle->state_cv.wait(lock,[handle] {
              return !handle->buffered_append_admitting;
            });
            // The admission gate pauses this worker while a producer stages;
            // a failure latched by another drainer permanently rejects
            // further delivery, so never dispatch a group after it.
            if(handle->buffered_append_failed)
              break;
            if(handle->buffered_append_buffer.empty())
              {
                finish_read_cache_mutation_if_drained_locked(handle,&lock);
                if(handle->buffered_append_buffer.empty())
                  break;
                continue;
              }

            std::exception_ptr error;
            deliver_staged_buffered_append_locked(handle,&lock,&error);
            if(error)
              break;
          }
      }
    catch(...)
      {
        // No exception may escape a detached thread. Preserve its first
        // delivery error, discard all undelivered successors, and prevent
        // any subsequent reopen/reuse of this ambiguous remote handle.
        if(!lock.owns_lock())
          lock.lock();
        handle->buffered_append_failed = true;
        handle->buffered_append_inflight = false;
        // A producer may own buffered_append_admitting while this worker was
        // unlocked. It clears that admission itself after observing failure.
        handle->buffered_append_buffer = RawByteBuffer{};
        handle->append_tx_active = false;
        handle->append_tx_id = 0;
        handle->append_logical_size = 0;
        handle->append_credentials = {};
        handle->remote_fh_open = false;
        handle->remote_fh = 0;
        if(!handle->write_error)
          handle->write_error = std::current_exception();
        _invalidate_read_buffer_locked(handle);
        if(!has_pending_write_data_locked(handle))
          clear_read_cache_mutation_pending_locked(handle);
      }

    if(!lock.owns_lock())
      lock.lock();
    // Once this flag is false and the mutex is released, release/destruction
    // may free the handle. Do not dereference it afterwards.
    handle->buffered_append_worker_running = false;
    handle->state_cv.notify_all();
    lock.unlock();
    release_buffered_append_worker();
  }

  // Start no worker (capacity exceeded or creation failed): deliver the one
  // staged group inline instead. This shares the worker's owned-transport and
  // exact-reply checks but reports failure directly to the active drainer.
  void flush_buffered_append_inline_locked(RemoteHandle *handle,
                                           std::unique_lock<std::mutex> *lock)
  {
    // A latched failure permanently rejects further append delivery on this
    // handle: every failure path discards staging, so a staged group cannot
    // coexist with the latch. Discard again here (defense in depth) so a
    // drained group can never dispatch after a failed acceptance and no
    // drain loop can spin on a group the latch refuses to deliver.
    if(handle->buffered_append_failed)
      {
        handle->buffered_append_buffer = RawByteBuffer{};
        return;
      }
    std::exception_ptr error;
    deliver_staged_buffered_append_locked(handle,lock,&error);
    if(error)
      {
        // The active drainer receives this error directly. Leave any older
        // first error intact, but do not report this same error twice unless
        // the common latching drain below catches and stores it again.
        if(handle->write_error == error)
          handle->write_error = nullptr;
        std::rethrow_exception(error);
      }
    finish_read_cache_mutation_if_drained_locked(handle,lock);
  }

  int buffered_append_write_fh_locked(RemoteHandle *handle,
                                      const char *data,
                                      const size_t size,
                                      const off_t off,
                                      const int write_flags,
                                      const RequestCredentials &credentials,
                                      std::unique_lock<std::mutex> *lock)
  {
    const int effective_flags = handle->flags | write_flags;
    const uint64_t max_offset =
      static_cast<uint64_t>(std::numeric_limits<off_t>::max());
    const bool valid_offset = (off >= 0) &&
      (static_cast<uint64_t>(off) <= max_offset) &&
      (size <= max_offset - static_cast<uint64_t>(off));
    const bool strict = ((effective_flags & (O_SYNC | O_DSYNC | O_DIRECT)) != 0) ||
                        (size > kBufferedAppendCoalesceSize) || !valid_offset;
    try
      {
        if(strict)
          {
            // Ordered synchronous bypass: retire every earlier accepted group
            // before issuing this callback through the unchanged strict path.
            flush_pending_writes_and_invalidate_attr_locked(handle,lock);
            throw_latched_write_error_locked(handle);
            if(handle->buffered_append_failed)
              throw RpcError(EIO,"buffered append delivery previously failed");
            const uint64_t remote_fh = prepare_append_write_locked(handle,lock);
            lock->unlock();
            return append_write_fh_payload(handle,remote_fh,data,size,off,credentials);
          }

        // Do not open a new mutation epoch while waiting for headroom. The
        // worker may finish and clear the preceding epoch during this wait.
        for(;;)
          {
            const bool same_credentials = !handle->buffered_append_buffer.empty() &&
              (handle->buffered_append_credentials.uid == credentials.uid) &&
              (handle->buffered_append_credentials.gid == credentials.gid);
            const bool group_fits = same_credentials &&
              (size <= kBufferedAppendCoalesceSize - handle->buffered_append_buffer.size()) &&
              (handle->buffered_append_buffer.size() + size <=
               max_offset - static_cast<uint64_t>(handle->buffered_append_offset));
            if(handle->buffered_append_buffer.empty() || group_fits)
              break;
            handle->state_cv.wait(*lock,[handle] {
              return handle->buffered_append_failed ||
                     handle->buffered_append_buffer.empty() ||
                     !handle->buffered_append_worker_running;
            });
            throw_latched_write_error_locked(handle);
            if(handle->buffered_append_failed)
              throw RpcError(EIO,"buffered append delivery previously failed");
            if(!handle->buffered_append_worker_running &&
               !handle->buffered_append_buffer.empty())
              flush_buffered_append_inline_locked(handle,lock);
          }

        // Keep any existing worker from finishing the preceding epoch or
        // exiting while preparation drops the handle mutex. The admission is
        // itself pending data; a finish whose check predates it rechecks after
        // alias invalidation and therefore cannot clear this newer epoch.
        handle->buffered_append_admitting = true;
        (void)prepare_append_write_locked(handle,lock);
        // Preparation drops the mutex during alias invalidation; recheck a
        // worker failure before accepting any caller bytes.
        throw_latched_write_error_locked(handle);
        if(handle->buffered_append_failed)
          throw RpcError(EIO,"buffered append delivery previously failed");
        if(handle->buffered_append_buffer.empty())
          {
            handle->buffered_append_buffer.reserve(kBufferedAppendCoalesceSize);
            handle->buffered_append_credentials = credentials;
            handle->buffered_append_offset = off;
          }
        const size_t buffered = handle->buffered_append_buffer.size();
        handle->buffered_append_buffer.resize_uninitialized(buffered + size);
        std::memcpy(handle->buffered_append_buffer.data() + buffered,data,size);
        handle->write_deferred.store(true,std::memory_order_release);
        notify_write_deferred();
        handle->buffered_append_admitting = false;
        handle->state_cv.notify_all();
        if(!handle->buffered_append_worker_running)
          {
            if(!start_buffered_append_worker_locked(handle))
              flush_buffered_append_inline_locked(handle,lock);
          }
        return static_cast<int>(size);
      }
    catch(...)
      {
        handle->buffered_append_admitting = false;
        handle->state_cv.notify_all();
        abort_read_cache_mutation_locked(handle,lock);
        throw;
      }
  }

  // Linux can select any writable handle of an inode for FUSE_WRITE_CACHE.
  // Its offset is authoritative, even when the selected handle is O_APPEND.
  // Reuse the exclusive envelope to drain earlier writes, invalidate aliases,
  // and retry only an EBADF that proves the old remote handle was gone. A
  // short write is checked after that envelope so its post-invalidation runs.
  int cached_writeback_write_fh(RemoteHandle *handle,
                                const char *data,
                                const size_t size,
                                const off_t off)
  {
    const bool metrics = metrics_enabled();
    const uint64_t method_start_ns = metrics ? metric_now_ns() : 0;
    metric_observe("client.write.fh.requested_bytes",size);
    const RequestCredentials credentials = g_request_credentials;
    int wrote = 0;
    bool page_attempted = false;
    std::exception_ptr prior_error;
    try
      {
        exclusive_fh_op_ebadf_retry(handle,[&](const uint64_t remote_fh) {
          // The envelope latches failures from earlier acknowledged writes.
          // Report such a failure before touching this page; do not replace it
          // with a new error or discard it through the writeback abort path.
          // Defer the throw until after the retry envelope: an earlier EBADF
          // is not proof that this page's current remote handle is stale.
          page_attempted = false;
          {
            std::lock_guard<std::mutex> lock(handle->mutex);
            if(handle->write_error)
              {
                prior_error = std::exchange(handle->write_error,nullptr);
                return;
              }
          }
          page_attempted = true;
          wrote = write_fh_remote(remote_fh,data,size,off,credentials,true);
        });
        if(prior_error)
          std::rethrow_exception(prior_error);
        if(wrote < 0 || static_cast<size_t>(wrote) != size)
          throw RpcError(EIO,"short cached writeback");
      }
    catch(...)
      {
        // The kernel may issue writepage and fsync on different threads. Keep
        // a final failure of this page for fsync as well as returning it now.
        // There is no new pending buffer/inflight to discard on this path.
        if(page_attempted)
          {
            // A transport/parse failure can leave the remote mutation
            // ambiguous. Conservatively invalidate again without replaying
            // the page or discarding any later pending write state.
            try
              {
                invalidate_all_alias_read_buffers_except(handle);
                invalidate_attr_cache_path(handle->path,false);
                invalidate_xattr_negative_cache_path(handle->path,false);
              }
            catch(...)
              {
                // The original write error remains authoritative.
              }
            std::lock_guard<std::mutex> lock(handle->mutex);
            if(!handle->write_error)
              handle->write_error = std::current_exception();
          }
        throw;
      }

    metric_count("client.write.cache_positional_requests");
    metric_observe("client.write.cache_positional_bytes",size);
    metric_observe("client.write.fh.accepted_bytes",size);
    if(metrics)
      metric_observe("client.write.fh.latency_ns",metric_now_ns() - method_start_ns);
    return wrote;
  }

  int write_fh(RemoteHandle *handle,
               const char *data,
               const size_t size,
               const off_t off,
               const bool writepage = false,
               const int write_flags = 0)
  {
    if(size == 0)
      return 0;
    // Ordinary O_APPEND writes always use a server-side EOF transaction.
    // Negotiated writeback makes writable append handles FOPEN_DIRECT_IO, so
    // two mounts cannot independently choose the same cached EOF. If Linux
    // selects an append handle for a foreign dirty page, only that explicit
    // writepage takes the dedicated positional path below. The open-time-only
    // flag snapshot means flag-only F_SETFL(O_APPEND) changes remain a
    // pre-existing limitation.
    if((handle->flags & O_APPEND) != 0)
      {
        if(!writepage)
          return append_write_fh(handle,data,size,off,write_flags);
        return cached_writeback_write_fh(handle,data,size,off);
      }

    const bool metrics = metrics_enabled();
    const uint64_t method_start_ns = metrics ? metric_now_ns() : 0;
    metric_observe("client.write.fh.requested_bytes",size);
    const uint64_t lock_start_ns = metrics ? metric_now_ns() : 0;
    std::unique_lock<std::mutex> lock(handle->mutex);
    WriterHandleScope writer_scope(handle,&lock);
    // An earlier write's async failure retired by someone else (reader
    // settle, stat, exclusive op) is reported here, once.
    throw_latched_write_error_locked(handle);
    const RequestCredentials write_credentials = g_request_credentials;
    // Capture the lock-wait delta while lock_start_ns is live, but publish the
    // histogram after unlocking. The value is independent of handle state, and
    // metric_observe does not need to run under handle->mutex.
    const uint64_t lock_wait_ns = metrics ? (metric_now_ns() - lock_start_ns) : 0;
    begin_write_epoch_locked(handle,&lock);
    invalidate_attr_cache_path(handle->path,false);

    // The chunked-write loop can update several counters per iteration.
    // Accumulate them locally and emit one batched metric_count per non-zero
    // counter after lock.unlock(). Histogram observations stay inside the loop
    // because summing them would lose distribution data.
    size_t coalesced_chunks_total = 0;
    size_t buffered_chunks_total = 0;
    size_t async_flushes_total = 0;
    size_t sync_flushes_total = 0;

    size_t total = 0;
    try
      {
        // Ensure the server handle is open before the flush/async helpers below
        // read handle->remote_fh, matching every other _fh op. Returns
        // immediately when already open; unwinds through the catch below on
        // failure so the read-cache mutation bookkeeping is cleared.
        (void)ensure_remote_fh_locked(handle,&lock);
        while(total < size)
          {
            const uint64_t chunk_offset = static_cast<uint64_t>(off + static_cast<off_t>(total));
            const auto *chunk_data = reinterpret_cast<const uint8_t *>(data + total);
            const size_t remaining = size - total;

            if(!handle->write_buffer.empty())
              {
                const bool append_mode = ((handle->flags & O_APPEND) != 0);
                // Hoist write_buffer.size() — the only mutation in this branch is
                // the resize_uninitialized below, after which we don't reread.
                // Saves 3 redundant member-deref + size loads per coalesce iter.
                const size_t buffer_size = handle->write_buffer.size();
                const uint64_t buffered_end = handle->write_offset + buffer_size;
                const bool same_credentials =
                  (handle->write_credentials.uid == write_credentials.uid) &&
                  (handle->write_credentials.gid == write_credentials.gid);
                const bool contiguous = same_credentials &&
                  (append_mode || (chunk_offset == buffered_end));

                if(contiguous && (buffer_size < _write_coalesce_size))
                  {
                    const size_t room = _write_coalesce_size - buffer_size;
                    const size_t append = std::min<size_t>(remaining,room);

                    ++coalesced_chunks_total;
                    metric_observe("client.write.coalesced_bytes",append);
                    // Promote only when a contiguous run needs the space;
                    // an isolated 4 KiB write should not pin a 1 MiB buffer.
                    if(buffer_size + append > handle->write_buffer.capacity())
                      handle->write_buffer.reserve(_write_coalesce_size);
                    handle->write_buffer.resize_uninitialized(buffer_size + append);
                    const uint64_t copy_start_ns = metrics ? metric_now_ns() : 0;
                    std::memcpy(handle->write_buffer.data() + buffer_size,chunk_data,append);
                    if(metrics)
                      metric_observe("client.write.copy_from_fuse_ns",metric_now_ns() - copy_start_ns);
                    total += append;
                    if((buffer_size + append) == _write_coalesce_size)
                      {
                        if(can_start_async_write_locked(handle))
                          start_async_write_locked(handle);
                        else if(total < size)
                          advance_write_window_locked(handle,&lock);
                      }
                    continue;
                  }

                if(can_start_async_write_locked(handle))
                  {
                    ++async_flushes_total;
                    start_async_write_locked(handle);
                  }
                else
                  {
                    ++sync_flushes_total;
                    advance_write_window_locked(handle,&lock);
                  }
                continue;
              }

            const size_t buffered = std::min<size_t>(remaining,_write_coalesce_size);
            handle->write_offset = chunk_offset;
            const uint64_t copy_start_ns = metrics ? metric_now_ns() : 0;
            handle->write_buffer.resize_uninitialized(buffered);
            std::memcpy(handle->write_buffer.data(),chunk_data,buffered);
            if(metrics)
              metric_observe("client.write.copy_from_fuse_ns",metric_now_ns() - copy_start_ns);
            handle->write_credentials = write_credentials;
            ++buffered_chunks_total;
            metric_observe("client.write.buffered_bytes",buffered);
            total += buffered;
            if((handle->flags & O_APPEND) == 0)
              {
                // After resize_uninitialized(buffered) above, write_buffer.size() ==
                // buffered exactly; reuse the local for both flush gates.
                const bool buffer_full = (buffered == _write_coalesce_size);
                if(buffer_full && can_start_async_write_locked(handle))
                  {
                    ++async_flushes_total;
                    start_async_write_locked(handle);
                  }
                else if(buffer_full && (total < size))
                  {
                    ++sync_flushes_total;
                    advance_write_window_locked(handle,&lock);
                    // The next loop iteration starts the full buffer through
                    // the normal async gate.
                  }
              }
          }

        if((handle->flags & O_APPEND) != 0)
          {
            flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
            finish_read_cache_mutation_if_drained_locked(handle,&lock);
          }
        else
          {
            defer_write_window_locked(handle,&lock);
          }
      }
    catch(...)
      {
        abort_read_cache_mutation_locked(handle,&lock);
        throw;
      }

    // Keep writer admission until scope exit. With metrics off, let that
    // destructor release the lock instead of dropping and reacquiring it.
    if(metrics)
      lock.unlock();
    metric_observe("client.write.fh.accepted_bytes",total);
    if(metrics)
      {
        metric_observe("client.write.fh.lock_wait_ns",lock_wait_ns);
        metric_observe("client.write.fh.latency_ns",metric_now_ns() - method_start_ns);
      }
    if(coalesced_chunks_total > 0)
      metric_count("client.write.coalesced_chunks",coalesced_chunks_total);
    if(buffered_chunks_total > 0)
      metric_count("client.write.buffered_chunks",buffered_chunks_total);
    if(async_flushes_total > 0)
      metric_count("client.write.async_flushes",async_flushes_total);
    if(sync_flushes_total > 0)
      metric_count("client.write.sync_flushes",sync_flushes_total);
    return static_cast<int>(total);
  }

  int write_fh_remote(const uint64_t remote_fh,
                      const char *data,
                      const size_t size,
                      const off_t off,
                      const RequestCredentials &credentials,
                      const bool cached_writeback = false,
                      const uint32_t sync_flags = 0)
  {
    size_t total = 0;

    while(total < size)
      {
        const uint32_t chunk = read_write_chunk_size(size - total,kMaxWriteSize);
        BufferWriter writer;

        writer.reserve(kWriteFHRequestHeaderSize);
        writer.u64(remote_fh);
        writer.i64(off + static_cast<off_t>(total));
        writer.u32(chunk);
        writer.u64(0);  // append_tx_id: never an EOF transaction here
        writer.u64(0);  // logical_size
        // The sync request (v18) rides only on the final chunk; earlier
        // chunks of a split write are ordinary positioned writes.
        const bool last_chunk = (size - total) == chunk;
        writer.u32((cached_writeback ? kWriteCachePositional : 0U) |
                   (last_chunk ? sync_flags : 0U));

        try
          {
            const uint64_t request_start_ns = metrics_enabled() ? metric_now_ns() : 0;
            const auto response = request(Opcode::WriteFH,
                                          writer.take(),
                                          reinterpret_cast<const uint8_t *>(data + total),
                                          chunk,
                                          credentials);
            if(request_start_ns != 0)
              metric_observe("client.write.remote_sync_request_ns",
                             metric_now_ns() - request_start_ns);
            metric_observe("client.write.remote_sync_request_bytes",chunk);
            BufferReader reader(response);
            const uint32_t wrote = reader.u32();
            const uint32_t retry_before_write = reader.u32();
            reader.expect_end();
            if(retry_before_write != 0)
              {
                if(wrote != 0)
                  throw RpcError(EIO,"busy write response reported committed data");
                metric_count("client.write.retry_before_write",1);
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
              }
            total += wrote;
            // A short server write (< chunk, e.g. a signal-interrupted or
            // ENOSPC-bound ::pwrite on the server) ends the loop and the
            // partial `total` is returned to FUSE as a completed short
            // write: the kernel then reports `total` to the application's
            // write(), which is free to retry the remainder — standard
            // POSIX short-write semantics, not an error. The async flush
            // paths (wait_inflight_write_locked /
            // flush_write_buffer_sync_locked) instead treat a short commit
            // as RpcError(EIO,"short remote write") because their callers
            // have no partial-count contract to rely on.
            if(wrote < chunk)
              break;
          }
        catch(const RpcError &)
          {
            if(total > 0)
              return static_cast<int>(total);
            throw;
          }
      }

    return static_cast<int>(total);
  }

  struct stat getattr_fh(RemoteHandle *handle, const bool bypass_path_cache = false)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated, so it remains valid after the lock is unlocked.
    const std::string_view path = handle->path;

    if(handle->create_attrs)
      {
        // libfuse's immediate create-entry fgetattr must be answered by this
        // callback. Consume once, after the same pending-write exclusion as
        // an ordinary handle stat, and never retain open-time attributes as
        // a long-lived cache entry.
        struct stat created = *handle->create_attrs;
        handle->create_attrs.reset();
        lock.unlock();
        metric_count("client.fgetattr.create_attributes_used");
        return created;
      }

    struct stat cached;
    if(!bypass_path_cache && try_get_cached_attr(path,&cached))
      {
        // Emit cache-hit metrics outside handle->mutex. The SharedHandleScope
        // dtor re-locks to decrement active_shared_ops, but metric_count does
        // not need to run while the handle lock is held.
        lock.unlock();
        metric_count("client.fgetattr.cache_hits");
        metric_count("client.fgetattr.rpcs_avoided");
        return cached;
      }

    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    const uint64_t cache_generation = metadata_cache_generation();
    lock.unlock();
    metric_count("client.fgetattr.cache_misses");
    struct stat st;
    // CT-012: fgetattr is idempotent; retry once on EBADF (server lost the
    // handle; reopen by path) or EIO (transport died; pool redials).
    try
      {
        st = getattr_fh_remote(remote_fh);
      }
    catch(const RpcError &error)
      {
        if(bypass_path_cache ||
           ((error.errnum() != EBADF) && (error.errnum() != EIO)))
          throw;
        lock.lock();
        const uint64_t fresh_fh = reopen_stale_fh(handle,lock,remote_fh);
        lock.unlock();
        st = getattr_fh_remote(fresh_fh);
      }

    if(!bypass_path_cache)
      {
        remember_attr_if_generation(path,st,cache_generation);
        invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
      }
    return st;
  }

  struct stat getattr_fh_remote(const uint64_t remote_fh)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t));
    writer.u64(remote_fh);
    const auto response = request(Opcode::FGetAttr,writer.take());
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);

    reader.expect_end();
    return st;
  }

  // Exclusive per-handle mutation envelope: invalidate aliases, take the
  // handle lock, flush pending writes, drop read state, ensure the remote fh,
  // run fn(remote_fh), then re-invalidate aliases/attr/xattr. Shared by
  // truncate_fh, fallocate_fh and the same-handle copy_file_range branch.
  template<typename F>
  decltype(auto) exclusive_fh_op(RemoteHandle *handle, F &&fn)
  {
    invalidate_all_alias_read_buffers_except(handle);
    std::unique_lock<std::mutex> lock(handle->mutex);
    ExclusiveHandleScope exclusive(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    _invalidate_read_buffer_locked(handle);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated, and the ExclusiveHandleScope keeps the handle live across
    // the unlock+RPC+invalidate sequence, so a string_view is safe.
    const std::string_view path = handle->path;

    lock.unlock();

    const auto post_invalidate = [&]() {
      invalidate_all_alias_read_buffers_except(handle);
      invalidate_attr_cache_path(path,false);
      invalidate_xattr_negative_cache_path(path,false);
    };

    if constexpr (std::is_void_v<std::invoke_result_t<F,uint64_t>>)
      {
        fn(remote_fh);
        post_invalidate();
      }
    else
      {
        auto result = fn(remote_fh);
        post_invalidate();
        return result;
      }
  }

  // CT-047: EBADF-only reopen-and-retry for non-idempotent exclusive fh
  // ops (truncate/fallocate). EBADF means the server lost the handle, so
  // the op never started server-side and one reopen+retry is safe; EIO
  // and everything else propagate - the op may have reached the server,
  // and a blind retry could run it twice. Used-fh guard: clear
  // remote_fh_open only if no newer open replaced it.
  template<typename F>
  void exclusive_fh_op_ebadf_retry(RemoteHandle *handle, F &&fn)
  {
    // One reopen+retry, bounded: a second EBADF (e.g. reopen with
    // unwritable flags) propagates to the caller. No outer retry.
    exclusive_fh_op(handle,[&](const uint64_t remote_fh) {
      try
        {
          fn(remote_fh);
        }
      catch(const RpcError &error)
        {
          if(error.errnum() != EBADF)
            throw;
          std::unique_lock<std::mutex> lock(handle->mutex);
          _clear_used_fh_locked(handle,remote_fh);
          const uint64_t fresh_fh = ensure_remote_fh_locked(handle,&lock);
          lock.unlock();
          fn(fresh_fh);
        }
    });
  }

  void truncate_fh(RemoteHandle *handle,
                   const off_t size,
                   const bool allow_path_reopen = true)
  {
    const auto operation = [&](const uint64_t remote_fh) {
      truncate_fh_remote(remote_fh,size);
    };
    if(allow_path_reopen)
      exclusive_fh_op_ebadf_retry(handle,operation);
    else
      exclusive_fh_op(handle,operation);
  }

  void truncate_fh_remote(const uint64_t remote_fh, const off_t size)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + sizeof(int64_t));
    writer.u64(remote_fh);
    writer.i64(size);
    (void)request(Opcode::FTruncate,writer.take());
  }

  void release_fh(RemoteHandle *handle)
  {
    std::vector<std::exception_ptr> flush_errors;
    uint64_t remote_fh = 0;
    bool remote_fh_open = false;

    {
      std::unique_lock<std::mutex> lock(handle->mutex);
      ExclusiveHandleScope exclusive(handle,&lock);
      handle->closing = true;
      handle->state_cv.notify_all();
      // Normally append_write_fh has already ended its transaction before the
      // exclusive scope admits release. Keep an explicit abort path for an
      // interrupted/error-latched transaction so no server inode gate can
      // outlive this handle.
      if(handle->append_tx_active && !handle->buffered_append_worker_running)
        {
          const uint64_t remote_fh = handle->remote_fh;
          const uint64_t txid = handle->append_tx_id;
          const uint64_t logical_size = handle->append_logical_size;
          const RequestCredentials credentials = handle->append_credentials;
          lock.unlock();
          try
            {
              (void)append_write_rpc(remote_fh,nullptr,0,0,txid,logical_size,
                                     kWriteAppendAbort,credentials);
            }
          catch(...)
            {
              flush_errors.push_back(std::current_exception());
            }
          lock.lock();
          handle->append_tx_active = false;
          handle->append_tx_id = 0;
          handle->append_logical_size = 0;
          handle->append_credentials = {};
        }
      if(drain_pending_writes_for_release_locked(handle,&lock,&flush_errors))
        invalidate_attr_cache_path(handle->path,false);
      if(handle->write_error)
        flush_errors.insert(flush_errors.begin(),std::exchange(handle->write_error,nullptr));
      if(handle->read_cache_mutation_pending)
        {
          invalidate_read_buffers_after_remote_mutation_locked(handle,&lock);
          clear_read_cache_mutation_pending_locked(handle);
        }
      remote_fh = handle->remote_fh;
      remote_fh_open = handle->remote_fh_open;
      handle->remote_fh_open = false;
      handle->remote_fh = 0;
      _clear_buffers_locked(handle);
    }

    if(remote_fh_open)
      {
        try
          {
            release_fh_remote(remote_fh);
          }
        catch(...)
          {
            // Coalesce any release-handshake failure into the same vector so
            // a single combined throw below reports every failure source.
            flush_errors.push_back(std::current_exception());
          }
      }

    if(flush_errors.empty())
      return;

    // Coalesce all collected errors into one throw. The first RpcError's
    // errno/message drive the thrown object (so errno-driven callers see the
    // same status they always have); every other message is appended for
    // diagnostics. A pure non-RpcError set falls back to a runtime_error.
    int primary_errnum = 0;
    std::string primary_message;
    bool have_primary = false;
    std::string others;
    const auto append_other = [&others](const std::string_view message) {
      if(!others.empty())
        others += ", ";
      others += message;
    };
    for(auto &eptr : flush_errors)
      {
        try
          {
            std::rethrow_exception(eptr);
          }
        catch(const RpcError &err)
          {
            if(!have_primary)
              {
                primary_errnum = err.errnum();
                primary_message = err.what();
                have_primary = true;
              }
            else
              {
                append_other(err.what());
              }
          }
        catch(const std::exception &err)
          {
            append_other(err.what());
          }
        catch(...)
          {
            append_other("unknown exception");
          }
      }

    if(!have_primary)
      throw std::runtime_error("release collected errors: " + others);
    if(others.empty())
      throw RpcError(primary_errnum,primary_message);
    throw RpcError(primary_errnum,
                   primary_message + " (release also collected: " + others + ")");
  }

  void release_fh_remote(const uint64_t remote_fh)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t));
    writer.u64(remote_fh);
    // Fire-and-forget. The kernel ignores a FUSE release result; flush(2) is
    // the close path that reports deferred write errors. Waiting for the
    // remote close here serialized a full round trip behind every close and
    // slowed open/read/close and create/write/close. The connection reader
    // consumes the eventual response, and a lost response is harmless: the
    // server also closes handles when the session disconnects.
    (void)request_async(Opcode::Release,writer.take());
  }

  void flush_fh(RemoteHandle *handle)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    // A concurrent settle can pop an inflight and drop handle->mutex while
    // waiting for its reply. The queue then looks empty before that settle
    // relocks and latches an error. Exclude shared drainers until every
    // detached wait has rejoined, so flush cannot consume an empty-queue
    // snapshot and miss the error that is still in flight.
    WriterHandleScope writer_scope(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    // Report but keep the latch: FUSE_FLUSH fires for every close of a
    // shared description, including a fork child's close-on-exec copy that
    // ignores the result. Clearing here would hide the failure from the
    // writer's own close. write/fsync clear it; release discards it.
    if(handle->write_error)
      std::rethrow_exception(handle->write_error);
  }

  void fsync_fh(RemoteHandle *handle, const bool datasync)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    // Same ordering requirement as flush_fh: wait for concurrent settling
    // drainers before checking write_error and sending the remote fsync.
    WriterHandleScope writer_scope(handle,&lock);
    if(try_fsync_with_final_write_locked(handle,&lock,datasync))
      return;
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    throw_latched_write_error_locked(handle);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    lock.unlock();
    // CT-012: fsync is idempotent; retry once on EBADF or EIO.
    try
      {
        fsync_fh_remote(remote_fh,datasync);
      }
    catch(const RpcError &error)
      {
        if((error.errnum() != EBADF) && (error.errnum() != EIO))
          throw;
        lock.lock();
        const uint64_t fresh_fh = reopen_stale_fh(handle,lock,remote_fh);
        lock.unlock();
        fsync_fh_remote(fresh_fh,datasync);
      }
  }

  // Protocol 18 fsync fold. When a plain positioned handle holds only one
  // coalesced buffer and nothing in flight, send that buffer as one WriteFH
  // that the server follows with fsync/fdatasync before replying: one round
  // trip instead of a write then an FSync. With writes already in flight the
  // ordinary drain overlaps the buffer with them, so folding saves nothing
  // and the ordinary path runs. Returns true when the fold made the data
  // durable. On EBADF (server lost the handle, nothing written) the bytes
  // are put back for the ordinary path's reopen-and-retry. Any other
  // failure is latched exactly as the ordinary drain latches it (buffer
  // discarded, gate released) and reported by this fsync; it is never
  // replayed, so a server fsync error cannot be hidden by a later fsync.
  bool try_fsync_with_final_write_locked(RemoteHandle *handle,
                                         std::unique_lock<std::mutex> *lock,
                                         const bool datasync)
  {
    if(((handle->flags & (O_APPEND | O_SYNC | O_DSYNC)) != 0) ||
       handle->write_error ||
       handle->write_buffer.empty() ||
       !handle->write_inflights.empty() ||
       !handle->remote_fh_open)
      return false;

    RawByteBuffer staged;
    staged.swap(handle->write_buffer);
    const uint64_t offset = handle->write_offset;
    const uint64_t remote_fh = handle->remote_fh;
    const RequestCredentials credentials = handle->write_credentials;
    handle->write_offset = 0;
    handle->write_credentials = {};
    const size_t expected = staged.size();
    lock->unlock();
    std::exception_ptr failure;
    try
      {
        const int wrote = write_fh_remote(remote_fh,
                                          reinterpret_cast<const char *>(staged.data()),
                                          expected,
                                          static_cast<off_t>(offset),
                                          credentials,
                                          false,
                                          kWriteSync | (datasync ? kWriteSyncData : 0U));
        if((wrote < 0) || (static_cast<size_t>(wrote) != expected))
          throw RpcError(EIO,"short remote write");
      }
    catch(const RpcError &error)
      {
        if(error.errnum() == EBADF)
          {
            // Nothing reached the file. Writers are excluded by the caller's
            // WriterHandleScope, so the buffer is still empty.
            lock->lock();
            handle->write_buffer.swap(staged);
            handle->write_offset = offset;
            handle->write_credentials = credentials;
            metric_count("client.fsync.fold_fallbacks");
            return false;
          }
        failure = std::current_exception();
      }
    catch(...)
      {
        failure = std::current_exception();
      }
    lock->lock();
    invalidate_attr_cache_path(handle->path,false);
    if(failure)
      {
        if(!handle->write_error)
          handle->write_error = failure;
        metric_count("client.fsync.fold_failures");
        abort_read_cache_mutation_locked(handle,lock);
        return false;
      }
    metric_count("client.fsync.folded");
    invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
    finish_read_cache_mutation_if_drained_locked(handle,lock);
    return true;
  }

  void fsync_fh_remote(const uint64_t remote_fh, const bool datasync)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + sizeof(int32_t));
    writer.u64(remote_fh);
    writer.i32(datasync ? 1 : 0);
    (void)request(Opcode::FSync,writer.take());
  }

  // Per-fd advisory lock. Mirrors fsync_fh's structure: take the handle's
  // mutex briefly to ensure the remote fd is open, then drop it before the
  // RPC so a blocking LOCK_SH/LOCK_EX without LOCK_NB doesn't pin the
  // handle mutex. EWOULDBLOCK from the server (LOCK_NB and contended) is
  // surfaced to the caller via RpcError.
  void flock_fh(RemoteHandle *handle, const int op, const uint64_t request_unique)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    lock.unlock();

    BufferWriter writer;
    writer.reserve(sizeof(uint64_t) + sizeof(int32_t));
    writer.u64(remote_fh);
    writer.i32(op);
    // take() moves the buffer out, so build the payload once and re-send a
    // copy on every retry.
    const std::vector<uint8_t> payload = writer.take();
    try
      {
        (void)request(Opcode::Flock,std::vector<uint8_t>(payload));
      }
    catch(const RpcError &error)
      {
        // The server forces LOCK_NB so a contended blocking flock cannot
        // pin a server worker (a blocked holder would park a worker until
        // the connection drops). POSIX flock(2) without LOCK_NB must
        // block until the lock is available: translate the server's
        // EWOULDBLOCK into a client-side backoff retry. A caller that
        // asked for LOCK_NB keeps the immediate error.
        //
        // Concurrency cap: a blocked flock consumes one client-side retry
        // thread for its whole wait, so unbounded waiters could starve the
        // client's FUSE worker pool and deadlock the mount (the holder's
        // UNLOCK reply would never be serviced). The loop IS interruptible:
        // each iteration checks fuse_request_interrupted() for a
        // FUSE_INTERRUPT recorded against this request's unique id and
        // surfaces EINTR, so a signalled waiter gives up its slot. Cap
        // concurrent waiters below the FUSE worker count; excess blocking
        // requests fail with EWOULDBLOCK.
        if((error.errnum() != EWOULDBLOCK) ||
           ((op & LOCK_NB) != 0))
          throw;
        // FUSE default max_background is 12; the client's own reader pool
        // defaults to 8. A cap of 4 keeps blocked flock waits well below
        // both, so the mount's normal request flow continues.
        if(_blocking_lock_waiters.fetch_add(1,std::memory_order_acq_rel) >=
           kMaxConcurrentBlockingLockWaiters)
          {
            _blocking_lock_waiters.fetch_sub(1,std::memory_order_acq_rel);
            throw RpcError(EWOULDBLOCK,"too many concurrent blocking flocks");
          }
        // RAII: every exit path (success, transport error, EOF on a broken
        // connection) must release the waiter slot.
        BlockingLockWaiterGuard waiter_guard{_blocking_lock_waiters};
        (void)waiter_guard;
        for(;;)
          {
            std::this_thread::sleep_for(kBlockingLockRetryDelay);
            // EINTR: the kernel sent FUSE_INTERRUPT for this request while
            // we were retrying. POSIX requires a blocked flock to return
            // EINTR on signal; the vendored libfuse records the interrupt
            // by unique id (fuse_request_interrupted) and clears it when
            // this request's reply is sent.
            if(fuse_request_interrupted(request_unique))
              throw RpcError(EINTR,"flock interrupted");
            try
              {
                (void)request(Opcode::Flock,std::vector<uint8_t>(payload));
                return;
              }
            catch(const RpcError &retry_error)
              {
                if(retry_error.errnum() != EWOULDBLOCK)
                  throw;
              }
          }
      }
  }

  // POSIX record lock via the Lock/GetLock opcodes (P-2). Returns 0 on
  // success; for F_GETLK fills *fl with the conflicting lock (l_type
  // F_UNLCK when free) and returns 0; conflicts on F_SETLK surface as
  // RpcError(EAGAIN) -> -EAGAIN to the kernel. F_SETLKW (blocking) is
  // retried client-side on EAGAIN (same backoff + waiter cap as the
  int posix_lock_op(RemoteHandle *handle,
                    const int cmd,
                    struct flock *fl,
                    const uint64_t lock_owner,
                    const uint32_t pid,
                    const uint64_t request_unique)
  {
    const bool probe = (cmd == F_GETLK);
    // F_GETLK probes for a conflict with the lock the caller WOULD place:
    // the caller's l_type (F_RDLCK vs F_WRLCK) determines which held
    // locks conflict; the server's F_OFD_GETLK applies those compatibility
    // rules.
    const int type = fl->l_type;
    const int64_t start = fl->l_start;
    const int64_t len = fl->l_len;
    // libfuse's flush path synthesizes an unlock even when no lock was ever
    // acquired. Only client-wide acquisition intent proves this is a no-op:
    // cleanup can arrive in a different process or open description from an
    // earlier acquisition, so a per-handle shortcut would be unsafe. Any
    // acquisition attempt, including a failed one, permanently disarms it.
    const bool whole_file_unlock =
      (cmd == F_SETLK || cmd == F_SETLKW) && type == F_UNLCK &&
      fl->l_whence == SEEK_SET && start == 0 && len == 0;
    if(whole_file_unlock &&
       !_posix_lock_acquisition_attempted.load(std::memory_order_acquire))
      {
        metric_count("client.fuse.noop_unlock_suppressed");
        return 0;
      }
    if(!probe && type != F_UNLCK)
      _posix_lock_acquisition_attempted.store(true,std::memory_order_release);

    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    lock.unlock();

    BufferWriter writer;
    writer.reserve(2 * sizeof(uint64_t) + 2 * sizeof(int64_t) + 2 * sizeof(uint32_t));
    writer.u64(remote_fh);
    writer.i32(type);
    writer.i64(start);
    writer.i64(len);
    writer.u64(lock_owner);
    writer.u32(pid);
    // take() moves the buffer out, so keep one copy of the payload and
    // re-send a fresh copy on every retry.
    const std::vector<uint8_t> payload = writer.take();

    RawByteBuffer response;
    if(probe)
      {
        response = request(Opcode::GetLock,std::vector<uint8_t>(payload));
      }
    else
      {
        try
          {
            response = request(Opcode::Lock,std::vector<uint8_t>(payload));
          }
        catch(const RpcError &error)
          {
            // P-2a: the server uses non-blocking F_OFD_SETLK, so a
            // contended lock surfaces EAGAIN (== EWOULDBLOCK on Linux).
            // POSIX F_SETLKW must block until the lock is free; retry
            // client-side exactly like the flock loop. F_SETLK callers
            // and non-conflict errors keep the immediate error. The wait
            // is interruptible: each iteration checks
            // fuse_request_interrupted() and surfaces EINTR when the
            // kernel sent FUSE_INTERRUPT for this request. Concurrent
            // waiters are bounded below the FUSE worker count; when the
            // cap is hit the call fails with ENOLCK (a POSIX-listed
            // error for fcntl locking, unlike EAGAIN which callers do
            // not expect from a blocking set).
            if((error.errnum() != EAGAIN && error.errnum() != EWOULDBLOCK) ||
               (cmd != F_SETLKW))
              throw;
            if(_blocking_lock_waiters.fetch_add(1,std::memory_order_acq_rel) >=
               kMaxConcurrentBlockingLockWaiters)
              {
                _blocking_lock_waiters.fetch_sub(1,std::memory_order_acq_rel);
                throw RpcError(ENOLCK,"too many concurrent blocking setlks");
              }
            BlockingLockWaiterGuard waiter_guard{_blocking_lock_waiters};
            (void)waiter_guard;
            for(;;)
              {
                std::this_thread::sleep_for(kBlockingLockRetryDelay);
                // EINTR: see the flock loop above for the mechanism.
                if(fuse_request_interrupted(request_unique))
                  throw RpcError(EINTR,"setlkw interrupted");
                try
                  {
                    response = request(Opcode::Lock,
                                       std::vector<uint8_t>(payload));
                    break;
                  }
                catch(const RpcError &retry_error)
                  {
                    if(retry_error.errnum() != EAGAIN &&
                       retry_error.errnum() != EWOULDBLOCK)
                      throw;
                  }
              }
          }
      }

    if(!probe)
      {
        return 0;
      }

    BufferReader reader(response);
    const int reply_type = reader.i32();
    const uint32_t reply_pid = reader.u32();
    const uint64_t reply_start = reader.u64();
    const uint64_t reply_end = reader.u64();
    reader.expect_end();
    // The server marks "to EOF" with ~0; translate back to the POSIX
    // convention l_len == 0.
    constexpr uint64_t kPosixLockWholeFileReply = ~0ULL;
    fl->l_type = static_cast<short>(reply_type);
    fl->l_whence = SEEK_SET;
    fl->l_start = static_cast<off_t>(reply_start);
    fl->l_len = (reply_end == kPosixLockWholeFileReply)
      ? 0
      : static_cast<off_t>(reply_end - reply_start + 1);
    fl->l_pid = static_cast<pid_t>(reply_pid);
    return 0;
  }

  void fallocate_fh(RemoteHandle *handle,
                    const int mode,
                    const off_t offset,
                    const off_t length)
  {
    exclusive_fh_op_ebadf_retry(handle,[&](const uint64_t remote_fh) {
      fallocate_fh_remote(remote_fh,mode,offset,length);
    });
  }

  void fallocate_fh_remote(const uint64_t remote_fh,
                           const int mode,
                           const off_t offset,
                           const off_t length)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + sizeof(int32_t) + 2 * sizeof(int64_t));
    writer.u64(remote_fh);
    writer.i32(mode);
    writer.i64(offset);
    writer.i64(length);
    (void)request(Opcode::FAllocate,writer.take());
  }

  // syncfs(2) must also cover appends this client accepted locally: a staged
  // group is invisible to the server-side SyncFs barrier until delivered.
  // Drain every open handle's buffered append work first (worker flight,
  // staging, and an in-progress admission), then issue the server barrier.
  // Handles being closed drain through their own release path, so an EBADF
  // admission race there is that closer's business, not a syncfs data error.
  // Drain failures are latched for the handle's writer and reported here
  // without clearing the latch, matching flush_fh's report-but-keep rule
  // (release still reports and discards it at close).
  std::exception_ptr drain_buffered_appends_for_syncfs()
  {
    if(!_buffered_append)
      return nullptr;
    std::vector<RemoteHandle *> handles;
    {
      std::lock_guard<std::mutex> lock(_open_handles_mutex);
      handles.assign(_open_handles.begin(),_open_handles.end());
      // Pin every snapshot entry: unregister_handle waits for settle_holds
      // to reach zero, so a concurrent close cannot free a handle while
      // this drain works on it. Each pin is released as soon as its
      // handle's pass completes.
      for(auto *handle : handles)
        ++handle->settle_holds;
    }
    std::exception_ptr first_error;
    for(auto *handle : handles)
      {
        // Unpin unconditionally at scope exit: the body continues past the
        // release for idle handles, and a leaked pin would hang the next
        // unregister_handle of this handle forever.
        SCOPE_EXIT
        {
          std::lock_guard<std::mutex> lock(_open_handles_mutex);
          --handle->settle_holds;
          _open_handles_cv.notify_all();
        };
        try
          {
            std::unique_lock<std::mutex> lock(handle->mutex);
            // An idle handle whose append delivery already failed is still
            // reportable: its writer may not have observed the latch yet,
            // and syncfs must not return success over a failed accepted
            // write. The latch stays in place (flush_fh contract): write
            // and fsync report and clear it; release discards it. A
            // completed failure is therefore never lost and never consumed
            // by an unrelated read or settle.
            const bool has_buffered_append_work =
              handle->buffered_append_worker_running ||
              !handle->buffered_append_buffer.empty() ||
              handle->buffered_append_admitting;
            if(!has_buffered_append_work && !handle->write_error)
              continue;
            ExclusiveHandleScope exclusive(handle,&lock);
            flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
            if(!first_error && handle->write_error)
              first_error = handle->write_error;
          }
        catch(const RpcError &error)
          {
            if((error.errnum() != EBADF) && !first_error)
              first_error = std::current_exception();
          }
        catch(...)
          {
            if(!first_error)
              first_error = std::current_exception();
          }
      }
    return first_error;
  }

  void syncfs()
  {
    const std::exception_ptr drain_error = drain_buffered_appends_for_syncfs();
    BufferWriter writer;

    (void)request(Opcode::SyncFs,writer.take());
    if(drain_error)
      std::rethrow_exception(drain_error);
  }

  size_t copy_file_range_fh(RemoteHandle *src_handle,
                            const off_t src_off,
                            RemoteHandle *dst_handle,
                            const off_t dst_off,
                            const size_t size,
                            const unsigned int flags)
  {
    // Non-owning views: handle->path is immutable post-construction so the
    // views remain valid for the lifetime of *_handle. Saves two
    // std::string allocations per copy_file_range call.
    const std::string_view src_path = src_handle->path;
    const std::string_view dst_path = dst_handle->path;

    if(src_handle == dst_handle)
      {
        // exclusive_fh_op owns the single pre-invalidation for this branch.
        return exclusive_fh_op(src_handle,[&](const uint64_t remote_fh) {
          return copy_file_range_fh_remote(remote_fh,src_off,remote_fh,
                                           dst_off,size,flags);
        });
      }

    invalidate_all_alias_read_buffers_except(dst_handle);
    RemoteHandle *first_handle = src_handle;
    RemoteHandle *second_handle = dst_handle;
    if(std::less<RemoteHandle *>()(second_handle,first_handle))
      std::swap(first_handle,second_handle);

    std::unique_lock<std::mutex> first_lock(first_handle->mutex);
    ExclusiveHandleScope first_exclusive(first_handle,&first_lock);
    std::unique_lock<std::mutex> second_lock(second_handle->mutex);
    ExclusiveHandleScope second_exclusive(second_handle,&second_lock);

    std::unique_lock<std::mutex> *src_lock =
      (src_handle == first_handle) ? &first_lock : &second_lock;
    std::unique_lock<std::mutex> *dst_lock =
      (dst_handle == first_handle) ? &first_lock : &second_lock;

    flush_pending_writes_and_invalidate_attr_locked(src_handle,src_lock);
    flush_pending_writes_and_invalidate_attr_locked(dst_handle,dst_lock);
    _invalidate_read_buffer_locked(dst_handle);

    const uint64_t src_remote_fh = ensure_remote_fh_locked(src_handle,src_lock);
    const uint64_t dst_remote_fh = ensure_remote_fh_locked(dst_handle,dst_lock);

    second_lock.unlock();
    first_lock.unlock();
    const size_t copied = copy_file_range_fh_remote(src_remote_fh,
                                                    src_off,
                                                    dst_remote_fh,
                                                    dst_off,
                                                    size,
                                                    flags);

    invalidate_all_alias_read_buffers_except(dst_handle);
    invalidate_attr_cache_path(src_path,false);
    invalidate_attr_cache_path(dst_path,false);
    invalidate_xattr_negative_cache_path(src_path,false);
    invalidate_xattr_negative_cache_path(dst_path,false);
    return copied;
  }

  size_t copy_file_range_fh_remote(const uint64_t src_remote_fh,
                                   const off_t src_off,
                                   const uint64_t dst_remote_fh,
                                   const off_t dst_off,
                                   const size_t size,
                                   const unsigned int flags)
  {
    BufferWriter writer;

    writer.reserve(3 * sizeof(uint64_t) + 2 * sizeof(int64_t) + sizeof(uint32_t));
    writer.u64(src_remote_fh);
    writer.i64(src_off);
    writer.u64(dst_remote_fh);
    writer.i64(dst_off);
    writer.u64(size);
    writer.u32(flags);

    const auto response = request(Opcode::CopyFileRange,writer.take());
    BufferReader reader(response);
    const uint64_t copied = reader.u64();

    reader.expect_end();
    return static_cast<size_t>(copied);
  }

  StatxData statx(const std::string_view path,
                  const uint32_t flags,
                  const uint32_t mask)
  {
    throw_if_cached_metadata_negative(path,"cached statx");

    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + 2 * sizeof(uint32_t));
    writer.string(path.data(),path.size());
    writer.u32(flags);
    writer.u32(mask);

    const uint64_t cache_generation = metadata_cache_generation();
    RawByteBuffer response;
    try
      {
        response = request(Opcode::StatX,writer.take());
      }
    catch(const RpcError &error)
      {
        remember_metadata_negative_if_generation(path,error.errnum(),cache_generation);
        throw;
      }
    BufferReader reader(response);
    StatxData st = deserialize_statx(&reader);

    reader.expect_end();
    invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
    return st;
  }

  StatxData statx_fh(RemoteHandle *handle,
                     const uint32_t flags,
                     const uint32_t mask)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    lock.unlock();
    return statx_fh_remote(remote_fh,flags,mask);
  }

  StatxData statx_fh_remote(const uint64_t remote_fh,
                            const uint32_t flags,
                            const uint32_t mask)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + 2 * sizeof(uint32_t));
    writer.u64(remote_fh);
    writer.u32(flags);
    writer.u32(mask);

    const auto response = request(Opcode::StatXFH,writer.take());
    BufferReader reader(response);
    StatxData st = deserialize_statx(&reader);

    reader.expect_end();
    return st;
  }

  struct stat chmod(const std::string_view path, const mode_t mode)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(uint32_t));
    writer.string(path.data(),path.size());
    writer.u32(mode);
    const auto response = request(Opcode::Chmod,writer.take());
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);
    reader.expect_end();
    invalidate_attr_cache_path(path,false);
    return st;
  }

  struct stat fchmod(RemoteHandle *handle, const mode_t mode)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated; SharedHandleScope keeps the handle live across the
    // unlock+RPC+invalidate sequence.
    const std::string_view path = handle->path;

    lock.unlock();
    struct stat st = fchmod_remote(remote_fh,mode);
    invalidate_attr_cache_path(path,false);
    return st;
  }

  struct stat fchmod_remote(const uint64_t remote_fh, const mode_t mode)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + sizeof(uint32_t));
    writer.u64(remote_fh);
    writer.u32(mode);
    const auto response = request(Opcode::FChmod,writer.take());
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);
    reader.expect_end();
    return st;
  }

  void chown(const std::string_view path, const uid_t uid, const gid_t gid)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + 2 * sizeof(uint32_t));
    writer.string(path.data(),path.size());
    writer.u32(static_cast<uint32_t>(uid));
    writer.u32(static_cast<uint32_t>(gid));
    (void)request(Opcode::Chown,writer.take());
    invalidate_attr_cache_path(path,false);
  }

  void fchown(RemoteHandle *handle, const uid_t uid, const gid_t gid)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated; SharedHandleScope keeps the handle live across the
    // unlock+RPC+invalidate sequence.
    const std::string_view path = handle->path;

    lock.unlock();
    fchown_remote(remote_fh,uid,gid);
    invalidate_attr_cache_path(path,false);
  }

  void fchown_remote(const uint64_t remote_fh, const uid_t uid, const gid_t gid)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + 2 * sizeof(uint32_t));
    writer.u64(remote_fh);
    writer.u32(static_cast<uint32_t>(uid));
    writer.u32(static_cast<uint32_t>(gid));
    (void)request(Opcode::FChown,writer.take());
  }

  void utimens(const std::string_view path, const std::array<timespec,2> &tv)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + 4 * sizeof(int64_t));
    writer.string(path.data(),path.size());
    write_timespec_pair(&writer,tv);
    (void)request(Opcode::Utimens,writer.take());
    invalidate_attr_cache_path(path,false);
  }

  void futimens(RemoteHandle *handle, const std::array<timespec,2> &tv)
  {
    std::unique_lock<std::mutex> lock(handle->mutex);
    SharedHandleScope shared(handle,&lock);
    flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
    const uint64_t remote_fh = ensure_remote_fh_locked(handle,&lock);
    // Non-owning view: handle->path is set in the constructor and never
    // mutated; SharedHandleScope keeps the handle live across the
    // unlock+RPC+invalidate sequence.
    const std::string_view path = handle->path;

    lock.unlock();
    futimens_remote(remote_fh,tv);
    invalidate_attr_cache_path(path,false);
  }

  void futimens_remote(const uint64_t remote_fh, const std::array<timespec,2> &tv)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint64_t) + 4 * sizeof(int64_t));
    writer.u64(remote_fh);
    write_timespec_pair(&writer,tv);
    (void)request(Opcode::FUTimens,writer.take());
  }

  struct stat symlink(const std::string_view target, const std::string_view path)
  {
    BufferWriter writer;

    writer.reserve(2 * sizeof(uint32_t) + target.size() + path.size());
    writer.string(target.data(),target.size());
    writer.string(path.data(),path.size());

    const uint64_t cache_generation = metadata_cache_generation();
    const auto response = request(Opcode::Symlink,writer.take());
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);

    reader.expect_end();
    remember_attr_if_generation(path,st,cache_generation);
    invalidate_metadata_negative_cache_path(path,false);
    invalidate_attr_cache_path(parent_remote_path(path),false);
    invalidate_xattr_negative_cache_path(path,false);
    return st;
  }

  struct stat link(const std::string_view from, const std::string_view to)
  {
    BufferWriter writer;

    writer.reserve(2 * sizeof(uint32_t) + from.size() + to.size());
    writer.string(from.data(),from.size());
    writer.string(to.data(),to.size());

    const auto response = request(Opcode::Link,writer.take());
    BufferReader reader(response);
    struct stat st = deserialize_stat(&reader);

    reader.expect_end();
    // Invalidate aliases before capturing the generation used by the fresh
    // reply; capturing the old generation would suppress the new link stat.
    invalidate_attr_cache_path(from,false);
    invalidate_attr_cache_path(parent_remote_path(to),false);
    const uint64_t cache_generation = metadata_cache_generation();
    remember_attr_if_generation(to,st,cache_generation);
    invalidate_metadata_negative_cache_path(to,false);
    invalidate_xattr_negative_cache_path(to,false);
    return st;
  }

  void mknod(const std::string_view path, const mode_t mode, const dev_t rdev)
  {
    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size() + sizeof(uint32_t) + sizeof(uint64_t));
    writer.string(path.data(),path.size());
    writer.u32(mode);
    writer.u64(static_cast<uint64_t>(rdev));
    (void)request(Opcode::Mknod,writer.take());
    invalidate_created_path(path,false);
  }

  void setxattr(const std::string_view path,
                const std::string_view name,
                const char *value,
                const size_t size,
                const int flags)
  {
    BufferWriter writer;

    writer.reserve(2 * sizeof(uint32_t) + path.size() + name.size()
                   + sizeof(uint32_t) + size + sizeof(int32_t));
    writer.string(path.data(),path.size());
    writer.string(name.data(),name.size());
    writer.u32(size);
    writer.bytes(value,size);
    writer.i32(flags);
    (void)request(Opcode::SetXattr,writer.take());
    invalidate_attr_cache_path(path,false);
    invalidate_xattr_negative_cache_path(path,false);
  }

  RawByteBuffer getxattr(const std::string_view path,
                                const std::string_view name)
  {
    throw_if_cached_xattr_negative(XattrNegativeCacheOp::Get,path,name,"cached getxattr");

    BufferWriter writer;

    writer.reserve(2 * sizeof(uint32_t) + path.size() + name.size());
    writer.string(path.data(),path.size());
    writer.string(name.data(),name.size());
    const uint64_t xattr_generation = xattr_negative_cache_generation();
    try
      {
        auto response = request(Opcode::GetXattr,writer.take());
        invalidate_xattr_negative_cache_path(path,false);
        return response;
      }
    catch(const RpcError &error)
      {
        remember_xattr_negative_if_generation(XattrNegativeCacheOp::Get,
                                              path,
                                              name,
                                              error.errnum(),
                                              xattr_generation);
        throw;
      }
  }

  RawByteBuffer listxattr(const std::string_view path)
  {
    throw_if_cached_xattr_negative(XattrNegativeCacheOp::List,path,"","cached listxattr");

    BufferWriter writer;

    writer.reserve(sizeof(uint32_t) + path.size());
    writer.string(path.data(),path.size());
    const uint64_t xattr_generation = xattr_negative_cache_generation();
    try
      {
        auto response = request(Opcode::ListXattr,writer.take());
        invalidate_xattr_negative_cache_path(path,false);
        return response;
      }
    catch(const RpcError &error)
      {
        remember_xattr_negative_if_generation(XattrNegativeCacheOp::List,
                                              path,
                                              "",
                                              error.errnum(),
                                              xattr_generation);
        throw;
      }
  }

  void removexattr(const std::string_view path, const std::string_view name)
  {
    BufferWriter writer;

    writer.reserve(2 * sizeof(uint32_t) + path.size() + name.size());
    writer.string(path.data(),path.size());
    writer.string(name.data(),name.size());
    (void)request(Opcode::RemoveXattr,writer.take());
    invalidate_attr_cache_path(path,false);
    invalidate_xattr_negative_cache_path(path,false);
  }

  void register_handle(RemoteHandle *handle)
  {
    std::lock_guard<std::mutex> lock(_open_handles_mutex);
    _open_handles.insert(handle);
  }

  // libfuse invokes fh metadata operations with fh==0 after a node is
  // unlinked. Resolve that node to a still-open handle and pin it before
  // dropping the registry lock. unregister_handle waits on settle_holds, so
  // the callback cannot race handle destruction. FTRUNCATE prefers a
  // write-capable handle: truncation through an O_RDONLY alias would only
  // fail server-side, while another open handle of the same node may be
  // writable.
  enum class WithMetadataHandlePreference
  {
    Any,
    WriteCapable
  };

  template<typename F>
  int with_metadata_handle(const uint64_t fh,
                           const uint64_t nodeid,
                           F &&fn,
                           const WithMetadataHandlePreference
                             preference = WithMetadataHandlePreference::Any)
  {
    if(fh != 0)
      {
        auto *handle = reinterpret_cast<RemoteHandle *>(fh);
        if(handle == nullptr)
          throw RpcError(EBADF,"null file handle");
        // The lib may consolidate this node to a shared nodeid after the
        // handle was opened. Record the kernel's authoritative nodeid so a
        // later fh==0 resolution by nodeid still finds this handle.
        if(handle->nodeid.load(std::memory_order_relaxed) != nodeid)
          {
            std::lock_guard<std::mutex> lock(handle->mutex);
            handle->nodeid.store(nodeid,std::memory_order_relaxed);
          }
        return fn(handle);
      }

    RemoteHandle *handle = nullptr;
    RemoteHandle *fallback = nullptr;
    {
      std::lock_guard<std::mutex> lock(_open_handles_mutex);
      for(auto *candidate : _open_handles)
        {
          if(candidate->nodeid.load(std::memory_order_relaxed) != nodeid)
            continue;
          if(preference == WithMetadataHandlePreference::WriteCapable &&
             ((candidate->flags & O_ACCMODE) != O_RDONLY))
            {
              handle = candidate;
              break;
            }
          if(fallback == nullptr)
            fallback = candidate;
        }
      if(handle == nullptr)
        handle = fallback;
      if(handle != nullptr)
        ++handle->settle_holds;
    }
    if(handle == nullptr)
      throw RpcError(EBADF,"no open handle for unlinked node");

    try
      {
        const int result = fn(handle);
        {
          std::lock_guard<std::mutex> lock(_open_handles_mutex);
          --handle->settle_holds;
        }
        _open_handles_cv.notify_all();
        return result;
      }
    catch(...)
      {
        {
          std::lock_guard<std::mutex> lock(_open_handles_mutex);
          --handle->settle_holds;
        }
        _open_handles_cv.notify_all();
        throw;
      }
  }

  void unregister_handle(RemoteHandle *handle)
  {
    std::unique_lock<std::mutex> lock(_open_handles_mutex);
    _open_handles.erase(handle);
    // A concurrent settle_deferred_writes may still hold this handle; it
    // must finish before release frees it.
    _open_handles_cv.wait(lock,[handle] { return handle->settle_holds == 0; });
  }

  // The lib consolidated this handle's node after create/tmpfile and hands
  // back the final kernel nodeid before the create reply. Record it so a
  // later fh==0 resolution by nodeid finds this handle; the reopen identity
  // is untouched because the Create reply attrs already seeded it. Safe
  // no-op when the nodeid already matches.
  void rebind_handle_nodeid(RemoteHandle *handle, const uint64_t nodeid)
  {
    if(handle->nodeid.load(std::memory_order_relaxed) == nodeid)
      return;
    std::lock_guard<std::mutex> lock(handle->mutex);
    handle->nodeid.store(nodeid,std::memory_order_relaxed);
  }

  // Entry hook for FUSE operations that can observe file content or
  // attributes through a path or another handle: every write() that already
  // returned must be visible, so settle no-drain write windows first.
  // Path-based callbacks reach here with ctx->nodeid naming the parent
  // (lookup, create, unlink, rename) rather than the object they observe,
  // so this hook stays mount-wide.
  void settle_pending_writes()
  {
    if(_read_cache_mutations_pending.load(std::memory_order_acquire) != 0)
      settle_deferred_writes(GateKey{});
  }

  // Handle-based callbacks observe one inode: the handle's. Settle only
  // windows that may alias it (same inode, or identity unknown). An op that
  // drains the handle's own window itself (fsync, which may fold it into one
  // RPC) passes include_self=false so the pre-op settle leaves it alone.
  void settle_pending_writes(const RemoteHandle *handle, const bool include_self)
  {
    if(_read_cache_mutations_pending.load(std::memory_order_acquire) == 0)
      return;
    const GateKey scope = GateKey::of(handle);
    if(read_cache_mutations_pending(scope))
      settle_deferred_writes(scope,include_self ? nullptr : handle);
  }

  // Publish a handle's gate scope before the kernel can issue I/O on it.
  // Called once, before the handle is reachable by any other thread through
  // a file handle; settle/invalidate scans that see the handle earlier treat
  // it as mount-wide (gate_ino still 0), which is conservative.
  static void publish_gate_identity(RemoteHandle *handle) noexcept
  {
    if(!handle->reopen_identity_known || (handle->reopen_identity_ino == 0))
      return;
    handle->gate_dev.store(static_cast<uint64_t>(handle->reopen_identity_dev),
                           std::memory_order_release);
    handle->gate_ino.store(static_cast<uint64_t>(handle->reopen_identity_ino),
                           std::memory_order_release);
  }

private:
  struct MetadataCacheKey
  {
    std::string path;
    RequestCredentials credentials;

    bool operator==(const MetadataCacheKey &other) const noexcept
    {
      return (path == other.path) &&
             (credentials.uid == other.credentials.uid) &&
             (credentials.gid == other.credentials.gid);
    }
  };

  struct MetadataCacheKeyHash
  {
    size_t operator()(const MetadataCacheKey &key) const noexcept
    {
      size_t hash = std::hash<std::string>{}(key.path);

      hash ^= static_cast<size_t>(key.credentials.uid) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      hash ^= static_cast<size_t>(key.credentials.gid) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      return hash;
    }
  };

  struct XattrNegativeCacheKey
  {
    XattrNegativeCacheOp op;
    std::string path;
    std::string name;
    RequestCredentials credentials;

    bool operator==(const XattrNegativeCacheKey &other) const noexcept
    {
      return (op == other.op) &&
             (path == other.path) &&
             (name == other.name) &&
             (credentials.uid == other.credentials.uid) &&
             (credentials.gid == other.credentials.gid);
    }
  };

  struct XattrNegativeCacheKeyHash
  {
    size_t operator()(const XattrNegativeCacheKey &key) const noexcept
    {
      size_t hash = static_cast<size_t>(key.op);

      hash ^= std::hash<std::string>{}(key.path) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      hash ^= std::hash<std::string>{}(key.name) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      hash ^= static_cast<size_t>(key.credentials.uid) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      hash ^= static_cast<size_t>(key.credentials.gid) + 0x9e3779b9U + (hash << 6) + (hash >> 2);
      return hash;
    }
  };

  using MetadataCache = TtlLruCache<MetadataCacheKey,struct stat,MetadataCacheKeyHash>;
  using MetadataNegativeCache = TtlLruCache<MetadataCacheKey,int,MetadataCacheKeyHash>;
  using XattrNegativeCache = TtlLruCache<XattrNegativeCacheKey,int,XattrNegativeCacheKeyHash>;

  void benchmark_upload(const uint64_t bytes, const uint32_t chunk_bytes)
  {
    RawByteBuffer buffer(chunk_bytes);
    uint64_t transferred = 0;

    while(transferred < bytes)
      {
        const uint32_t chunk =
          static_cast<uint32_t>(std::min<uint64_t>(chunk_bytes,bytes - transferred));
        BufferWriter writer;
        (void)request(Opcode::BenchmarkSink,writer.take(),buffer.data(),chunk,
                      g_request_credentials);
        transferred += chunk;
      }
  }

  void benchmark_download(const uint64_t bytes, const uint32_t chunk_bytes)
  {
    RawByteBuffer buffer(chunk_bytes);
    uint64_t transferred = 0;

    while(transferred < bytes)
      {
        const uint32_t chunk =
          static_cast<uint32_t>(std::min<uint64_t>(chunk_bytes,bytes - transferred));
        BufferWriter writer;

        writer.reserve(sizeof(uint32_t));
        writer.u32(chunk);
        const size_t got = request_into(Opcode::BenchmarkSource,
                                        writer.take(),
                                        buffer.data(),
                                        chunk);
        if(got != chunk)
          throw RpcError(EIO,"short benchmark download");
        transferred += chunk;
      }
  }

  class SharedHandleScope
  {
  public:
    SharedHandleScope(RemoteHandle *handle, std::unique_lock<std::mutex> *lock)
      : _handle(handle),
        _lock(lock)
    {
      _handle->state_cv.wait(*_lock,[this] {
        return _handle->closing ||
               (!_handle->exclusive_pending && (_handle->active_writers == 0));
      });
      if(_handle->closing)
        throw RpcError(EBADF,"file handle closing");
      ++_handle->active_shared_ops;
    }

    ~SharedHandleScope()
    {
      if(!_lock->owns_lock())
        _lock->lock();
      --_handle->active_shared_ops;
      const bool wake = (_handle->active_shared_ops == 0);
      // Release before notify: holding the mutex through notify_all would
      // wake an exclusive waiter only to immediately block them on re-
      // acquiring the same mutex when the caller's outer unique_lock dtor
      // runs at end-of-scope. Same pattern as HandleLease in server.cpp and
      // start_request_impl in connection_pool.cpp. The caller's unique_lock
      // dtor sees owns_lock() == false here and is a no-op.
      _lock->unlock();
      if(wake)
        _handle->state_cv.notify_all();
    }

    SharedHandleScope(const SharedHandleScope &) = delete;
    SharedHandleScope &operator=(const SharedHandleScope &) = delete;

  private:
    RemoteHandle *_handle;
    std::unique_lock<std::mutex> *_lock;
  };

  class ExclusiveHandleScope
  {
  public:
    ExclusiveHandleScope(RemoteHandle *handle, std::unique_lock<std::mutex> *lock)
      : _handle(handle)
    {
      _lock = lock;
      _handle->state_cv.wait(*_lock,[this] {
        return _handle->closing ||
               (!_handle->exclusive_pending &&
                (_handle->active_shared_ops == 0) &&
                (_handle->active_writers == 0));
      });
      if(_handle->closing)
        throw RpcError(EBADF,"file handle closing");

      // The wait above already established (for the non-closing path)
      // active_shared_ops==0 && active_writers==0, and the lock is held
      // continuously through here, so no second wait is needed.
      _handle->exclusive_pending = true;
    }

    ~ExclusiveHandleScope()
    {
      if(!_lock->owns_lock())
        _lock->lock();
      _handle->exclusive_pending = false;
      // Release before notify: holding the mutex through notify_all would
      // wake every blocked SharedHandleScope/WriterHandleScope ctor waiter
      // only to immediately block them on re-acquiring the same mutex when
      // the caller's outer unique_lock dtor runs at end-of-scope. This
      // destructor fires on every exclusive op (truncate, release_fh,
      // fallocate, copy_file_range, ensure_remote_fh) — concurrent waiters
      // are common when a file has multiple in-flight read/write FH calls.
      _lock->unlock();
      _handle->state_cv.notify_all();
    }

    ExclusiveHandleScope(const ExclusiveHandleScope &) = delete;
    ExclusiveHandleScope &operator=(const ExclusiveHandleScope &) = delete;

  private:
    RemoteHandle *_handle;
    std::unique_lock<std::mutex> *_lock = nullptr;
  };

  // Serializes write_fh against same-handle reads and writers, and while a
  // close/truncate/rename/fallocate is pending.
  // Holders may temporarily release handle->mutex (e.g. for the bulk memcpy
  // and RPC dispatch) — active_writers stays incremented so exclusive ops
  // wait for all writers to drain.
  class WriterHandleScope
  {
  public:
    WriterHandleScope(RemoteHandle *handle, std::unique_lock<std::mutex> *lock)
      : _handle(handle),
        _lock(lock)
    {
      _handle->state_cv.wait(*_lock,[this] {
        return _handle->closing ||
               (!_handle->exclusive_pending &&
                (_handle->active_shared_ops == 0) &&
                (_handle->active_writers == 0));
      });
      if(_handle->closing)
        throw RpcError(EBADF,"file handle closing");
      ++_handle->active_writers;
    }

    ~WriterHandleScope()
    {
      if(!_lock->owns_lock())
        _lock->lock();
      --_handle->active_writers;
      const bool wake = (_handle->active_writers == 0);
      // When all admission predicates are true, wake one contender. Its
      // scope exit wakes the next. Reopen/closing transitions broadcast.
      const bool wake_one = !_handle->exclusive_pending && !_handle->closing &&
                            (_handle->active_shared_ops == 0) && !_handle->opening_remote_fh;
      _lock->unlock();
      if(wake)
        {
          if(wake_one)
            _handle->state_cv.notify_one();
          else
            _handle->state_cv.notify_all();
        }
    }

    WriterHandleScope(const WriterHandleScope &) = delete;
    WriterHandleScope &operator=(const WriterHandleScope &) = delete;

  private:
    RemoteHandle *_handle;
    std::unique_lock<std::mutex> *_lock = nullptr;
  };

  uint64_t ensure_remote_fh_locked(RemoteHandle *handle,
                                   std::unique_lock<std::mutex> *lock)
  {
    for(;;)
      {
        if(handle->remote_fh_open)
          return handle->remote_fh;
        if(handle->buffered_append_failed)
          throw RpcError(EIO,"ambiguous buffered append remote handle");
        // Fast-path miss: a previous op failed with EBADF (server lost the
        // handle) and cleared remote_fh_open, so fall through to the reopen
        // path here (reopens strip O_TRUNC/O_CREAT|O_EXCL; see above).
        if(handle->closing)
          throw RpcError(EBADF,"file handle closing");
        if(handle->opening_remote_fh)
          {
            handle->state_cv.wait(*lock,[handle] {
              return handle->closing || !handle->opening_remote_fh || handle->remote_fh_open;
            });
            continue;
          }

        handle->opening_remote_fh = true;
        // Non-owning view: handle->path is set in the constructor and never
        // mutated, so the view remains valid after lock->unlock(). Avoids
        // one std::string allocation per opening_remote_fh round-trip.
        const std::string_view path = handle->path;
        // CT-012: a REOPEN (handle was open before but the server lost the
        // fh) must not re-apply creation/truncation intents: the file
        // already exists, and re-truncating or failing O_EXCL would corrupt
        // data or spuriously error. Strip O_TRUNC and O_CREAT|O_EXCL only
        // for a reopen; the FIRST open keeps the user's full flag set.
        const bool reopen = handle->had_remote_fh;
        const int reopen_flags =
          reopen ? (handle->flags & ~(O_TRUNC | O_CREAT | O_EXCL))
                 : handle->flags;
        lock->unlock();

        try
          {
            const uint64_t remote_fh = open(path,reopen_flags);

            // A reopen must never silently adopt a replacement inode: the
            // kernel-side path may have been unlinked and recreated since
            // the original open. Validate the fresh fh against the identity
            // recorded at first open with one by-fh FGetAttr (this rare
            // recovery path only; the first open keeps the hot path
            // RPC-free). On mismatch the fresh fh is released and the
            // operation fails closed instead of re-targeting accepted
            // writes. A first reopen with no recorded identity records the
            // fresh fh's identity, so every later reopen is validated.
            if(reopen)
              {
                try
                  {
                    const struct stat st = getattr_fh_remote(remote_fh);
                    if(handle->reopen_identity_known)
                      {
                        if((st.st_ino != handle->reopen_identity_ino) ||
                           (st.st_dev != handle->reopen_identity_dev))
                          throw RpcError(ESTALE,
                                         "reopen resolved to a different inode");
                      }
                    else
                      {
                        handle->reopen_identity_dev = st.st_dev;
                        handle->reopen_identity_ino = st.st_ino;
                        handle->reopen_identity_known = true;
                      }
                  }
                catch(...)
                  {
                    try
                      {
                        release_fh_remote(remote_fh);
                      }
                    catch(...)
                      {
                        // The ESTALE/reopen error remains authoritative.
                      }
                    throw;
                  }
              }

            lock->lock();
            handle->opening_remote_fh = false;
            handle->remote_fh = remote_fh;
            handle->remote_fh_open = true;
            handle->had_remote_fh = true;
            handle->state_cv.notify_all();
            return handle->remote_fh;
          }
        catch(...)
          {
            lock->lock();
            handle->opening_remote_fh = false;
            handle->state_cv.notify_all();
            throw;
          }
      }
  }

  // Gate scope: a backend inode, or every inode when the identity is
  // unknown. Two scopes interact when either is mount-wide or both name the
  // same (dev, ino). Hardlinked names share one inode, so per-inode scoping
  // covers aliases.
  struct GateKey
  {
    uint64_t dev = 0;
    uint64_t ino = 0;

    bool all() const noexcept
    {
      return ino == 0;
    }

    bool overlaps(const GateKey &other) const noexcept
    {
      return all() || other.all() || ((dev == other.dev) && (ino == other.ino));
    }

    static GateKey of(const RemoteHandle *handle) noexcept
    {
      return GateKey{handle->gate_dev.load(std::memory_order_acquire),
                     handle->gate_ino.load(std::memory_order_acquire)};
    }
  };

  void invalidate_all_alias_read_buffers_except(const RemoteHandle *except)
  {
    MetricTimer timer("client.write.alias_invalidate_ns");
    // Only handles that may alias the mutated inode need invalidation. A
    // null except (path truncate) has no handle identity: invalidate all.
    const GateKey scope = (except != nullptr) ? GateKey::of(except) : GateKey{};
    size_t scanned = 0;
    size_t handle_locks = 0;
    size_t never_read_skipped = 0;
    size_t other_inode_skipped = 0;
    {
      std::lock_guard<std::mutex> registry_lock(_open_handles_mutex);
      for(auto *handle : _open_handles)
        {
          if(handle == except)
            continue;
          ++scanned;
          // A false load orders before that handle's first marker store in
          // the seq_cst order, hence before any read acceptance or read RPC.
          // Once true, the one-way latch preserves full invalidation forever.
          if(!handle->read_path_started.load(std::memory_order_seq_cst))
            {
              ++never_read_skipped;
              continue;
            }
          if(!scope.overlaps(GateKey::of(handle)))
            {
              ++other_inode_skipped;
              continue;
            }
          ++handle_locks;
          std::lock_guard<std::mutex> handle_lock(handle->mutex);
          _invalidate_read_buffer_locked(handle);
        }
    }
    metric_observe("client.write.alias_invalidation.scanned",scanned);
    metric_observe("client.write.alias_invalidation.handle_locks",handle_locks);
    metric_count("client.write.alias_invalidation.never_read_skipped",never_read_skipped);
    metric_count("client.write.alias_invalidation.other_inode_skipped",other_inode_skipped);
  }

  // True while a write epoch that may touch `scope` is open: any mount-wide
  // (identity-unknown) epoch, any epoch on the same inode, or, for a
  // mount-wide scope, any epoch at all.
  bool read_cache_mutations_pending(const GateKey &scope) const
  {
    if(_read_cache_mutations_pending.load(std::memory_order_acquire) == 0)
      return false;
    if(scope.all())
      return true;
    std::lock_guard<std::mutex> lock(_read_cache_mutations_mutex);
    return read_cache_mutations_pending_locked(scope);
  }

  // Caller holds _read_cache_mutations_mutex.
  bool read_cache_mutations_pending_locked(const GateKey &scope) const
  {
    if(_read_cache_mutations_pending.load(std::memory_order_acquire) == 0)
      return false;
    if(scope.all() || (_read_cache_mutations_unkeyed != 0))
      return true;
    return _read_cache_mutations_by_inode.find(InodeKey{scope.dev,scope.ino}) !=
           _read_cache_mutations_by_inode.end();
  }

  bool read_cache_mutations_pending(const RemoteHandle *handle) const
  {
    return read_cache_mutations_pending(GateKey::of(handle));
  }

  static bool has_pending_write_data_locked(const RemoteHandle *handle) noexcept
  {
    return handle->append_tx_active ||
           handle->buffered_append_admitting ||
           handle->buffered_append_inflight ||
           (!handle->buffered_append_buffer.empty()) ||
           (!handle->write_inflights.empty()) ||
           !handle->write_buffer.empty();
  }

  // Wake gate waiters after a writer left data in its no-drain window, so
  // they settle it instead of sleeping until the writer closes.
  void notify_write_deferred()
  {
    {
      std::lock_guard<std::mutex> lock(_read_cache_mutations_mutex);
      ++_write_deferred_generation;
    }
    _read_cache_mutations_cv.notify_all();
  }

  // Drain every handle whose write_fh left data in its no-drain window.
  // Must be called with no handle mutex held (it takes each deferred
  // handle's mutex). Never blocks on scope admission: a handle with a
  // writer inside write_fh, an exclusive op (truncate/close/copy), or a
  // close in progress is skipped, because that owner drains the window
  // itself and either clears the gate or re-notifies (write_fh's
  // defer_write_window_locked bumps the generation the gate waiter watches,
  // and clearing a handle's gate bit bumps it too). Blocking there could
  // deadlock against an exclusive holder that waits on the caller's own
  // shared scope. Failures are latched on the writer's handle by
  // flush_pending_writes_locked, never thrown here.
  void settle_deferred_writes(const GateKey &scope,
                              const RemoteHandle *except = nullptr)
  {
    std::vector<RemoteHandle *> deferred;
    {
      std::lock_guard<std::mutex> registry_lock(_open_handles_mutex);
      for(auto *handle : _open_handles)
        {
          if(handle == except)
            continue;
          if(!handle->write_deferred.load(std::memory_order_acquire))
            continue;
          if(!scope.overlaps(GateKey::of(handle)))
            continue;
          ++handle->settle_holds;
          deferred.push_back(handle);
        }
    }
    if(deferred.empty())
      return;

    size_t settled = 0;
    for(auto *handle : deferred)
      {
        std::unique_lock<std::mutex> lock(handle->mutex);
        if(handle->closing || handle->exclusive_pending || (handle->active_writers != 0))
          continue;
        try
          {
            // Admission is immediate (checked above under the same lock).
            SharedHandleScope shared(handle,&lock);
            flush_pending_writes_and_invalidate_attr_locked(handle,&lock);
            ++settled;
          }
        catch(...)
          {
            // Latching flush does not throw RpcError; a bad_alloc here
            // leaves the window for its owner to drain.
          }
      }
    metric_count("client.write.deferred_settles",settled);

    {
      std::lock_guard<std::mutex> registry_lock(_open_handles_mutex);
      for(auto *handle : deferred)
        --handle->settle_holds;
    }
    _open_handles_cv.notify_all();
  }

  void wait_for_read_cache_mutations_drained(const GateKey &scope)
  {
    while(read_cache_mutations_pending(scope))
      {
        uint64_t generation;
        {
          std::lock_guard<std::mutex> lock(_read_cache_mutations_mutex);
          generation = _write_deferred_generation;
        }
        settle_deferred_writes(scope);
        std::unique_lock<std::mutex> lock(_read_cache_mutations_mutex);
        _read_cache_mutations_cv.wait(lock,[this,generation,&scope] {
          return !read_cache_mutations_pending_locked(scope) ||
                 (_write_deferred_generation != generation);
        });
      }
  }

  void wait_for_read_cache_mutations_drained(const RemoteHandle *handle)
  {
    wait_for_read_cache_mutations_drained(GateKey::of(handle));
  }

  void wait_for_read_cache_mutations_drained_locked(RemoteHandle *handle,
                                                    std::unique_lock<std::mutex> *lock)
  {
    const GateKey scope = GateKey::of(handle);
    while(read_cache_mutations_pending(scope))
      {
        lock->unlock();
        try
          {
            wait_for_read_cache_mutations_drained(scope);
          }
        catch(...)
          {
            lock->lock();
            throw;
          }
        lock->lock();
      }
  }

  // Reads cannot accept data until this handle's buffered/in-flight writes
  // drain. Invalidate once at each end of that uninterrupted epoch, not once
  // per small write. The writer scope stays active while the mutex is dropped.
  void begin_write_epoch_locked(RemoteHandle *handle,std::unique_lock<std::mutex> *lock)
  {
    if(handle->read_cache_mutation_pending)
      return;

    {
      std::lock_guard<std::mutex> lock(_read_cache_mutations_mutex);
      handle->read_cache_mutation_pending = true;
      const GateKey key = GateKey::of(handle);
      handle->read_cache_mutation_keyed = !key.all();
      handle->read_cache_mutation_dev = key.dev;
      handle->read_cache_mutation_ino = key.ino;
      if(key.all())
        ++_read_cache_mutations_unkeyed;
      else
        ++_read_cache_mutations_by_inode[InodeKey{key.dev,key.ino}];
      _read_cache_mutations_pending.fetch_add(1,std::memory_order_acq_rel);
    }
    _invalidate_read_buffer_locked(handle);
    lock->unlock();
    try
      {
        invalidate_all_alias_read_buffers_except(handle);
      }
    catch(...)
      {
        lock->lock();
        clear_read_cache_mutation_pending_locked(handle);
        throw;
      }
    lock->lock();
  }

  void clear_read_cache_mutation_pending_locked(RemoteHandle *handle)
  {
    handle->write_deferred.store(false,std::memory_order_release);
    if(!handle->read_cache_mutation_pending)
      return;

    {
      std::lock_guard<std::mutex> lock(_read_cache_mutations_mutex);
      handle->read_cache_mutation_pending = false;
      if(handle->read_cache_mutation_keyed)
        {
          const auto it = _read_cache_mutations_by_inode.find(
            InodeKey{handle->read_cache_mutation_dev,handle->read_cache_mutation_ino});
          if(--it->second == 0)
            _read_cache_mutations_by_inode.erase(it);
        }
      else
        {
          --_read_cache_mutations_unkeyed;
        }
      _read_cache_mutations_pending.fetch_sub(1,std::memory_order_acq_rel);
      ++_write_deferred_generation;
    }
    // Always wake: a gate waiter that skipped this handle while its owner
    // held it busy must re-run its settle pass, even if other handles keep
    // the counter non-zero.
    _read_cache_mutations_cv.notify_all();
  }

  void invalidate_read_buffers_after_remote_mutation_locked(RemoteHandle *handle,
                                                            std::unique_lock<std::mutex> *lock)
  {
    _invalidate_read_buffer_locked(handle);
    lock->unlock();
    try
      {
        invalidate_all_alias_read_buffers_except(handle);
      }
    catch(...)
      {
        lock->lock();
        if(!has_pending_write_data_locked(handle))
          {
            invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
            clear_read_cache_mutation_pending_locked(handle);
          }
        throw;
      }
    lock->lock();
  }

  void finish_read_cache_mutation_if_drained_locked(RemoteHandle *handle,
                                                    std::unique_lock<std::mutex> *lock)
  {
    if(!handle->read_cache_mutation_pending)
      return;
    if(has_pending_write_data_locked(handle))
      return;

    invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
    // Alias invalidation drops the handle mutex. A buffered producer may have
    // admitted a new write into this same epoch meanwhile; its pending data
    // must keep the gate raised until that newer delivery also drains.
    if(has_pending_write_data_locked(handle))
      return;
    clear_read_cache_mutation_pending_locked(handle);
  }

  // Returns the count of stale prefetches popped so the caller can emit one
  // batched metric_count after handle->mutex releases. The catch-up clear path
  // keeps its single metric_observe inside (at most one bump per call).
  // Retain a discarded prefetch buffer for reuse. The shared_ptr may still be
  // referenced by an in-flight RPC; that is fine — reuse re-checks use_count().
  static void _reclaim_prefetch_buffer_locked(RemoteHandle *handle,
                                              RemoteHandle::ReadPrefetch *prefetch)
  {
    if((prefetch->buffer == nullptr) ||
       (handle->read_prefetch_free.size() >= kClientReadPrefetchBufferPoolMax))
      return;
    handle->read_prefetch_free.push_back(std::move(prefetch->buffer));
  }

  // Observe the prefetch_cleared metric (when non-empty), reclaim each buffer
  // for reuse, then drop the prefetch window. Field resets stay at the caller.
  static void _clear_read_prefetches_locked(RemoteHandle *handle)
  {
    if(handle->read_prefetches.empty())
      return;
    metric_observe("client.read.prefetch_cleared",handle->read_prefetches.size());
    for(auto &prefetch : handle->read_prefetches)
      _reclaim_prefetch_buffer_locked(handle,&prefetch);
    handle->read_prefetches.clear();
  }

  // Hand back a read-ahead-sized buffer, reusing a pooled one that no in-flight
  // RPC still references (use_count() == 1) before falling back to allocation.
  // In-flight entries (use_count() > 1) are left in the pool rather than
  // discarded: their RPC will drop its ref on completion and the buffer becomes
  // reusable on a later take, so the pool is not drained to empty under
  // concurrent read-ahead.
  static std::shared_ptr<RawByteBuffer> _take_prefetch_buffer_locked(RemoteHandle *handle,
                                                                    const uint32_t size)
  {
    for(auto it = handle->read_prefetch_free.begin();
        it != handle->read_prefetch_free.end();
        ++it)
      {
        if(it->use_count() == 1)
          {
            std::shared_ptr<RawByteBuffer> buffer = std::move(*it);
            handle->read_prefetch_free.erase(it);
            buffer->resize_uninitialized(size);
            return buffer;
          }
      }
    return std::make_shared<RawByteBuffer>(size);
  }

  // Reset the read-ahead sequence: drop any queued prefetch and restore the
  // start-of-sequence state (no hits, depth 1, no cached sequence).
  static void _reset_read_sequence_locked(RemoteHandle *handle)
  {
    _clear_read_prefetches_locked(handle);
    handle->read_sequential_hits = 0;
    handle->read_prefetch_depth = 1;
    handle->read_sequence_valid = false;
    handle->read_sequence_next = 0;
  }

  static size_t _drop_stale_read_prefetches_locked(RemoteHandle *handle, const uint64_t offset)
  {
    size_t stale_drops = 0;
    while((!handle->read_prefetches.empty()) &&
           (handle->read_prefetches.front().offset < offset))
      {
        ++stale_drops;
        _reclaim_prefetch_buffer_locked(handle,&handle->read_prefetches.front());
        handle->read_prefetches.pop_front();
      }
    if((!handle->read_prefetches.empty()) &&
        (handle->read_prefetches.front().offset > offset))
      _reset_read_sequence_locked(handle);
    return stale_drops;
  }

  static bool _try_take_read_prefetch_locked(RemoteHandle *handle,
                                            const uint64_t offset,
                                            const uint64_t generation,
                                            RemoteHandle::ReadPrefetch *prefetch,
                                            size_t *out_stale_drops)
  {
    *out_stale_drops += _drop_stale_read_prefetches_locked(handle,offset);
    if(handle->read_prefetches.empty() || (handle->read_prefetches.front().offset != offset))
      return false;
    if(handle->read_prefetches.front().generation != generation)
      {
        _reset_read_sequence_locked(handle);
        return false;
      }

    *prefetch = std::move(handle->read_prefetches.front());
    handle->read_prefetches.pop_front();
    return true;
  }

  // Clear a stale fh only if no newer open replaced the one this op used.
  static void _clear_used_fh_locked(RemoteHandle *handle, const uint64_t used_fh)
  {
    if(handle->remote_fh_open && handle->remote_fh == used_fh)
      handle->remote_fh_open = false;
  }

  // CT-012 helper: clear a stale fh (only if still the one this op used)
  // and reopen, tolerating one EIO on the reopen itself (the pool redials).
  // Returns the fresh fh. Caller must hold the handle mutex on entry; the
  // mutex is held on exit.
  uint64_t reopen_stale_fh(RemoteHandle *handle,
                           std::unique_lock<std::mutex> &lock,
                           const uint64_t used_fh)
  {
    _clear_used_fh_locked(handle,used_fh);
    try
      {
        return ensure_remote_fh_locked(handle,&lock);
      }
    catch(const RpcError &reopen_error)
      {
        if(reopen_error.errnum() != EIO)
          throw;
        return ensure_remote_fh_locked(handle,&lock);
      }
  }

  void wait_inflight_write_locked(RemoteHandle *handle,
                                  std::unique_lock<std::mutex> *lock)
  {
    if(handle->write_inflights.empty())
      return;

    auto inflight = std::move(handle->write_inflights.front());
    handle->write_inflights.pop_front();
    handle->write_inflight_bytes -= inflight.size;
    const uint64_t wait_start_ns = metrics_enabled() ? metric_now_ns() : 0;
    // Drop the per-handle mutex while blocking on the network. The inflight
    // is already detached from the handle, so no other thread can observe it.
    // Other writers may add new inflights or coalesce into the buffer while
    // we wait — the surrounding flush loop re-checks state on every pass.
    lock->unlock();
    RawByteBuffer response;
    try
      {
        response = inflight.request.wait();
      }
    catch(const RpcError &error)
      {
        if(error.errnum() != EBADF)
          {
            abort_read_cache_mutation_locked(handle,lock);
            throw;
          }
        // CT-047: EBADF means the server lost the handle (restart), so the
        // async write never started server-side. Clear the stale fh (used-fh
        // guard), reopen, and re-issue the SAME payload synchronously once
        // with the fresh fh - the failed request's data was never written.
        // The retry runs unlocked (blocking RPC) and any throw is routed
        // through abort_read_cache_mutation_locked so the pending flag
        // always clears; success falls through to the same read-cache
        // invalidation the normal path performs.
        lock->lock();
        _clear_used_fh_locked(handle,inflight.fh);
        const uint64_t retry_start_ns = metrics_enabled() ? metric_now_ns() : 0;
        try
          {
            // Reopen under the lock, then retry the payload synchronously
            // UNLOCKED (blocking RPC, same discipline as the normal path).
            const uint64_t fresh_fh = ensure_remote_fh_locked(handle,lock);
            lock->unlock();
            const uint32_t wrote = write_fh_remote(
              fresh_fh,
              reinterpret_cast<const char *>(inflight.payload->data()),
              inflight.payload->size(),
              static_cast<off_t>(inflight.offset),
              inflight.credentials);
            // Same short-write contract as the normal path: the retry
            // covers the whole inflight payload, so a partial count is an
            // error, not a resume point.
            if(wrote != inflight.size)
              throw RpcError(EIO,"short remote write after stale-fh retry");
          }
        catch(...)
          {
            // ensure_remote_fh_locked throws with the lock HELD; the retry
            // write leaves it unlocked. abort_read_cache_mutation_locked
            // takes the lock only if not already owned, so both cases are
            // safe here.
            if(!lock->owns_lock())
              lock->lock();
            abort_read_cache_mutation_locked(handle,lock);
            throw;
          }
        if(retry_start_ns != 0)
          metric_observe("client.write.inflight_ebadf_retry_ns",metric_now_ns() - retry_start_ns);
        lock->lock();
        // Same success tail as the normal wait path: once every outstanding
        // write on this handle is drained, alias buffers must be invalidated.
        if(!has_pending_write_data_locked(handle))
          invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
        finish_read_cache_mutation_if_drained_locked(handle,lock);
        return;
      }
    catch(...)
      {
        abort_read_cache_mutation_locked(handle,lock);
        throw;
      }
    // Bump the wait_ns histogram before re-acquiring the handle mutex.
    // The metric is independent of handle state — emitting it pre-relock
    // means another caller waiting on the same handle (a concurrent
    // write coalesce, for instance) doesn't queue behind the histogram
    // write to grab the lock.
    if(wait_start_ns != 0)
      metric_observe("client.write.inflight_wait_ns",metric_now_ns() - wait_start_ns);
    lock->lock();
    BufferReader reader(response);
    uint32_t wrote = reader.u32();
    const uint32_t retry_before_write = reader.u32();
    reader.expect_end();
    if(retry_before_write != 0)
      {
        if(wrote != 0)
          throw RpcError(EIO,"busy async write reported committed data");
        metric_count("client.write.retry_before_write",1);
        // The server proved that this RPC wrote nothing. It is therefore
        // safe to reissue the same payload; unlike transport-failure replay,
        // this cannot duplicate an accepted append or positioned write.
        lock->unlock();
        try
          {
            wrote = static_cast<uint32_t>(write_fh_remote(
              inflight.fh,
              reinterpret_cast<const char *>(inflight.payload->data()),
              inflight.size,
              static_cast<off_t>(inflight.offset),
              inflight.credentials));
          }
        catch(...)
          {
            lock->lock();
            abort_read_cache_mutation_locked(handle,lock);
            throw;
          }
        lock->lock();
      }
    // A disjoint completion is not permission to drop alias buffers while
    // this handle still owns outstanding writes. The final drained wait
    // performs that invalidation through the normal finish path.
    if((wrote > 0) && !has_pending_write_data_locked(handle))
      invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
    if(wrote != inflight.size)
      {
        finish_read_cache_mutation_if_drained_locked(handle,lock);
        throw RpcError(EIO,"short remote write");
      }
    finish_read_cache_mutation_if_drained_locked(handle,lock);
  }

  // Why a buffered non-append write cannot start asynchronously right now.
  // Order matters for attribution only: the first blocking predicate wins.
  enum class WriteWindowBlock : uint8_t
  {
    None,
    Count,
    Bytes,
    Range
  };

  WriteWindowBlock write_window_block_locked(const RemoteHandle *handle) const
  {
    if(handle->write_inflights.size() >= _write_max_in_flight)
      return WriteWindowBlock::Count;
    if(handle->write_inflights.empty())
      return WriteWindowBlock::None;
    // Allow one oversized request so a non-empty buffer can always drain.
    if(_write_max_in_flight_bytes != 0 &&
       (handle->write_inflight_bytes >= _write_max_in_flight_bytes ||
        handle->write_buffer.size() > _write_max_in_flight_bytes - handle->write_inflight_bytes))
      return WriteWindowBlock::Bytes;

    const auto &last = handle->write_inflights.back();
    if(handle->write_ranges_ordered && handle->write_offset >= last.offset &&
       handle->write_offset - last.offset >= last.size)
      return WriteWindowBlock::None;

    // A positioned write owns its byte range; unrelated ranges need not be
    // serialized behind an earlier network completion. Do not reorder an
    // overlap with any outstanding write, including an earlier one that the
    // network may already have completed but that the handle has not retired.
    // Append-mode writes are rejected by the caller: their server-assigned
    // offsets cannot be considered independent. Subtraction avoids endpoint
    // overflow.
    for(const auto &inflight : handle->write_inflights)
      {
        const bool overlaps = (handle->write_offset <= inflight.offset)
          ? (inflight.offset - handle->write_offset < handle->write_buffer.size())
          : (handle->write_offset - inflight.offset < inflight.size);
        if(overlaps)
          return WriteWindowBlock::Range;
      }
    return WriteWindowBlock::None;
  }

  bool can_start_async_write_locked(const RemoteHandle *handle) const
  {
    if((handle->flags & O_APPEND) != 0)
      return false;
    if(handle->write_buffer.empty())
      return false;
    return write_window_block_locked(handle) == WriteWindowBlock::None;
  }

  // Bucketed in-flight depth at each async start (the summary only gives
  // min/mean/max). Upper bounds are inclusive.
  static void observe_write_inflight_depth(const size_t depth) noexcept
  {
    if(!metrics_enabled())
      return;
    metric_observe("client.write.inflight_depth",depth);
    if(depth <= 1)
      metric_count("client.write.inflight_depth.le_1");
    else if(depth <= 4)
      metric_count("client.write.inflight_depth.le_4");
    else if(depth <= 8)
      metric_count("client.write.inflight_depth.le_8");
    else if(depth <= 16)
      metric_count("client.write.inflight_depth.le_16");
    else if(depth <= 32)
      metric_count("client.write.inflight_depth.le_32");
    else if(depth <= 64)
      metric_count("client.write.inflight_depth.le_64");
    else
      metric_count("client.write.inflight_depth.gt_64");
  }

  void start_async_write_locked(RemoteHandle *handle)
  {
    if(!can_start_async_write_locked(handle))
      return;

    // Take ownership of the populated write buffer so the sender thread can
    // safely consume it after we drop the handle mutex. The handle gets a
    // fresh empty buffer for subsequent coalescing.
    auto owned = std::make_shared<RawByteBuffer>();
    owned->swap(handle->write_buffer);
    const uint8_t *write_data = owned->data();
    const size_t write_size = owned->size();
    const RequestCredentials write_credentials = handle->write_credentials;

    BufferWriter writer;
    writer.reserve(kWriteFHRequestHeaderSize);
    writer.u64(handle->remote_fh);
    writer.i64(static_cast<off_t>(handle->write_offset));
    writer.u32(write_size);
    writer.u64(0);
    writer.u64(0);
    writer.u32(0);
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    // std::move(owned) into request_async: the buffer ownership flows into
    // the outbound request's payload_suffix_owner. Without the move, the
    // local `owned` would pay an atomic decrement at scope end. With the
    // move, the local is empty and the destructor is a noop; the lifetime
    // is held by exactly one ref (the OutboundRequest), down from two
    // (local + OutboundRequest) for the duration of the call.
    // A drained window starts a new ordered sequence. Removing a FIFO
    // prefix cannot invalidate ordering, so pop/clear need no bookkeeping.
    bool ordered = true;
    if(!handle->write_inflights.empty())
      {
        const auto &last = handle->write_inflights.back();
        ordered = handle->write_ranges_ordered && handle->write_offset >= last.offset &&
          handle->write_offset - last.offset >= last.size;
      }
    handle->write_inflights.push_back(RemoteHandle::PendingWrite{
      handle->write_offset,
      write_size,
      handle->remote_fh,
      owned,
      write_credentials,
      request_async(Opcode::WriteFH,
                    writer.take(),
                    write_data,
                    write_size,
                    std::move(owned),
                    write_credentials),
    });
    handle->write_ranges_ordered = ordered;
    handle->write_inflight_bytes += write_size;
    if(start_ns != 0)
      metric_observe("client.write.async_start_ns",metric_now_ns() - start_ns);
    observe_write_inflight_depth(handle->write_inflights.size());
    metric_observe("client.write.async_bytes",write_size);
    handle->write_offset = 0;
    handle->write_credentials = {};
  }

  void flush_write_buffer_sync_locked(RemoteHandle *handle,
                                      std::unique_lock<std::mutex> *lock)
  {
    if(handle->write_buffer.empty())
      return;

    // Detach state under the lock, then run the synchronous RPC chain
    // unlocked so other writers can coalesce into a fresh buffer in parallel.
    RawByteBuffer staged;
    staged.swap(handle->write_buffer);
    const uint64_t offset = handle->write_offset;
    const uint64_t remote_fh = handle->remote_fh;
    const RequestCredentials write_credentials = handle->write_credentials;
    handle->write_offset = 0;
    handle->write_credentials = {};

    const size_t expected = staged.size();
    const uint64_t flush_start_ns = metrics_enabled() ? metric_now_ns() : 0;

    lock->unlock();
    int wrote = 0;
    try
      {
        wrote = write_fh_remote(remote_fh,
                                reinterpret_cast<const char *>(staged.data()),
                                expected,
                                static_cast<off_t>(offset),
                                write_credentials);
      }
    catch(const RpcError &error)
      {
        // CT-047: EBADF means the server lost the handle (restart), so the
        // op never started server-side and one reopen+retry is safe.
        // Non-EBADF errors (incl. EIO) propagate untouched - the op may
        // have reached the server, and a blind retry could run it twice.
        if(error.errnum() != EBADF)
          {
            lock->lock();
            throw;
          }
        lock->lock();
        _clear_used_fh_locked(handle,remote_fh);
        const uint64_t fresh_fh = ensure_remote_fh_locked(handle,lock);
        lock->unlock();
        try
          {
            wrote = write_fh_remote(fresh_fh,
                                    reinterpret_cast<const char *>(staged.data()),
                                    expected,
                                    static_cast<off_t>(offset),
                                    write_credentials);
          }
        catch(...)
          {
            lock->lock();
            throw;
          }
      }
    catch(...)
      {
        lock->lock();
        throw;
      }
    // Emit flush metrics before reacquiring handle->mutex; they are independent
    // of handle state. Reacquire before the short-write check because callers
    // expect the unique_lock to be owned on every return path, including
    // exceptional unwind.
    if(flush_start_ns != 0)
      metric_observe("client.write.sync_flush_ns",metric_now_ns() - flush_start_ns);
    const size_t committed = static_cast<size_t>(wrote);
    metric_observe("client.write.sync_bytes",committed);
    lock->lock();

    if(committed > 0)
      invalidate_read_buffers_after_remote_mutation_locked(handle,lock);
    if(committed != expected)
      {
        finish_read_cache_mutation_if_drained_locked(handle,lock);
        throw RpcError(EIO,"short remote write");
      }
    finish_read_cache_mutation_if_drained_locked(handle,lock);
  }

  // Returns the number of prefetches issued so the caller can emit a single
  // batched metric_count + a final-depth metric_observe after the handle
  // mutex releases. Per-iter metric_count + metric_observe inside this loop
  // would each take a metrics shard mutex while the caller still holds
  // handle->mutex. We lose
  // per-iter observe granularity for prefetch_depth (only the final depth is
  // emitted) but the surrounding prefetch lifecycle metrics (prefetch_cleared,
  // prefetch_stale_drops) already provide before/after snapshots so the
  // histogram still sees meaningful distribution signal. *out_stale_drops
  // accumulates pops from the inner drop_stale_read_prefetches_locked call so
  // the caller can collapse N shard-mutex bumps into one.
  size_t maintain_read_prefetch_locked(RemoteHandle *handle,
                                       const uint64_t offset,
                                       const uint32_t request_size,
                                       size_t *out_stale_drops)
  {
    if(!handle->write_buffer.empty() || (_read_prefetch_max_depth == 0))
      return 0;

    *out_stale_drops += _drop_stale_read_prefetches_locked(handle,offset);
    uint64_t next_offset = offset;
    if(!handle->read_prefetches.empty())
      next_offset = handle->read_prefetches.back().offset +
        handle->read_prefetches.back().buffer->size();

    // Automatic refills can be different sizes. Bound the outstanding bytes
    // using the largest possible quantum, not just the next request's size.
    const uint32_t max_quantum = _read_ahead_size != 0 ? _read_ahead_size : kAutoReadAheadMax;
    const size_t effective_depth = std::min(handle->read_prefetch_depth,
      kClientReadPrefetchMaxOutstandingBytes / max_quantum);

    size_t issued = 0;
    while(handle->read_prefetches.size() < effective_depth)
      {
        BufferWriter writer;
        auto buffer = _take_prefetch_buffer_locked(handle,request_size);

        writer.reserve(kReadFHRequestPayloadSize);
        writer.u64(handle->remote_fh);
        writer.i64(next_offset);
        writer.u32(request_size);
        // Snapshot data() and size() before we hand `buffer` over to
        // request_async, then move `buffer` into the ReadPrefetch slot.
        // Compared to the obvious form (passing `buffer` lvalue to both
        // request_async and the aggregate init), this avoids one atomic
        // shared_ptr increment per prefetch: request_async copies once for
        // its sink-owner ref, then the move-into-ReadPrefetch consumes the
        // local without minting another ref or paying the at-end-of-scope
        // decrement.
        uint8_t *const sink_data = buffer->data();
        const size_t sink_size = buffer->size();
        auto request = request_async(Opcode::ReadFH,
                                     writer.take(),
                                     sink_data,
                                     sink_size,
                                     buffer);
        handle->read_prefetches.push_back(RemoteHandle::ReadPrefetch{
          next_offset,
          handle->read_cache_generation,
          handle->remote_fh,   // CT-012: fh this prefetch was issued against
          std::move(buffer),
          std::move(request),
        });
        ++issued;
        next_offset += request_size;
      }
    return issued;
  }

  // Discard cached read state without treating the operation as a file
  // mutation. Content mutations must use _invalidate_read_buffer_locked so
  // in-flight readers can detect and retry a stale response.
  static void _discard_read_buffer_contents_locked(RemoteHandle *handle)
  {
    handle->read_offset = 0;
    handle->read_buffer.clear();
    handle->read_spare_buffer.clear();
    handle->eof_known = false;
    handle->eof_offset = 0;
    _reset_read_sequence_locked(handle);
  }

  static void _invalidate_read_buffer_locked(RemoteHandle *handle)
  {
    ++handle->read_cache_generation;
    _discard_read_buffer_contents_locked(handle);
  }

  static void _clear_buffers_locked(RemoteHandle *handle)
  {
    _invalidate_read_buffer_locked(handle);
    handle->write_offset = 0;
    handle->write_credentials = {};
    handle->write_buffer.clear();
    handle->write_inflights.clear();
    handle->write_inflight_bytes = 0;
    handle->buffered_append_buffer = RawByteBuffer{};
    handle->buffered_append_credentials = {};
    handle->buffered_append_offset = 0;
    handle->buffered_append_inflight = false;
    handle->buffered_append_admitting = false;
  }

  bool drain_pending_writes_for_release_locked(RemoteHandle *handle,
                                               std::unique_lock<std::mutex> *lock,
                                               std::vector<std::exception_ptr> *errors)
  {
    bool had_pending_writes = false;
    for(;;)
      {
        if(handle->buffered_append_worker_running)
          {
            had_pending_writes = true;
            handle->state_cv.wait(*lock,[handle] {
              return !handle->buffered_append_worker_running;
            });
            continue;
          }
        if(!handle->buffered_append_buffer.empty())
          {
            had_pending_writes = true;
            try
              {
                flush_buffered_append_inline_locked(handle,lock);
              }
            catch(...)
              {
                errors->push_back(std::current_exception());
              }
            continue;
          }
        if(!handle->write_inflights.empty())
          {
            had_pending_writes = true;
            try
              {
                wait_inflight_write_locked(handle,lock);
              }
            catch(...)
              {
                // Capture every distinct failure so a release with multiple
                // failing inflights reports all of them, not just the first.
                // The earlier first-error-wins logic silently lost later
                // errnos (e.g. ENOSPC after an initial EIO), leading the
                // caller to mis-diagnose and retry for the wrong cause.
                errors->push_back(std::current_exception());
              }
            continue;
          }

        if(handle->write_buffer.empty())
          return had_pending_writes;

        had_pending_writes = true;
        try
          {
            if((handle->flags & O_APPEND) != 0)
              {
                flush_write_buffer_sync_locked(handle,lock);
                continue;
              }

            start_async_write_locked(handle);
          }
        catch(...)
          {
            // Record this buffered-write failure and try the sync path to
            // drain any leftover buffered data — a transient async failure
            // (e.g. short-lived connection blip) may still succeed via a
            // blocking sync flush. If the sync path also fails, that goes
            // into the errors vector too. Bail only when both queues are
            // empty so we can't loop on an undrained buffered chunk.
            errors->push_back(std::current_exception());
            if(handle->write_inflights.empty())
              {
                try
                  {
                    flush_write_buffer_sync_locked(handle,lock);
                  }
                catch(...)
                  {
                    errors->push_back(std::current_exception());
                  }
              }
            if(!has_pending_write_data_locked(handle))
              return had_pending_writes;
          }
      }
  }

  // Throwing drain: every inflight retired and the buffer written, or the
  // first failure propagates. Used where the failure belongs to the caller
  // (write_fh's own window).
  void drain_pending_writes_locked(RemoteHandle *handle,
                                   std::unique_lock<std::mutex> *lock)
  {
    for(;;)
      {
        if(handle->buffered_append_worker_running)
          {
            handle->state_cv.wait(*lock,[handle] {
              return !handle->buffered_append_worker_running;
            });
            continue;
          }
        if(!handle->buffered_append_buffer.empty())
          {
            flush_buffered_append_inline_locked(handle,lock);
            continue;
          }
        if(!has_pending_write_data_locked(handle))
          break;
        if(!handle->write_inflights.empty())
          {
            wait_inflight_write_locked(handle,lock);
            continue;
          }

        if((handle->flags & O_APPEND) != 0)
          {
            flush_write_buffer_sync_locked(handle,lock);
            continue;
          }

        start_async_write_locked(handle);
      }
  }

  // Latching drain for every other caller. Write data may belong to earlier
  // write_fh calls that already returned success, so a failure is latched on
  // the handle (first error wins) and reported by the writer's next
  // write/flush/fsync/close instead of surfacing on an unrelated read or
  // stat. The remaining pending data is discarded so the handle and the
  // read-cache gate return to a clean state.
  bool flush_pending_writes_locked(RemoteHandle *handle,
                                   std::unique_lock<std::mutex> *lock)
  {
    // Hot path: pure-read workloads call this once per fuse_read with both
    // queues empty.
    if(!has_pending_write_data_locked(handle) &&
       !handle->buffered_append_worker_running)
      return false;

    try
      {
        drain_pending_writes_locked(handle,lock);
      }
    catch(...)
      {
        if(!lock->owns_lock())
          lock->lock();
        if(!handle->write_error)
          handle->write_error = std::current_exception();
        handle->write_buffer.clear();
        abort_read_cache_mutation_locked(handle,lock);
      }
    return true;
  }

  // Report (and clear) a latched asynchronous write failure.
  static void throw_latched_write_error_locked(RemoteHandle *handle)
  {
    if(!handle->write_error)
      return;
    std::rethrow_exception(std::exchange(handle->write_error,nullptr));
  }

  // write_fh found the window full (or the buffer cannot start async):
  // retire the oldest inflight to open one slot, rather than draining the
  // whole window. O_APPEND (never async) and an empty window fall back to the
  // throwing full drain.
  void advance_write_window_locked(RemoteHandle *handle,
                                   std::unique_lock<std::mutex> *lock)
  {
    if(((handle->flags & O_APPEND) == 0) && !handle->write_inflights.empty())
      {
        if(!metrics_enabled())
          {
            wait_inflight_write_locked(handle,lock);
            return;
          }
        // Attribute the wait to the first blocking admission predicate. An
        // empty buffer or an open window means the caller retires the oldest
        // write for ordering/latching (e.g. a sync flush), not a full window.
        const char *reason = "client.write.window_wait.other";
        const char *reason_ns = "client.write.window_wait.other_ns";
        if(!handle->write_buffer.empty())
          {
            switch(write_window_block_locked(handle))
              {
              case WriteWindowBlock::Count:
                reason = "client.write.window_wait.count";
                reason_ns = "client.write.window_wait.count_ns";
                break;
              case WriteWindowBlock::Bytes:
                reason = "client.write.window_wait.bytes";
                reason_ns = "client.write.window_wait.bytes_ns";
                break;
              case WriteWindowBlock::Range:
                reason = "client.write.window_wait.range";
                reason_ns = "client.write.window_wait.range_ns";
                break;
              case WriteWindowBlock::None:
                break;
              }
          }
        metric_count(reason);
        const uint64_t start_ns = metric_now_ns();
        wait_inflight_write_locked(handle,lock);
        metric_observe(reason_ns,metric_now_ns() - start_ns);
        return;
      }
    drain_pending_writes_locked(handle,lock);
    invalidate_attr_cache_path(handle->path,false);
  }

  // End of a non-O_APPEND write_fh: retire inflights that have already
  // completed (a failure among them is thrown to this write), start a full
  // buffer if the window has room, and leave the rest in flight with the
  // read-cache gate still set. Gate waiters are woken so they can settle the
  // window (settle_deferred_writes) instead of waiting for a close.
  void defer_write_window_locked(RemoteHandle *handle,
                                 std::unique_lock<std::mutex> *lock)
  {
    if((handle->flags & (O_SYNC | O_DSYNC)) != 0)
      {
        // A synchronous write must not return merely because its bytes are
        // queued. Reuse the established drain, error latching, attribute
        // invalidation, and cache-gate completion paths.
        flush_pending_writes_and_invalidate_attr_locked(handle,lock);
        finish_read_cache_mutation_if_drained_locked(handle,lock);
        return;
      }
    while(!handle->write_inflights.empty() &&
          handle->write_inflights.front().request.ready())
      wait_inflight_write_locked(handle,lock);
    while(!handle->write_buffer.empty())
      {
        bool overlaps = false;
        for(const auto &inflight : handle->write_inflights)
          {
            // Ordered-start differences cannot wrap and avoid overflowing an
            // interval end even for a valid range reaching the offset limit.
            overlaps = (handle->write_offset <= inflight.offset)
              ? (inflight.offset - handle->write_offset < handle->write_buffer.size())
              : (handle->write_offset - inflight.offset < inflight.size);
            if(overlaps)
              break;
          }
        if(!overlaps)
          break;
        advance_write_window_locked(handle,lock);
      }
    if(handle->write_buffer.size() == _write_coalesce_size)
      start_async_write_locked(handle);
    if(has_pending_write_data_locked(handle))
      {
        handle->write_deferred.store(true,std::memory_order_release);
        notify_write_deferred();
      }
    else
      {
        finish_read_cache_mutation_if_drained_locked(handle,lock);
      }
  }

  void flush_pending_writes_and_invalidate_attr_locked(RemoteHandle *handle,
                                                       std::unique_lock<std::mutex> *lock)
  {
    // Hot path: pure-read workloads call this once per fuse_read with no
    // pending writes. Defer the path lookup to the slow path so we don't
    // touch handle->path on every read. RemoteHandle::path is set once at
    // open and never mutated, and the lock is held when we use it, so the
    // by-reference call is safe.
    if(flush_pending_writes_locked(handle,lock))
      invalidate_attr_cache_path(handle->path,false);
  }

  bool metadata_cache_enabled() const noexcept
  {
    return _metadata_cache_ttl.count() > 0;
  }

  uint64_t metadata_cache_generation() const noexcept
  {
    return _metadata_cache_generation.load(std::memory_order_acquire);
  }

  uint64_t xattr_negative_cache_generation() const noexcept
  {
    return _xattr_negative_cache_generation.load(std::memory_order_acquire);
  }

  // Reopen identity seeding from an fgetattr-grade stat (Create reply attrs,
  // by-fh FGetAttr, or the lib's fgetattr-verified expected identity). Never
  // seeded from the path-keyed metadata cache: that entry can name a
  // different inode that once lived at the same path.
  static void seed_reopen_identity(RemoteHandle *handle,
                                   const struct stat &st) noexcept
  {
    handle->reopen_identity_dev = st.st_dev;
    handle->reopen_identity_ino = st.st_ino;
    handle->reopen_identity_known = true;
  }

  bool try_get_cached_attr(const std::string_view path, struct stat *st)
  {
    if(!metadata_cache_enabled())
      {
        metric_count("client.metadata_cache.disabled_misses");
        return false;
      }

    const RequestCredentials credentials = g_request_credentials;
    const auto now = std::chrono::steady_clock::now();
    // Reuse a thread-local probe key so steady-state cache hits don't
    // allocate the path string on every lookup. The key never escapes
    // this function (find() takes a const reference) so the storage is
    // safe to reuse on the next call.
    thread_local MetadataCacheKey probe_key;
    probe_key.path.assign(path.data(),path.size());
    probe_key.credentials = credentials;
    MetadataCache::Outcome outcome;
    {
      std::lock_guard<std::mutex> lock(_metadata_cache.mutex());
      outcome = _metadata_cache.try_get_locked(probe_key,now,st);
    }
    // Bump the per-outcome counter outside the cache mutex. Each metric_count
    // carries its own atomic — keeping it inside the lock serialised every
    // other lookup behind the histogram update.
    switch(outcome)
      {
      case MetadataCache::Outcome::Miss:
        metric_count("client.metadata_cache.misses");
        return false;
      case MetadataCache::Outcome::ExpiredMiss:
        metric_count("client.metadata_cache.expired_misses");
        return false;
      case MetadataCache::Outcome::Hit:
        metric_count("client.metadata_cache.hits");
        return true;
      }
    return false;
  }

  void remember_attr_if_generation(const std::string_view path,
                                   const struct stat &st,
                                   const uint64_t generation)
  {
    if(!metadata_cache_enabled())
      return;

    const RequestCredentials credentials = g_request_credentials;
    const auto expires_at = std::chrono::steady_clock::now() + _metadata_cache_ttl;
    size_t size_after_insert = 0;
    size_t pruned = 0;
    MetadataCache::RememberOutcome outcome;
    bool stale = false;
    {
      std::lock_guard<std::mutex> lock(_metadata_cache.mutex());
      if(_metadata_cache.generation() != generation)
        {
          stale = true;
        }
      else
        {
          pruned = _metadata_cache.prune_expired_locked(expires_at - _metadata_cache_ttl);
          remember_attr_locked(path,credentials,st,expires_at,&outcome);
          size_after_insert = _metadata_cache.size();
        }
    }
    // Snapshot under the lock; bump per-counter metrics outside.
    if(stale)
      {
        metric_count("client.metadata_cache.stale_inserts_skipped");
        return;
      }
    if(pruned > 0)
      metric_count("client.metadata_cache.expired_pruned",pruned);
    if(outcome.lru_evictions > 0)
      metric_count("client.metadata_cache.lru_evictions",outcome.lru_evictions);
    if(outcome.updates > 0)
      metric_count("client.metadata_cache.updates",outcome.updates);
    if(outcome.inserts > 0)
      metric_count("client.metadata_cache.inserts",outcome.inserts);
    metric_observe("client.metadata_cache.size",size_after_insert);
  }

  // Returns a non-owning slice into `path`; callers consume it synchronously
  // before the original `path` goes out of scope.
  static std::string_view parent_remote_path(const std::string_view path) noexcept
  {
    if(path.empty() || (path == "/"))
      return "/";

    const size_t slash = path.find_last_of('/');
    if((slash == std::string_view::npos) || (slash == 0))
      return "/";
    return path.substr(0,slash);
  }

  static std::string join_remote_path(const std::string_view dir_path,
                                      const std::string_view name)
  {
    if(name == ".")
      return dir_path.empty() ? "/" : std::string(dir_path);
    if(name == "..")
      return std::string(parent_remote_path(dir_path));
    // Build the result with a single reservation + appends so the joined
    // path is exactly one heap allocation per call. This is on the
    // readdir_plus hot path where the loop emits one path per directory entry.
    std::string out;
    if(dir_path.empty() || (dir_path == "/"))
      {
        out.reserve(1 + name.size());
        out.push_back('/');
        out.append(name);
        return out;
      }
    out.reserve(dir_path.size() + 1 + name.size());
    out.append(dir_path);
    out.push_back('/');
    out.append(name);
    return out;
  }

  static bool _path_matches_or_is_child(const std::string_view candidate,
                                       const std::string_view path) noexcept
  {
    if(candidate == path)
      return true;
    if(path == "/")
      return true;
    return (candidate.size() > path.size()) &&
           (candidate.compare(0,path.size(),path) == 0) &&
           (candidate[path.size()] == '/');
  }

  // Shared path-invalidation predicate for the metadata / metadata-negative /
  // xattr-negative caches: an exact path match, or the path plus its
  // descendants when include_children is set. Templated over the cache key type
  // (each exposes `.path`) so the three invalidate_* sites share one form
  // instead of inlining the same ternary.
  template<typename Key>
  static bool _key_path_invalidation_match(const Key &key,
                                           const std::string_view path,
                                           const bool include_children) noexcept
  {
    return include_children ? _path_matches_or_is_child(key.path,path)
                            : (key.path == path);
  }

  void invalidate_attr_cache_path(const std::string_view path, const bool include_children)
  {
    if(!metadata_cache_enabled())
      return;

    // Path aliases share inode metadata. Clear the bounded positive cache as
    // one coherent object and advance the generation before erasing it, so a
    // reply already in flight cannot reinsert an old hardlink alias.
    _metadata_cache.bump_generation();
    size_t erased = 0;
    {
      std::lock_guard<std::mutex> lock(_metadata_cache.mutex());
      erased = _metadata_cache.size();
      _metadata_cache.clear_locked();
    }
    if(erased > 0)
      metric_observe("client.metadata_cache.invalidated",erased);
    // Negative metadata remains path scoped; whole-positive invalidation
    // must not turn unrelated cached ENOENT results into lookups.
    invalidate_metadata_negative_cache_path(path,include_children);
  }

  // Shared post-mutation invalidation for mkdir/unlink/rmdir/create/mknod:
  // drop any cached metadata (and negative metadata) for the entry itself,
  // re-stat its parent, and drop the negative xattr entry for the entry.
  // Call order matches every prior inline site verbatim.
  void invalidate_created_path(const std::string_view path, const bool include_children)
  {
    invalidate_attr_cache_path(path,include_children);
    invalidate_attr_cache_path(parent_remote_path(path),false);
    invalidate_xattr_negative_cache_path(path,include_children);
  }

  static bool _cacheable_metadata_negative_errno(const int errnum) noexcept
  {
    return (errnum == ENOENT) || (errnum == ENOTDIR) || (errnum == EACCES);
  }

  bool try_get_cached_metadata_negative(const std::string_view path, int *errnum)
  {
    if(!metadata_cache_enabled())
      {
        metric_count("client.metadata_negative_cache.disabled_misses");
        return false;
      }

    const RequestCredentials credentials = g_request_credentials;
    const auto now = std::chrono::steady_clock::now();
    // Reuse a thread-local probe key (see try_get_cached_attr).
    thread_local MetadataCacheKey probe_key;
    probe_key.path.assign(path.data(),path.size());
    probe_key.credentials = credentials;
    MetadataNegativeCache::Outcome outcome;
    {
      std::lock_guard<std::mutex> lock(_metadata_negative_cache.mutex());
      outcome = _metadata_negative_cache.try_get_locked(probe_key,now,errnum);
    }
    // Bump the per-outcome counter outside the lock — same hoist pattern
    // as try_get_cached_attr.
    switch(outcome)
      {
      case MetadataNegativeCache::Outcome::Miss:
        metric_count("client.metadata_negative_cache.misses");
        return false;
      case MetadataNegativeCache::Outcome::ExpiredMiss:
        metric_count("client.metadata_negative_cache.expired_misses");
        return false;
      case MetadataNegativeCache::Outcome::Hit:
        metric_count("client.metadata_negative_cache.hits");
        return true;
      }
    return false;
  }

  // Probe-then-throw one cached negative metadata result. Sequences the probe
  // and the throw inside one body (no two-argument evaluation-order hazard).
  void throw_if_cached_metadata_negative(const std::string_view path, const char *op_name)
  {
    int cached_errnum = 0;
    if(try_get_cached_metadata_negative(path,&cached_errnum))
      throw RpcError(cached_errnum,op_name);
  }

  void remember_metadata_negative_if_generation(const std::string_view path,
                                                const int errnum,
                                                const uint64_t generation)
  {
    if(!metadata_cache_enabled())
      return;
    if(!_cacheable_metadata_negative_errno(errnum))
      return;

    const RequestCredentials credentials = g_request_credentials;
    const auto expires_at = std::chrono::steady_clock::now() + kClientMetadataNegativeCacheTtl;
    size_t size_after_insert = 0;
    size_t pruned = 0;
    MetadataNegativeCache::RememberOutcome outcome;
    bool stale = false;
    {
      std::lock_guard<std::mutex> lock(_metadata_negative_cache.mutex());
      if(_metadata_negative_cache.generation() != generation)
        {
          stale = true;
        }
      else
        {
          pruned = _metadata_negative_cache.prune_expired_locked(expires_at - kClientMetadataNegativeCacheTtl);
          remember_metadata_negative_locked(path,credentials,errnum,expires_at,&outcome);
          size_after_insert = _metadata_negative_cache.size();
        }
    }
    // Snapshot under the lock; bump per-counter metrics outside.
    if(stale)
      {
        metric_count("client.metadata_negative_cache.stale_inserts_skipped");
        return;
      }
    if(pruned > 0)
      metric_count("client.metadata_negative_cache.expired_pruned",pruned);
    if(outcome.lru_evictions > 0)
      metric_count("client.metadata_negative_cache.lru_evictions",outcome.lru_evictions);
    if(outcome.updates > 0)
      metric_count("client.metadata_negative_cache.updates",outcome.updates);
    if(outcome.inserts > 0)
      metric_count("client.metadata_negative_cache.inserts",outcome.inserts);
    metric_observe("client.metadata_negative_cache.size",size_after_insert);
  }

  void invalidate_metadata_negative_cache_path(const std::string_view path, const bool include_children)
  {
    if(!metadata_cache_enabled())
      return;

    _metadata_negative_cache.bump_generation();
    size_t erased;
    {
      std::lock_guard<std::mutex> lock(_metadata_negative_cache.mutex());
      erased = invalidate_metadata_negative_cache_path_locked(path,include_children);
    }
    // Histogram has its own atomic; emit after the cache mutex is released so
    // the next probing caller doesn't queue behind the bump.
    if(erased > 0)
      metric_observe("client.metadata_negative_cache.invalidated",erased);
  }

  void invalidate_metadata_negative_cache_path_if_generation(const std::string_view path,
                                                            const bool include_children,
                                                            const uint64_t generation)
  {
    if(!metadata_cache_enabled())
      return;

    size_t erased = 0;
    bool stale = false;
    {
      std::lock_guard<std::mutex> lock(_metadata_negative_cache.mutex());
      if(_metadata_negative_cache.generation() != generation)
        stale = true;
      else
        {
          _metadata_negative_cache.bump_generation();
          erased = invalidate_metadata_negative_cache_path_locked(path,include_children);
        }
    }
    // Emit the metric after dropping the cache mutex so concurrent probing
    // callers don't queue behind the histogram atomic.
    if(stale)
      {
        metric_count("client.metadata_negative_cache.stale_invalidations_skipped");
        return;
      }
    if(erased > 0)
      metric_observe("client.metadata_negative_cache.invalidated",erased);
  }

  // Returns the number of erased entries. The caller decides whether to emit
  // the client.metadata_negative_cache.invalidated histogram outside the
  // lock — see the two wrappers above. Returning the count instead of
  // emitting inline keeps the lock-held critical section short.
  size_t invalidate_metadata_negative_cache_path_locked(const std::string_view path,
                                                       const bool include_children)
  {
    return _metadata_negative_cache.remove_if_locked([&](const MetadataCacheKey &key,
                                                         const MetadataNegativeCache::Entry &) {
      return _key_path_invalidation_match(key,path,include_children);
    });
  }

  void invalidate_metadata_negative_cache_paths(const std::vector<std::string> &paths)
  {
    if(!metadata_cache_enabled() || paths.empty())
      return;

    // Build the lookup set from string_views so we avoid copying every path
    // out of the input vector. Paths live for the duration of this call —
    // the input vector is alive throughout the body and the set is destroyed
    // before we return — so the views are safe.
    std::unordered_set<std::string_view> path_set;
    path_set.reserve(paths.size());
    for(const auto &path : paths)
      path_set.insert(std::string_view(path));
    size_t erased = 0;
    {
      std::lock_guard<std::mutex> lock(_metadata_negative_cache.mutex());
      erased = _metadata_negative_cache.remove_if_locked([&](const MetadataCacheKey &key,
                                                             const MetadataNegativeCache::Entry &) {
        return path_set.find(std::string_view(key.path)) != path_set.end();
      });
    }
    // Histogram has its own atomic; emit after the cache mutex is released so
    // the next probing caller doesn't queue behind the bump.
    if(erased > 0)
      metric_observe("client.metadata_negative_cache.invalidated",erased);
  }

  // Builds the owning probe key (reusing a thread-local to avoid an allocation
  // on the update path) and delegates the insert/update to the cache. The
  // caller holds _metadata_negative_cache.mutex().
  void remember_metadata_negative_locked(const std::string_view path,
                                         const RequestCredentials &credentials,
                                         const int errnum,
                                         const std::chrono::steady_clock::time_point expires_at,
                                         MetadataNegativeCache::RememberOutcome *outcome)
  {
    thread_local MetadataCacheKey probe_key;
    probe_key.path.assign(path.data(),path.size());
    probe_key.credentials = credentials;
    _metadata_negative_cache.remember_locked(std::move(probe_key),errnum,expires_at,outcome);
  }

  static bool _is_missing_xattr_errno(const int errnum) noexcept
  {
    if(errnum == ENODATA)
      return true;
#ifdef ENOATTR
    if(errnum == ENOATTR)
      return true;
#endif
    return false;
  }

  static bool _is_unsupported_xattr_errno(const int errnum) noexcept
  {
    if(errnum == ENOTSUP)
      return true;
#ifdef EOPNOTSUPP
    if(errnum == EOPNOTSUPP)
      return true;
#endif
    return false;
  }

  static bool _cacheable_xattr_negative_errno(const XattrNegativeCacheOp op, const int errnum) noexcept
  {
    if(_is_unsupported_xattr_errno(errnum))
      return true;
    return (op == XattrNegativeCacheOp::Get) && _is_missing_xattr_errno(errnum);
  }

  bool try_get_cached_xattr_negative(const XattrNegativeCacheOp op,
                                     const std::string_view path,
                                     const std::string_view name,
                                     int *errnum)
  {
    const RequestCredentials credentials = g_request_credentials;
    const auto now = std::chrono::steady_clock::now();
    // Reuse a thread-local probe key so steady-state cache hits don't
    // allocate the path / name strings on every lookup. find() takes a
    // const reference; the key never enters the map (inserts construct
    // their own owned key in remember_xattr_negative_locked).
    thread_local XattrNegativeCacheKey probe_key;
    probe_key.op = op;
    probe_key.path.assign(path.data(),path.size());
    probe_key.name.assign(name.data(),name.size());
    probe_key.credentials = credentials;
    XattrNegativeCache::Outcome outcome;
    {
      std::lock_guard<std::mutex> lock(_xattr_negative_cache.mutex());
      outcome = _xattr_negative_cache.try_get_locked(probe_key,now,errnum);
    }
    // Bump the per-outcome counter outside the lock — same hoist pattern
    // as try_get_cached_attr / try_get_cached_metadata_negative.
    switch(outcome)
      {
      case XattrNegativeCache::Outcome::Miss:
        metric_count("client.xattr_negative_cache.misses");
        return false;
      case XattrNegativeCache::Outcome::ExpiredMiss:
        metric_count("client.xattr_negative_cache.expired_misses");
        return false;
      case XattrNegativeCache::Outcome::Hit:
        metric_count("client.xattr_negative_cache.hits");
        return true;
      }
    return false;
  }

  // Probe-then-throw one cached negative xattr result. Same ordering and
  // RpcError construction as prior call sites: probe evaluates first, then
  // the non-zero errnum it stores is read into the exception. Keeps the
  // metric counts identical because the probe itself records them.
  void throw_if_cached_xattr_negative(const XattrNegativeCacheOp op,
                                      const std::string_view path,
                                      const std::string_view name,
                                      const char *op_name)
  {
    int cached_errnum = 0;
    if(try_get_cached_xattr_negative(op,path,name,&cached_errnum))
      throw RpcError(cached_errnum,op_name);
  }

  void remember_xattr_negative_if_generation(const XattrNegativeCacheOp op,
                                             const std::string_view path,
                                             const std::string_view name,
                                             const int errnum,
                                             const uint64_t generation)
  {
    if(!_cacheable_xattr_negative_errno(op,errnum))
      return;

    const RequestCredentials credentials = g_request_credentials;
    const auto expires_at = std::chrono::steady_clock::now() + kClientXattrNegativeCacheTtl;
    size_t size_after_insert = 0;
    size_t pruned = 0;
    XattrNegativeCache::RememberOutcome outcome;
    bool stale = false;
    {
      std::lock_guard<std::mutex> lock(_xattr_negative_cache.mutex());
      if(_xattr_negative_cache.generation() != generation)
        {
          stale = true;
        }
      else
        {
          pruned = _xattr_negative_cache.prune_expired_locked(expires_at - kClientXattrNegativeCacheTtl);
          remember_xattr_negative_locked(op,path,name,credentials,errnum,expires_at,&outcome);
          size_after_insert = _xattr_negative_cache.size();
        }
    }
    if(stale)
      {
        metric_count("client.xattr_negative_cache.stale_inserts_skipped");
        return;
      }
    if(pruned > 0)
      metric_count("client.xattr_negative_cache.expired_pruned",pruned);
    if(outcome.lru_evictions > 0)
      metric_count("client.xattr_negative_cache.lru_evictions",outcome.lru_evictions);
    if(outcome.updates > 0)
      metric_count("client.xattr_negative_cache.updates",outcome.updates);
    if(outcome.inserts > 0)
      metric_count("client.xattr_negative_cache.inserts",outcome.inserts);
    metric_observe("client.xattr_negative_cache.size",size_after_insert);
  }

  void invalidate_xattr_negative_cache_path(const std::string_view path, const bool include_children)
  {
    _xattr_negative_cache.bump_generation();
    size_t erased = 0;
    {
      std::lock_guard<std::mutex> lock(_xattr_negative_cache.mutex());
      erased = _xattr_negative_cache.remove_if_locked([&](const XattrNegativeCacheKey &key,
                                                          const XattrNegativeCache::Entry &) {
        return _key_path_invalidation_match(key,path,include_children);
      });
    }
    // Histogram has its own atomic; emit after the cache mutex is released so
    // the next probing caller doesn't queue behind the bump.
    if(erased > 0)
      metric_observe("client.xattr_negative_cache.invalidated",erased);
  }

  // Builds the owning probe key (reusing a thread-local to avoid allocations
  // on the update path) and delegates the insert/update to the cache. The
  // caller holds _xattr_negative_cache.mutex().
  void remember_xattr_negative_locked(const XattrNegativeCacheOp op,
                                      const std::string_view path,
                                      const std::string_view name,
                                      const RequestCredentials &credentials,
                                      const int errnum,
                                      const std::chrono::steady_clock::time_point expires_at,
                                      XattrNegativeCache::RememberOutcome *outcome)
  {
    thread_local XattrNegativeCacheKey probe_key;
    probe_key.op = op;
    probe_key.path.assign(path.data(),path.size());
    probe_key.name.assign(name.data(),name.size());
    probe_key.credentials = credentials;
    _xattr_negative_cache.remember_locked(std::move(probe_key),errnum,expires_at,outcome);
  }

  // Builds the owning probe key (reusing a thread-local to avoid an allocation
  // on the update path) and delegates the insert/update to the cache. The
  // caller holds _metadata_cache.mutex().
  void remember_attr_locked(const std::string_view path,
                            const RequestCredentials &credentials,
                            const struct stat &st,
                            const std::chrono::steady_clock::time_point expires_at,
                            MetadataCache::RememberOutcome *outcome)
  {
    thread_local MetadataCacheKey probe_key;
    probe_key.path.assign(path.data(),path.size());
    probe_key.credentials = credentials;
    _metadata_cache.remember_locked(std::move(probe_key),st,expires_at,outcome);
  }

  void read_fh_remote_into(const uint64_t remote_fh,
                           const uint64_t offset,
                           const uint32_t size,
                           RawByteBuffer *out)
  {
    if(size == 0)
      {
        out->clear();
        return;
      }

    out->resize_uninitialized(size);
    const size_t got = read_fh_remote_to_sink(remote_fh,offset,size,out->data());
    out->resize_uninitialized(got);
  }

  size_t read_fh_remote_to_sink(const uint64_t remote_fh,
                                const uint64_t offset,
                                const uint32_t size,
                                uint8_t *sink)
  {
    if(size == 0)
      return 0;

    BufferWriter writer;

    writer.reserve(kReadFHRequestPayloadSize);
    writer.u64(remote_fh);
    writer.i64(offset);
    writer.u32(size);
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const size_t got = request_into(Opcode::ReadFH,writer.take(),sink,size);
    if(start_ns != 0)
      metric_observe("client.read.remote_request_ns",metric_now_ns() - start_ns);
    metric_observe("client.read.remote_response_bytes",got);
    return got;
  }

  size_t read_fh_direct_locked(RemoteHandle *handle,
                               char *out,
                               const uint64_t offset,
                               const uint32_t size,
                               std::unique_lock<std::mutex> *lock)
  {
    // Preserve the original serial path for small reads. Larger direct reads
    // use independent 512 KiB sinks, at most four outstanding at a time.
    if(size > (512U * 1024U))
      return read_fh_direct_async_locked(handle,out,offset,size,lock);

    _discard_read_buffer_contents_locked(handle);

    // Accumulate direct_requests inside the loop and emit one metric_count when
    // the loop finishes. The direct_response_bytes histogram records per-chunk
    // distribution and must stay inside the loop.
    size_t direct_requests_total = 0;
    size_t out_size = 0;
    while(out_size < size)
      {
        const uint64_t current_offset = offset + out_size;
        const uint32_t chunk =
          read_write_chunk_size(static_cast<uint64_t>(size - out_size),kMaxReadRequestSize);
        wait_for_read_cache_mutations_drained_locked(handle,lock);
        const uint64_t read_cache_generation = handle->read_cache_generation;
        const uint64_t remote_fh = ensure_remote_fh_locked(handle,lock);

        lock->unlock();
        size_t got = 0;
        // CT-012 / PR-072: reads are idempotent. Reopen and retry once on
        // EBADF (lost server fh) or EIO (transport died; pool redials).
        // Non-idempotent fh ops retry on EBADF only (CT-047).
        try
          {
            got = read_fh_remote_to_sink(remote_fh,
                                         current_offset,
                                         chunk,
                                         reinterpret_cast<uint8_t *>(out + out_size));
          }
        catch(const RpcError &error)
          {
            // Reads are idempotent: retry once on EBADF (server lost the
            // fh; reopen needed) AND on EIO (transport died; the pool
            // redials and the read is simply re-issued). Non-idempotent
            // fh ops must retry on EBADF only.
            if((error.errnum() != EBADF) && (error.errnum() != EIO))
              throw;
            lock->lock();
            const uint64_t fresh_fh = reopen_stale_fh(handle,*lock,remote_fh);
            lock->unlock();
            got = read_fh_remote_to_sink(fresh_fh,
                                         current_offset,
                                         chunk,
                                         reinterpret_cast<uint8_t *>(out + out_size));
          }
        // Emit the per-chunk histogram before reacquiring handle->mutex; the
        // metric is independent of handle state. Both the normal and the
        // retry path leave the mutex unlocked here.
        metric_observe("client.read.direct_response_bytes",got);
        lock->lock();
        if((read_cache_generation != handle->read_cache_generation) ||
           read_cache_mutations_pending(handle))
          continue;

        ++direct_requests_total;
        out_size += got;
        // Short server read proves EOF at current_offset + got: memoize it
        // so the kernel's follow-up EOF-probe read is answered locally.
        // Generation checked above (we only reach here when current).
        if(_eof_trust.count() != 0 && (got < chunk))
          {
            handle->eof_known = true;
            handle->eof_offset = current_offset + got;
            handle->eof_expires_at = std::chrono::steady_clock::now() + _eof_trust;
          }
        if(got < chunk)
          break;
      }

    if(direct_requests_total > 0)
      metric_count("client.read.direct_requests",direct_requests_total);
    // Seed the sequential-continuation state so the NEXT read() call can take
    // the buffered-prefetch fall-through (read_fh's _direct_read branch checks
    // read_sequence_valid && offset == read_sequence_next). Without this the
    // fall-through is dead code: the direct path never set the sequence.
    // A short read (EOF) does not seed: the next read would be non-sequential.
    if(out_size == size)
      {
        handle->read_sequence_valid = true;
        handle->read_sequence_next = offset + out_size;
      }
    return out_size;
  }

  size_t read_fh_direct_async_locked(RemoteHandle *handle,
                                     char *out,
                                     const uint64_t offset,
                                     const uint32_t size,
                                     std::unique_lock<std::mutex> *lock)
  {
    constexpr uint32_t kChunkSize = 512U * 1024U;
    constexpr size_t kMaxInflight = 4;

    struct PendingRead
    {
      uint64_t offset = 0;
      uint64_t generation = 0;
      uint64_t fh = 0;
      uint32_t chunk = 0;
      size_t got = 0;
      std::exception_ptr error;
      ClientRequest request;
      bool rpc_metrics = false;
      bool dispatch_attempted = false;
      uint64_t rpc_start_ns = 0;
      const std::string *rpc_latency_name = nullptr;
    };

    _discard_read_buffer_contents_locked(handle);

    size_t direct_requests_total = 0;
    size_t async_batches = 0;
    size_t async_requests = 0;
    size_t async_ready_before_wait = 0;
    size_t out_size = 0;
    const auto finish_metrics = [&]() {
      lock->unlock();
      if(direct_requests_total > 0)
        metric_count("client.read.direct_requests",direct_requests_total);
      if(async_batches > 0)
        {
          metric_count("client.read.async_batches",async_batches);
          metric_count("client.read.async_requests",async_requests);
        }
      if(async_ready_before_wait > 0)
        metric_count("client.read.async_ready_before_wait",async_ready_before_wait);
      lock->lock();
    };

    // Pipelined requests retire in index order. These observations run from
    // issue to this slot's ordered retirement, so a completed later reply may
    // include time spent draining earlier siblings. They are not old serial
    // request/response timings. transport.request.ReadFH.latency_ns is the
    // authoritative transport reply-arrival measurement.
    const auto finish_rpc_metrics = [](PendingRead *pending) {
      if(!pending->rpc_metrics)
        return;
      pending->rpc_metrics = false;
      const uint64_t end_ns = metric_now_ns();
      const uint64_t elapsed_ns = end_ns - pending->rpc_start_ns;
      if(pending->error)
        {
          try
            {
              std::rethrow_exception(pending->error);
            }
          catch(const std::exception &)
            {
              metric_count(metric_name_for_opcode("client.rpc.",Opcode::ReadFH,".errors"));
              metric_observe(*pending->rpc_latency_name,elapsed_ns);
            }
          catch(...)
            {
            }
        }
      else
        {
          metric_observe(*pending->rpc_latency_name,elapsed_ns);
          metric_observe(metric_name_for_opcode("client.rpc.",Opcode::ReadFH,".response_bytes"),
                         pending->got);
          metric_observe("client.read.remote_request_ns",elapsed_ns);
        }
    };

    try
      {
        std::array<PendingRead,kMaxInflight> window;
        while(out_size < size)
          {
            const size_t batch_out_size = out_size;
            uint64_t issue_offset = offset + batch_out_size;
            size_t issue_remaining = size - batch_out_size;
            size_t issued = 0;
            std::exception_ptr issue_error;

            while((issued < kMaxInflight) && (issue_remaining > 0))
              {
                auto &pending = window[issued];
                pending = PendingRead{};
                pending.offset = issue_offset;
                pending.chunk = std::min<uint32_t>(
                  kChunkSize,static_cast<uint32_t>(issue_remaining));

                try
                  {
                    wait_for_read_cache_mutations_drained_locked(handle,lock);
                    pending.generation = handle->read_cache_generation;
                    pending.fh = ensure_remote_fh_locked(handle,lock);

                    BufferWriter writer;
                    writer.reserve(kReadFHRequestPayloadSize);
                    writer.u64(pending.fh);
                    writer.i64(pending.offset);
                    writer.u32(pending.chunk);
                    pending.dispatch_attempted = true;
                    lock->unlock();
                    const bool rpc_metrics = metrics_enabled();
                    const uint64_t rpc_start_ns = rpc_metrics ? metric_now_ns() : 0;
                    const std::string *const rpc_latency_name = rpc_metrics
                      ? &metric_name_for_opcode("client.rpc.",Opcode::ReadFH,".latency_ns")
                      : nullptr;
                    pending.rpc_metrics = rpc_metrics;
                    pending.rpc_start_ns = rpc_start_ns;
                    pending.rpc_latency_name = rpc_latency_name;
                    pending.request = request_async(
                      Opcode::ReadFH,
                      writer.take(),
                      reinterpret_cast<uint8_t *>(out + (pending.offset - offset)),
                      pending.chunk,
                      nullptr);
                    lock->lock();
                  }
                catch(...)
                  {
                    pending.error = std::current_exception();
                    if(pending.rpc_metrics)
                      finish_rpc_metrics(&pending);
                    if(!lock->owns_lock())
                      lock->lock();
                    issue_error = pending.error;
                    break;
                  }

                issue_offset += pending.chunk;
                issue_remaining -= pending.chunk;
                ++issued;
              }

            if((issued == 0) && !issue_error)
              throw std::logic_error("asynchronous direct read issued no chunks");

            ++async_batches;
            async_requests += issued;
            const uint64_t drain_start_ns =
              metrics_enabled() ? metric_now_ns() : 0;
            if(drain_start_ns != 0)
              metric_observe("client.read.async_window_depth",issued);
            lock->unlock();

            // Drain every request before inspecting or returning any result.
            // In particular, an early short/error reply never strands a later
            // writer into the caller's output buffer.
            for(size_t i = 0; i < issued; ++i)
              {
                auto &pending = window[i];
                if(pending.request.ready())
                  ++async_ready_before_wait;
                try
                  {
                    pending.got = pending.request.wait_size();
                  }
                catch(...)
                  {
                    pending.error = std::current_exception();
                  }
                finish_rpc_metrics(&pending);
                if(!pending.error)
                  {
                    metric_observe("client.read.remote_response_bytes",pending.got);
                    metric_observe("client.read.direct_response_bytes",pending.got);
                  }
              }
            if(drain_start_ns != 0)
              metric_observe("client.read.async_drain_ns",
                             metric_now_ns() - drain_start_ns);
            lock->lock();

            // Returns true when the whole current window must be replayed.
            // The synchronous replay is deliberately rare, idempotent, and
            // mirrors the serial path's one reopen+retry for EIO/EBADF.
            // Do not turn an ensure_remote_fh_locked failure into an extra
            // retry: in the serial implementation that setup is outside its
            // read retry scope. Only request_async dispatch errors enter here.
            const auto retry_dispatch_error = [&]() -> bool {
              if(!issue_error || !window[issued].dispatch_attempted)
                return false;
              const auto &failed = window[issued];
              if((failed.generation != handle->read_cache_generation) ||
                 read_cache_mutations_pending(handle))
                return true;

              try
                {
                  std::rethrow_exception(issue_error);
                }
              catch(const RpcError &error)
                {
                  if((error.errnum() != EBADF) && (error.errnum() != EIO))
                    throw;
                  const uint64_t fresh_fh =
                    reopen_stale_fh(handle,*lock,failed.fh);
                  lock->unlock();
                  size_t got = 0;
                  try
                    {
                      got = read_fh_remote_to_sink(
                        fresh_fh,failed.offset,failed.chunk,
                        reinterpret_cast<uint8_t *>(out + (failed.offset - offset)));
                    }
                  catch(...)
                    {
                      lock->lock();
                      throw;
                    }
                  metric_observe("client.read.direct_response_bytes",got);
                  lock->lock();
                  return true;
                }
            };

            if((issued == 0) && issue_error)
              {
                if(retry_dispatch_error())
                  {
                    out_size = batch_out_size;
                    continue;
                  }
                std::rethrow_exception(issue_error);
              }

            bool restart_batch = false;
            bool short_read = false;
            // Retire results in offset order, not completion order. This keeps
            // the serial path's first-error/first-short observable behavior.
            for(size_t i = 0; i < issued; ++i)
              {
                auto &pending = window[i];
                if(pending.error)
                  {
                    try
                      {
                        std::rethrow_exception(pending.error);
                      }
                    catch(const RpcError &error)
                      {
                        // Match the serial direct-read recovery exactly: one
                        // reopen+retry for EBADF or EIO, no retry otherwise.
                        if((error.errnum() != EBADF) && (error.errnum() != EIO))
                          throw;
                        const uint64_t fresh_fh =
                          reopen_stale_fh(handle,*lock,pending.fh);
                        lock->unlock();
                        try
                          {
                            pending.got = read_fh_remote_to_sink(
                              fresh_fh,
                              pending.offset,
                              pending.chunk,
                              reinterpret_cast<uint8_t *>(out + (pending.offset - offset)));
                          }
                        catch(...)
                          {
                            lock->lock();
                            throw;
                          }
                        metric_observe("client.read.direct_response_bytes",pending.got);
                        lock->lock();
                      }
                  }

                if((pending.generation != handle->read_cache_generation) ||
                   read_cache_mutations_pending(handle))
                  {
                    // Discard every result in this window. Reusing the same
                    // output range on the next attempt overwrites any stale
                    // bytes, exactly as a serial stale-read retry does.
                    restart_batch = true;
                    break;
                  }

                ++direct_requests_total;
                out_size += pending.got;
                if(_eof_trust.count() != 0 && (pending.got < pending.chunk))
                  {
                    handle->eof_known = true;
                    handle->eof_offset = pending.offset + pending.got;
                    handle->eof_expires_at =
                      std::chrono::steady_clock::now() + _eof_trust;
                  }
                if(pending.got < pending.chunk)
                  {
                    // Later replies have been drained but are intentionally
                    // ignored: the serial loop would never have issued them.
                    short_read = true;
                    break;
                  }
              }

            if(restart_batch)
              {
                out_size = batch_out_size;
                continue;
              }
            if(short_read)
              break;
            if(retry_dispatch_error())
              {
                out_size = batch_out_size;
                continue;
              }
            if(issue_error)
              std::rethrow_exception(issue_error);
          }
      }
    catch(...)
      {
        finish_metrics();
        throw;
      }

    finish_metrics();
    if(out_size == size)
      {
        handle->read_sequence_valid = true;
        handle->read_sequence_next = offset + out_size;
      }
    return out_size;
  }

  template<typename BuildPayload, typename DeserializePage, typename OnRpcError>
  void read_directory_pages(const std::string_view path,
                            const uint64_t cache_generation,
                            const Opcode opcode,
                            BuildPayload build_payload,
                            DeserializePage deserialize_page,
                            OnRpcError on_rpc_error)
  {
    int64_t cookie = 0;
    constexpr uint64_t kMaxDirectoryPages = 1048576U;
    uint64_t page_count = 0;
    bool directory_proven = false;
    try
      {
        for(; page_count < kMaxDirectoryPages; ++page_count)
          {
            BufferWriter writer;
            build_payload(&writer,cookie);

            RawByteBuffer response;
            try
              {
                response = request(opcode,writer.take());
              }
            catch(const RpcError &error)
              {
                on_rpc_error(error);
                throw;
              }

            directory_proven = true;
            BufferReader reader(response);
            const DirectoryPageResult page = deserialize_page(&reader);
            reader.expect_end();
            if(!page.has_more)
              break;
            if((page_count > 0) && (page.next_cookie <= cookie))
              throw std::runtime_error("server returned non-advancing directory cookie");
            cookie = page.next_cookie;
          }
      }
    catch(const RpcError &error)
      {
        // request()-level RpcError (e.g. ENOENT) was already handled by
        // on_rpc_error which recorded the negative result.
        // Deserialization-level RpcError (EOVERFLOW from reserve_dirent_record)
        // occurs after a successful server response proving the directory
        // exists — it must invalidate a stale negative entry.
        if(directory_proven && (error.errnum() == EOVERFLOW))
          invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
        throw;
      }
    catch(...)
      {
        // Non-RpcError throws after a successful server response prove the
        // directory exists. Invalidate the negative cache entry before
        // rethrowing so concurrent lookups don't see a stale result.
        if(directory_proven)
          invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
        throw;
      }
    invalidate_metadata_negative_cache_path_if_generation(path,false,cache_generation);
    if(page_count == kMaxDirectoryPages)
      throw std::runtime_error("directory pagination exceeded maximum page count");
  }

  DirectoryPageResult deserialize_dir_entries_into(const std::string_view dir_path,
                                                   BufferReader *reader,
                                                   fuse_dirents_t *buf)
  {
    const uint32_t count = reader->u32();
    DirectoryPageResult page;
    std::vector<std::string> listed_child_paths;
    const bool cache_enabled = metadata_cache_enabled();
    if(cache_enabled)
      listed_child_paths.reserve(std::min<uint32_t>(
        count,static_cast<uint32_t>(kClientMetadataNegativeCacheMaxEntries)));

    for(uint32_t i = 0; i < count; ++i)
      {
        const uint32_t namelen = reader->u32();
        const char *name = reinterpret_cast<const char *>(reader->bytes_view(namelen));
        const uint64_t ino = reader->u64();
        const uint32_t mode = reader->u32();

        if(!fuse_dirents_add_raw(buf,name,namelen,ino,mode))
          throw std::bad_alloc();
        if(cache_enabled &&
           !((namelen == 1) && (name[0] == '.')) &&
           !((namelen == 2) && (name[0] == '.') && (name[1] == '.')))
          listed_child_paths.push_back(
            join_remote_path(dir_path,std::string_view(name,namelen)));
      }
    invalidate_metadata_negative_cache_paths(listed_child_paths);
    page.next_cookie = reader->i64();
    page.has_more = (reader->u32() != 0);
    if(page.has_more && count == 0)
      throw std::runtime_error("invalid directory continuation");
    return page;
  }

  DirectoryPageResult deserialize_dir_entries_plus_into(const std::string_view dir_path,
                                                        BufferReader *reader,
                                                        fuse_dirents_t *buf,
                                                        const fuse_timeouts_t &timeouts,
                                                        const uint64_t cache_generation)
  {
    const uint32_t count = reader->u32();
    DirectoryPageResult page;
    std::unique_lock<std::mutex> cache_lock;
    // Default credentials remain invalid unless cache_eligible assigns the
    // current request credentials below.
    RequestCredentials credentials;
    std::chrono::steady_clock::time_point expires_at;
    std::vector<std::string> listed_child_paths;
    const bool cache_enabled = metadata_cache_enabled();
    if(cache_enabled)
      listed_child_paths.reserve(std::min<uint32_t>(
        count,static_cast<uint32_t>(kClientMetadataNegativeCacheMaxEntries)));
    const bool cache_eligible =
      cache_enabled &&
      (count <= kClientMetadataCacheMaxEntries);
    bool cache_entries = false;
    size_t prune_count = 0;
    MetadataCache::RememberOutcome outcome;
    if(cache_enabled && !cache_eligible)
      metric_count("client.metadata_cache.readdir_plus_skips");

    if(cache_eligible)
      {
        credentials = g_request_credentials;
        expires_at = std::chrono::steady_clock::now() + _metadata_cache_ttl;
        cache_lock = std::unique_lock<std::mutex>(_metadata_cache.mutex());
        if(_metadata_cache.generation() == cache_generation)
          {
            prune_count = _metadata_cache.prune_expired_locked(expires_at - _metadata_cache_ttl);
            cache_entries = true;
          }
        else
          {
            metric_count("client.metadata_cache.readdir_plus_stale_inserts_skipped");
          }
      }

    for(uint32_t i = 0; i < count; ++i)
      {
        const uint32_t namelen = reader->u32();
        const char *name = reinterpret_cast<const char *>(reader->bytes_view(namelen));
        const struct stat st = deserialize_stat(reader);

        if(!fuse_dirents_add_plus_raw(buf,name,namelen,st,timeouts))
          throw std::bad_alloc();
        const bool is_dot_or_dotdot =
          ((namelen == 1) && (name[0] == '.')) ||
          ((namelen == 2) && (name[0] == '.') && (name[1] == '.'));
        const bool need_joined_path =
          cache_enabled && !is_dot_or_dotdot;
        if(!need_joined_path && !cache_entries)
          continue;

        // Build the joined path once per entry and reuse it for the
        // negative-cache invalidation list and the positive-cache insert.
        // Previously the loop allocated up to ~6 std::strings per entry
        // (two std::string(name,namelen), two join_remote_path calls each
        // doing two operator+ allocations); now it allocates one per
        // listed child plus zero extra for the cache insert.
        std::string child_path =
          join_remote_path(dir_path,std::string_view(name,namelen));
        if(cache_entries)
          remember_attr_locked(child_path,credentials,st,expires_at,&outcome);
        if(need_joined_path)
          listed_child_paths.push_back(std::move(child_path));
      }
    // Snapshot metadata_cache_.size() under cache_lock (metadata_cache_mutex_)
    // before releasing it. metric_observe carries its own atomic and doesn't
    // need cache_lock; emitting both histograms after the unlock shortens the
    // critical section so the next metadata-RPC dispatcher (any try_get_cached_attr
    // / remember_attr_if_generation caller) doesn't queue behind the histogram
    // bumps. invalidate_metadata_negative_cache_paths takes a *different*
    // mutex (metadata_negative_cache_mutex_); calling it while cache_lock was
    // still held also nested those lock acquisitions — drop cache_lock first
    // to keep the locks independent on the unwind path.
    size_t metadata_cache_size_after_inserts = 0;
    if(cache_entries)
      metadata_cache_size_after_inserts = _metadata_cache.size();
    if(cache_lock.owns_lock())
      cache_lock.unlock();
    invalidate_metadata_negative_cache_paths(listed_child_paths);
    if(prune_count > 0)
      metric_count("client.metadata_cache.expired_pruned",prune_count);
    if(outcome.lru_evictions > 0)
      metric_count("client.metadata_cache.lru_evictions",outcome.lru_evictions);
    if(outcome.updates > 0)
      metric_count("client.metadata_cache.updates",outcome.updates);
    if(outcome.inserts > 0)
      metric_count("client.metadata_cache.inserts",outcome.inserts);
    if(cache_entries)
      {
        metric_observe("client.metadata_cache.readdir_plus_entries",count);
        metric_observe("client.metadata_cache.size",metadata_cache_size_after_inserts);
      }
    page.next_cookie = reader->i64();
    page.has_more = (reader->u32() != 0);
    if(page.has_more && count == 0)
      throw std::runtime_error("invalid directory continuation");
    return page;
  }

  ClientRequest request_async(const Opcode opcode,
                              std::vector<uint8_t> payload)
  {
    const uint64_t request_id = _next_request_id.fetch_add(1,std::memory_order_relaxed);

    if(metrics_enabled())
      {
        metric_count(metric_name_for_opcode("client.rpc.",opcode,".requests"));
        metric_observe(metric_name_for_opcode("client.rpc.",opcode,".request_bytes"),payload.size());
      }
    return _pool.start_request(request_id,opcode,std::move(payload),g_request_credentials);
  }


  ClientRequest request_async(const Opcode opcode,
                              std::vector<uint8_t> payload,
                              uint8_t *response_sink,
                              const size_t response_capacity,
                              std::shared_ptr<void> response_sink_owner)
  {
    const uint64_t request_id = _next_request_id.fetch_add(1,std::memory_order_relaxed);

    if(metrics_enabled())
      {
        metric_count(metric_name_for_opcode("client.rpc.",opcode,".requests"));
        metric_observe(metric_name_for_opcode("client.rpc.",opcode,".request_bytes"),payload.size());
        metric_observe(metric_name_for_opcode("client.rpc.",opcode,".direct_response_capacity"),
                       response_capacity);
      }
    return _pool.start_request(request_id,
                               opcode,
                               std::move(payload),
                               response_sink,
                               response_capacity,
                               std::move(response_sink_owner),
                               g_request_credentials);
  }

  ClientRequest request_async(const Opcode opcode,
                              std::vector<uint8_t> payload_prefix,
                              const uint8_t *payload_suffix_data,
                              const size_t payload_suffix_size,
                              std::shared_ptr<void> payload_suffix_owner,
                              const RequestCredentials &credentials)
  {
    const uint64_t request_id = _next_request_id.fetch_add(1,std::memory_order_relaxed);

    if(metrics_enabled())
      {
        metric_count(metric_name_for_opcode("client.rpc.",opcode,".requests"));
        metric_observe(metric_name_for_opcode("client.rpc.",opcode,".request_bytes"),
                       payload_prefix.size() + payload_suffix_size);
      }
    return _pool.start_request(request_id,
                               opcode,
                               std::move(payload_prefix),
                               payload_suffix_data,
                               payload_suffix_size,
                               std::move(payload_suffix_owner),
                               credentials);
  }

  // Shared per-RPC metrics lifecycle for the synchronous request helpers:
  // observe the latency histogram on success and failure and the response
  // size on success; count the error on failure, then rethrow. Call is the
  // RPC body; BytesOf maps the call result to its byte count.
  template<typename Call,typename BytesOf>
  static auto with_rpc_metrics(const bool metrics,
                               const Opcode opcode,
                               Call &&call,
                               BytesOf &&bytes_of)
    -> decltype(call())
  {
    const uint64_t start_ns = metrics ? metric_now_ns() : 0;
    const std::string *latency_name = metrics
      ? &metric_name_for_opcode("client.rpc.",opcode,".latency_ns")
      : nullptr;
    try
      {
        auto response = call();
        if(metrics)
          {
            metric_observe(*latency_name,metric_now_ns() - start_ns);
            metric_observe(metric_name_for_opcode("client.rpc.",opcode,".response_bytes"),
                           bytes_of(response));
          }
        return response;
      }
    catch(const std::exception &)
      {
        if(metrics)
          {
            metric_count(metric_name_for_opcode("client.rpc.",opcode,".errors"));
            metric_observe(*latency_name,metric_now_ns() - start_ns);
          }
        throw;
      }
  }

  RawByteBuffer request(const Opcode opcode,
                               std::vector<uint8_t> payload)
  {
    // with_rpc_metrics owns the enable check, the latency-name cache walk,
    // and the success/error observation pairs for this helper family.
    return with_rpc_metrics(
      metrics_enabled(),
      opcode,
      [&] {
        return request_async(opcode,std::move(payload)).wait();
      },
      [](const RawByteBuffer &response) { return response.size(); });
  }

  size_t request_into(const Opcode opcode,
                      std::vector<uint8_t> payload,
                      uint8_t *response_sink,
                      const size_t response_capacity)
  {
    return with_rpc_metrics(
      metrics_enabled(),
      opcode,
      [&] {
        return request_async(opcode,std::move(payload),response_sink,response_capacity,nullptr).wait_size();
      },
      [](const size_t response_size) { return response_size; });
  }

  RawByteBuffer request(const Opcode opcode,
                        std::vector<uint8_t> payload_prefix,
                        const uint8_t *payload_suffix_data,
                        const size_t payload_suffix_size,
                        const RequestCredentials &credentials,
                        std::shared_ptr<void> payload_suffix_owner = nullptr)
  {
    return with_rpc_metrics(
      metrics_enabled(),
      opcode,
      [&] {
        return request_async(opcode,
                             std::move(payload_prefix),
                             payload_suffix_data,
                             payload_suffix_size,
                             std::move(payload_suffix_owner),
                             credentials).wait();
      },
      [](const RawByteBuffer &response) { return response.size(); });
  }

  ConnectionPool _pool;
  const std::chrono::steady_clock::duration _metadata_cache_ttl;
  const bool _direct_read;
  const uint32_t _read_ahead_size;
  const size_t _read_prefetch_max_depth;
  const uint32_t _write_coalesce_size;
  const size_t _write_max_in_flight;
  const uint64_t _write_max_in_flight_bytes;
  const bool _buffered_append;
  // Detached buffered-append workers are counted only while running. Their
  // handle pins are released before this count drops; teardown waits for zero.
  std::mutex _buffered_append_workers_mutex;
  std::condition_variable _buffered_append_workers_cv;
  size_t _buffered_append_workers = 0;
  // EOF memoization trust window. 0 disables EOF memoization.
  const std::chrono::steady_clock::duration _eof_trust;
  // Concurrent blocking-lock waiters (flock retry loop and F_SETLKW retry
  // loop). Bounded so contended locks cannot starve the client's FUSE
  // worker pool.
  std::atomic<size_t> _blocking_lock_waiters{0};
  // Ignore flush-generated whole-file unlocks only while no POSIX lock
  // acquisition has ever taken place on this client. Intentionally one-way:
  // cleanup can belong to any process or open description on this mount.
  std::atomic<bool> _posix_lock_acquisition_attempted{false};
  // The metadata positive and negative caches share one generation atomic
  // (invalidating a path bumps it so in-flight inserts into either cache are
  // rejected as stale); the xattr-negative cache has its own.
  std::atomic<uint64_t> _metadata_cache_generation{0};
  std::atomic<uint64_t> _xattr_negative_cache_generation{0};
  MetadataCache _metadata_cache{_metadata_cache_generation,kClientMetadataCacheMaxEntries};
  MetadataNegativeCache _metadata_negative_cache{_metadata_cache_generation,
                                                 kClientMetadataNegativeCacheMaxEntries};
  XattrNegativeCache _xattr_negative_cache{_xattr_negative_cache_generation,
                                           kClientXattrNegativeCacheMaxEntries};
  std::mutex _open_handles_mutex;
  std::condition_variable _open_handles_cv;
  std::unordered_set<RemoteHandle *> _open_handles;
  mutable std::mutex _read_cache_mutations_mutex;
  std::condition_variable _read_cache_mutations_cv;
  // Bumped (under _read_cache_mutations_mutex) whenever a writer leaves data
  // in its no-drain window or a handle clears its gate bit, so gate waiters
  // re-run settle_deferred_writes.
  uint64_t _write_deferred_generation = 0;
  std::atomic<size_t> _read_cache_mutations_pending{0};
  // Open write epochs by scope; guarded by _read_cache_mutations_mutex.
  // Epochs on handles whose backend identity is unknown are mount-wide.
  size_t _read_cache_mutations_unkeyed = 0;
  std::unordered_map<InodeKey,size_t,InodeKeyHash> _read_cache_mutations_by_inode;
  std::atomic<uint64_t> _next_request_id{1};
};

RemoteFilesystem *g_fs = nullptr;
uint64_t g_attr_timeout = 0;
uint64_t g_entry_timeout = 0;
bool g_readdir_cache = true;
bool g_keep_cache = false;
bool g_direct_read = false;
bool g_direct_read_explicit = false;
bool g_direct_read_disabled_for_mmap = false;
bool g_direct_write = false;
// Set in fuse_init when the kernel would leave page-cached readers stale
// after a direct write (see the DIRECT_IO_ALLOW_MMAP block there). Unless
// --fast-write-only explicitly accepts that risk, write-only handles then
// use the page cache too.
bool g_direct_write_disabled_for_coherence = false;
// --fast-write-only: keep direct write-only handles even when that mixes
// data paths on such a kernel.
bool g_fast_write_only = false;
bool g_kernel_writeback_cache = false;
// Set only after the kernel accepts FUSE_CAP_WRITEBACK_CACHE in fuse_init.
bool g_kernel_writeback_cache_active = false;
uint32_t g_fuse_max_pages = kFuseMaxPages;

// Kernel readdir-cache freshness window. FOPEN_CACHE_DIR alone never hits:
// the kernel keeps the cached listing in the directory's page cache and drops
// it on every open without FOPEN_KEEP_CACHE. The kernel's own revalidation is
// an mtime compare, which misses remote changes landing in the same timestamp
// tick as the change that produced the cached listing (the listing then stays
// stale until the directory changes again). So keep_cache is granted only
// while the listing is younger than the attr timeout, measured from the start
// of the fill (the moment before the RPC that read it), keyed by kernel node
// id. Once the window lapses the open drops the cache, the kernel refills at
// offset 0, and the fill restarts the window: staleness is bounded by
// --attr-timeout like attr/entry caching, regardless of mtime granularity.
// A later fill inside the window (a continuation of a cached prefix at a
// nonzero offset, a rewind, or a refill after a local change) keeps the
// older stamp: the cache may still hold entries from that earlier fill.
// READDIRPLUS fills are not recorded, so they never earn keep_cache.
class DirListingFreshness
{
public:
  void filled(const uint64_t nodeid, const std::chrono::steady_clock::time_point started)
  {
    const auto window = std::chrono::seconds(g_attr_timeout);
    std::lock_guard<std::mutex> lock(_mutex);
    if(_filled.size() >= kSweepThreshold)
      _sweep_locked(started);
    const auto [it,inserted] = _filled.try_emplace(nodeid,started);
    if(!inserted && (started - it->second >= window))
      it->second = started;
  }

  bool fresh(const uint64_t nodeid)
  {
    if(g_attr_timeout == 0)
      return false;
    const auto now = std::chrono::steady_clock::now();
    std::lock_guard<std::mutex> lock(_mutex);
    const auto it = _filled.find(nodeid);
    if(it == _filled.end())
      return false;
    if(now - it->second < std::chrono::seconds(g_attr_timeout))
      return true;
    _filled.erase(it);
    return false;
  }

private:
  static constexpr size_t kSweepThreshold = 4096;

  void _sweep_locked(const std::chrono::steady_clock::time_point now)
  {
    const auto window = std::chrono::seconds(g_attr_timeout);
    for(auto it = _filled.begin(); it != _filled.end();)
      it = (now - it->second >= window) ? _filled.erase(it) : std::next(it);
  }

  std::mutex _mutex;
  std::unordered_map<uint64_t,std::chrono::steady_clock::time_point> _filled;
};

DirListingFreshness g_dir_listing_freshness;

void
fill_timeouts(fuse_timeouts_t *timeouts)
{
  if(timeouts == nullptr)
    return;

  timeouts->entry = g_entry_timeout;
  timeouts->attr = g_attr_timeout;
}

bool
file_open_allows_read(const int flags)
{
  return (flags & O_ACCMODE) != O_WRONLY;
}

void
configure_file_info_cache_flags(fuse_file_info_t *ffi)
{
  // Write-only direct-IO sidesteps the kernel writeback cache so that with
  // many concurrent writers we don't collapse against the per-mount BDI
  // writeback worker (kernel-side serialization). The kernel forwards each
  // write() in parallel; FOPEN_PARALLEL_DIRECT_WRITES tells it to take a
  // shared inode lock so multiple writes to the same fd run concurrently.
  // Reads keep their writeback / page-cache semantics. Our client coalesces
  // small writes up to the configured write-coalesce size (1 MiB by default)
  // before the network so we don't pay for extra round-trips. Kernels that
  // do not invalidate cached pages on direct writes keep write-only handles
  // on that same page cache unless --fast-write-only explicitly accepts
  // stale readers (see fuse_init_cb).
  // Write-through opens can preserve cached O_APPEND writes without losing
  // remote EOF atomicity: every write callback is already synchronous. Once
  // kernel writeback is active, however, independent mounts could otherwise
  // choose the same local EOF. Force every writable append handle (including
  // O_RDWR) through direct I/O so ordinary appends retain server-side EOF
  // selection. The rare foreign-handle writepage case uses the explicit
  // positional-writeback protocol instead.
  const bool write_only = file_open_is_write_only(ffi->flags);
  const bool writable_append = ((ffi->flags & O_APPEND) != 0) &&
    ((ffi->flags & O_ACCMODE) != O_RDONLY);
  if(g_kernel_writeback_cache_active && writable_append)
    {
      ffi->direct_io = 1;
      ffi->parallel_direct_writes = 1;
      metric_count("client.fuse.direct_append_writeback_handles");
      return;
    }
  if(g_direct_write && !g_direct_write_disabled_for_coherence && write_only)
    {
      ffi->direct_io = 1;
      ffi->parallel_direct_writes = 1;
      metric_count("client.fuse.direct_write_handles");
      return;
    }

  if(g_direct_read && file_open_allows_read(ffi->flags))
    {
      // This flag controls the kernel's FOPEN_DIRECT_IO decision, not the
      // independently configured client-side direct RPC receive path. When
      // an old kernel lacks mmap-capable direct I/O, the default falls back
      // to kernel-buffered reads without reducing server RPC throughput.
      if(!g_direct_read_disabled_for_mmap)
        {
          ffi->direct_io = 1;
          metric_count("client.fuse.direct_io_handles");
        }
      else if(g_keep_cache)
        ffi->keep_cache = 1;
    }
  else if(g_keep_cache)
    ffi->keep_cache = 1;
}

void
configure_cli(CLI::App *app,
              ClientConfig *config,
              std::string *server_endpoint)
{
  app->description("Mount a vbaurfs export through FUSE");
  app->option_defaults()->always_capture_default();
  app->config_formatter(std::make_shared<CLI::ConfigINI>());
  app->set_config("--config",
                  "",
                  "Read client options from an INI/TOML config file")
    ->type_name("PATH")
    ->envname("VBAURFS_CLIENT_CONFIG");

  app->add_option("--server",
                  *server_endpoint,
                  "Remote server endpoint")
    ->required()
    ->type_name("HOST:PORT")
    ->envname("VBAURFS_CLIENT_SERVER");
  app->add_option("--auth-token",
                  config->auth_token,
                  "Shared secret sent immediately after TCP connect (visible in process args; prefer --auth-token-file)")
    ->type_name("TOKEN")
    ->envname("VBAURFS_CLIENT_AUTH_TOKEN");
  app->add_option("--auth-token-file",
                  config->auth_token_file,
                  "Read the shared secret from a regular file readable only by its owner")
    ->type_name("PATH")
    ->envname("VBAURFS_CLIENT_AUTH_TOKEN_FILE");
  app->add_option("--mount",
                  config->mountpoint,
                  "Local mountpoint; required unless --benchmark is set")
    ->type_name("PATH")
    ->check(CLI::ExistingDirectory)
    ->envname("VBAURFS_CLIENT_MOUNT");
  app->add_flag("--read-only{true},!--read-write{false}",
                config->mount_read_only,
                "Mount the filesystem read-only: the kernel refuses every "
                "mutating syscall locally with EROFS and never sends "
                "mutating requests (the server's --read-only is the "
                "enforcing boundary; docs/posix.md P-15)")
    ->envname("VBAURFS_CLIENT_READ_ONLY");
  app->add_option("--min-connections",
                  config->min_connections,
                  "Minimum warm TCP connections")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_MIN_CONNECTIONS");
  app->add_option("--max-connections",
                  config->max_connections,
                  "Maximum TCP connections")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_MAX_CONNECTIONS");
  app->add_option("--idle-connection-timeout",
                  config->idle_connection_timeout,
                  "Seconds an idle extra TCP connection can remain open above the minimum; 0 disables idle pruning")
    ->type_name("SECONDS")
    ->envname("VBAURFS_CLIENT_IDLE_CONNECTION_TIMEOUT");
  app->add_option("--request-deadline-ms",
                  config->request_deadline_ms,
                  "Fail a steady-state RPC with EIO after this many milliseconds without a response; 0 waits indefinitely (trusted-server default)")
    ->type_name("MS")
    ->envname("VBAURFS_CLIENT_REQUEST_DEADLINE_MS");
  app->add_option("--io-timeout-ms",
                  config->io_timeout_ms,
                  "Tear the connection down (EIO) when a socket send/recv stalls this long while any request is outstanding (mid read or blocked send); only a fully idle header wait retries; also bounds response latency; 0 disables (trusted-server default)")
    ->type_name("MS")
    ->envname("VBAURFS_CLIENT_IO_TIMEOUT_MS");
  app->add_option("--tcp-send-buffer",
                  config->tcp_send_buffer_size,
                  "TCP SO_SNDBUF bytes for each socket; 0 leaves the OS default/autotuning")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_TCP_SEND_BUFFER");
  app->add_option("--tcp-recv-buffer",
                  config->tcp_recv_buffer_size,
                  "TCP SO_RCVBUF bytes for each socket; 0 leaves the OS default/autotuning")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_TCP_RECV_BUFFER");
  app->add_option("--attr-timeout",
                  config->attr_timeout,
                  "Seconds the kernel may cache file attributes")
    ->type_name("SECONDS")
    ->envname("VBAURFS_CLIENT_ATTR_TIMEOUT");
  app->add_option("--eof-trust-timeout",
                  config->eof_trust_timeout,
                  "Seconds a short server read (EOF) may be remembered so later reads past the old end are answered locally without an RPC; defaults to the --attr-timeout value unless set explicitly; 0 disables")
    ->type_name("SECONDS")
    ->envname("VBAURFS_CLIENT_EOF_TRUST_TIMEOUT")
    // Keep the unset sentinel out of --dump-config output and INI reads.
    ->default_str("");
  app->add_option("--entry-timeout",
                  config->entry_timeout,
                  "Seconds the kernel may cache directory entries")
    ->type_name("SECONDS")
    ->envname("VBAURFS_CLIENT_ENTRY_TIMEOUT");
  app->add_option("--readdir-cache",
                  config->readdir_cache,
                  "Allow the kernel to cache entries returned by readdir")
    ->type_name("BOOL")
    ->envname("VBAURFS_CLIENT_READDIR_CACHE");
  app->add_option("--metadata-cache-timeout",
                  config->metadata_cache_timeout,
                  "Seconds to keep vbaurfs client-side metadata cache entries after a kernel FUSE cache miss; 0 disables")
    ->type_name("SECONDS")
    ->envname("VBAURFS_CLIENT_METADATA_CACHE_TIMEOUT");
  app->add_option("--read-ahead-size",
                  config->read_ahead_size,
                  "Bytes per sequential read-ahead RPC; 0 sizes refills to the callback (512 KiB to 1 MiB)")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_READ_AHEAD_SIZE");
  app->add_option("--read-prefetch-depth",
                  config->read_prefetch_max_depth,
                  "Maximum asynchronous buffered read-ahead RPCs per file handle; 0 disables prefetch")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_READ_PREFETCH_DEPTH");
  app->add_option("--write-coalesce-size",
                  config->write_coalesce_size,
                  "Maximum bytes coalesced into one write RPC")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_WRITE_COALESCE_SIZE");
  app->add_option("--write-max-in-flight",
                  config->write_max_in_flight,
                  "Maximum asynchronous write RPCs per file handle")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_WRITE_MAX_IN_FLIGHT");
  app->add_option("--write-max-in-flight-bytes",
                  config->write_max_in_flight_bytes,
                  "Per-handle byte budget for outstanding positioned writes; "
                  "0 uses only the request-count limit; one request always fits")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_WRITE_MAX_IN_FLIGHT_BYTES");
  const bool buffered_append_default = config->buffered_append;
  app->add_flag("--buffered-append{true},!--no-buffered-append{false}",
                config->buffered_append,
                "Accept ordinary O_APPEND callbacks up to 256 KiB locally "
                "(default off). Same-credential whole callbacks form one "
                "BEGIN|END server-EOF flight per active handle: at most one "
                "256 KiB staging group plus one 256 KiB flight, 16 detached "
                "workers (8 MiB asynchronous staging/flight payloads; "
                "synchronous fallback writers and transport buffers are "
                "additional). Excess handles and thread-start failure "
                "deliver synchronously. Oversize, O_SYNC, O_DSYNC, and "
                "O_DIRECT appends stay strict; kernel writepage callbacks "
                "are positional writes and never enter this path. Ordering "
                "is per handle (server arrival order across handles); "
                "flush, fsync, release, and syncfs drain and report, and "
                "client-side read gating waits for pending groups. A failed "
                "delivery permanently rejects further buffered appends on "
                "that handle and refuses to reopen its remote handle.")
    ->default_val(buffered_append_default)
    ->envname("VBAURFS_CLIENT_BUFFERED_APPEND");
  app->add_option("--fuse-max-pages",
                  config->fuse_max_pages,
                  "FUSE max_pages request size")
    ->type_name("PAGES")
    ->envname("VBAURFS_CLIENT_FUSE_MAX_PAGES");
  app->add_option("--fuse-max-background",
                  config->fuse_max_background,
                  "Kernel FUSE max_background requests; 0 keeps libfuse default")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_FUSE_MAX_BACKGROUND");
  app->add_option("--fuse-congestion-threshold",
                  config->fuse_congestion_threshold,
                  "Kernel FUSE congestion threshold; 0 keeps libfuse default")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_FUSE_CONGESTION_THRESHOLD");
  app->add_option("--fuse-read-threads",
                  config->fuse_read_threads,
                  "FUSE reader thread count; 0 keeps libfuse default")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_FUSE_READ_THREADS");
  app->add_option("--fuse-read-spin-us",
                  config->fuse_read_spin_us,
                  "Microseconds a FUSE reader polls for the next request before "
                  "sleeping, so synchronous request streams stay on a hot "
                  "thread; 0 disables")
    ->type_name("US")
    ->envname("VBAURFS_CLIENT_FUSE_READ_SPIN_US");
  app->add_option("--fuse-process-threads",
                  config->fuse_process_threads,
                  "FUSE worker thread count; -1 keeps libfuse default")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_FUSE_PROCESS_THREADS");
  app->add_option("--fuse-process-thread-queue-depth",
                  config->fuse_process_thread_queue_depth,
                  "FUSE worker queue depth per process thread")
    ->type_name("N")
    ->envname("VBAURFS_CLIENT_FUSE_PROCESS_THREAD_QUEUE_DEPTH");
  app->add_option("--benchmark",
                  config->benchmark_mode,
                  "Run a synthetic vbaurfs RPC benchmark instead of mounting; mode is upload or download")
    ->type_name("MODE")
    ->envname("VBAURFS_CLIENT_BENCHMARK");
  app->add_option("--benchmark-mib",
                  config->benchmark_mib,
                  "MiB to transfer in synthetic benchmark mode")
    ->type_name("MIB")
    ->envname("VBAURFS_CLIENT_BENCHMARK_MIB");
  app->add_option("--benchmark-chunk",
                  config->benchmark_chunk,
                  "Bytes per synthetic benchmark RPC")
    ->type_name("BYTES")
    ->envname("VBAURFS_CLIENT_BENCHMARK_CHUNK");
  app->add_flag("--keep-cache,!--no-keep-cache",
                config->keep_cache,
                "Keep regular-file data cached across close/open on trusted single-writer mounts")
    ->envname("VBAURFS_CLIENT_KEEP_CACHE");
  const bool direct_read_default = config->direct_read;
  app->add_flag("--direct-read{true},!--no-direct-read{false}",
                config->direct_read,
                "Receive file read replies directly into the FUSE read buffer, bypassing client read-ahead/cache copies (default on; use --no-direct-read to restore the client read-ahead/cache copy path)")
    ->default_val(direct_read_default)
    ->envname("VBAURFS_CLIENT_DIRECT_READ");
  const bool direct_write_default = config->direct_write;
  app->add_flag("--direct-write{true},!--no-direct-write{false}",
                config->direct_write,
                "Open write-only file handles in direct-IO mode with parallel "
                "writes (default on; bypasses the kernel writeback cache so "
                "concurrent writers don't collapse against the per-mount BDI "
                "writeback worker). Read-capable handles keep the writeback "
                "cache. Kernels without DIRECT_IO_ALLOW_MMAP (before Linux "
                "6.6) do not invalidate cached pages on direct writes, so "
                "there write-only opens use the page cache too by default, "
                "keeping cached readers and writers coherent and mmap "
                "available; --fast-write-only explicitly overrides that "
                "conservative choice and accepts stale cached readers. Use "
                "--no-direct-write to restore single-stream kernel-side "
                "write merging at the cost of high-concurrency scalability. "
                "Negotiated writeback always keeps writable O_APPEND handles "
                "in direct mode for cross-mount EOF safety.")
    ->default_val(direct_write_default)
    ->envname("VBAURFS_CLIENT_DIRECT_WRITE");
  const bool fast_write_only_default = config->fast_write_only;
  app->add_flag("--fast-write-only{true},!--no-fast-write-only{false}",
                config->fast_write_only,
                "On kernels without DIRECT_IO_ALLOW_MMAP (before Linux 6.6), "
                "make every write-only handle direct, even one opened while "
                "a page-cached reader of the same file is open (default "
                "off). Without this flag, write-only handles on these "
                "kernels use the page cache. With this flag a reader that "
                "already has the file open and cached can read stale or "
                "zero bytes after a write until it reopens. No effect with "
                "--no-direct-write or on kernels with the capability.")
    ->default_val(fast_write_only_default)
    ->envname("VBAURFS_CLIENT_FAST_WRITE_ONLY");
  const bool kernel_writeback_cache_default = config->kernel_writeback_cache;
  app->add_flag("--kernel-writeback-cache{true},!--no-kernel-writeback-cache{false}",
                config->kernel_writeback_cache,
                "Request FUSE writeback cache support from the kernel "
                "(performance tradeoff; default off). Writable O_APPEND "
                "handles use direct I/O for server-side EOF placement, but "
                "concurrent cross-mount appenders can retain different "
                "mount-local st_size values; zero attr timeouts and syncfs "
                "do not resolve that kernel-local metadata state. Without "
                "DIRECT_IO_ALLOW_MMAP, use a separate O_RDWR mmap handle.")
    ->default_val(kernel_writeback_cache_default)
    ->envname("VBAURFS_CLIENT_KERNEL_WRITEBACK_CACHE");
  const bool clone_fd_default = config->clone_fd;
  app->add_flag("--clone-fd{true},!--no-clone-fd{false}",
                config->clone_fd,
                "Clone the /dev/fuse fd per read thread (FUSE_DEV_IOC_CLONE) "
                "so each FUSE reader gets its own kernel processing queue, "
                "removing the per-connection lock contention that caps "
                "multi-threaded reads (default on). The number of /dev/fuse "
                "fds tracks --fuse-read-threads; inert at 1 "
                "read thread. Falls back to the shared fd on kernels without "
                "the ioctl. Use --no-clone-fd to force the single shared fd.")
    ->default_val(clone_fd_default)
    ->envname("VBAURFS_CLIENT_CLONE_FD");

  // Accepted for backward compatibility: the client now always runs in the
  // foreground (daemon mode is unsupported), so --foreground / --no-foreground
  // and VBAURFS_CLIENT_FOREGROUND are parsed as no-ops rather than rejected as
  // unknown options. Existing launch scripts and the README examples keep
  // working on upgrade.
  app->add_flag("--foreground{true},!--no-foreground{false}",
                config->foreground,
                "Run in the foreground (default; the only supported mode). "
                "Accepted as a no-op for backward compatibility: daemon mode "
                "is unsupported because the connection pool's sender/reader "
                "threads cannot survive libfuse's daemonize fork.")
    ->envname("VBAURFS_CLIENT_FOREGROUND");
}

bool
maybe_dump_config(const CLI::App &app, const bool dump_config)
{
  if(!dump_config)
    return false;

  const std::string rendered = redact_config_auth_token(app.config_to_str(true,false));
  std::fwrite(rendered.data(),1,rendered.size(),stdout);
  return true;
}

void
validate_client_config(const ClientConfig &config)
{
  if(config.tcp_send_buffer_size < 0)
    throw std::invalid_argument("--tcp-send-buffer must be >= 0");
  if(config.tcp_recv_buffer_size < 0)
    throw std::invalid_argument("--tcp-recv-buffer must be >= 0");
  if(config.read_ahead_size > kMaxReadRequestSize)
    throw std::invalid_argument("--read-ahead-size must be in the range 0.." +
                                std::to_string(kMaxReadRequestSize));
  if(config.read_prefetch_max_depth > kClientReadPrefetchMaxDepthLimit)
    throw std::invalid_argument("--read-prefetch-depth must be <= " +
                                std::to_string(kClientReadPrefetchMaxDepthLimit));
  if(config.write_coalesce_size == 0 || config.write_coalesce_size > kMaxWriteSize)
    throw std::invalid_argument("--write-coalesce-size must be in the range 1.." +
                                std::to_string(kMaxWriteSize));
  if(config.write_max_in_flight == 0 ||
     config.write_max_in_flight > kClientWriteMaxInFlightLimit)
    throw std::invalid_argument("--write-max-in-flight must be in the range 1.." +
                                std::to_string(kClientWriteMaxInFlightLimit));
  if(config.fuse_max_pages == 0)
    throw std::invalid_argument("--fuse-max-pages must be > 0");
  {
    const uint64_t max_request_bytes = vbaurfs::fuse_max_read_bytes(config.fuse_max_pages);
    if(max_request_bytes > vbaurfs::kMaxWriteSize)
      throw std::invalid_argument(
        "--fuse-max-pages * page_size must not exceed kMaxWriteSize");
  }
  if(config.fuse_max_background < 0)
    throw std::invalid_argument("--fuse-max-background must be >= 0");
  if(config.fuse_congestion_threshold < 0)
    throw std::invalid_argument("--fuse-congestion-threshold must be >= 0");
  if(config.fuse_read_threads < 0)
    throw std::invalid_argument("--fuse-read-threads must be >= 0");
  if(config.fuse_process_threads < -1)
    throw std::invalid_argument("--fuse-process-threads must be >= -1");
  if(config.fuse_process_thread_queue_depth <= 0)
    throw std::invalid_argument("--fuse-process-thread-queue-depth must be > 0");
  if(config.fuse_read_spin_us > 1000000)
    throw std::invalid_argument("--fuse-read-spin-us must be <= 1000000");
  // The unset sentinel (follows --attr-timeout) bypasses the range check;
  // any explicit value must fit a steady_clock::duration (nanoseconds)
  // without overflowing std::chrono::seconds -> steady duration conversion.
  const uint64_t kMaxEofTrustTimeoutSeconds =
    static_cast<uint64_t>(
      std::chrono::steady_clock::duration::max().count()) /
    1000000000ULL;
  if(config.eof_trust_timeout != ClientConfig::kEofTrustTimeoutUnset &&
     config.eof_trust_timeout > kMaxEofTrustTimeoutSeconds)
    throw std::invalid_argument(
      "--eof-trust-timeout must be <= " +
      std::to_string(kMaxEofTrustTimeoutSeconds));
}

// Wrap the shared FUSE-callback boilerplate: time the op, run the body, and
// map exceptions to negative errnos. The lambda body creates its own
// RequestCredentialsScope where the op needs request credentials.
// Settle (default) first retires other handles' no-drain write windows so
// the op observes every write() that already returned; write_cb opts out
// (settling would drain the writer's own window on every call).
template<bool Settle = true,typename F>
static auto
fuse_guard(const char *metric_name, F &&fn) -> decltype(fn())
{
  MetricTimer timer(metric_name);
  try
    {
      if constexpr (Settle)
        {
          if(g_fs != nullptr)
            g_fs->settle_pending_writes();
        }
      return fn();
    }
  catch(const RpcError &error)
    {
      // CT-004 / PR-009: shared mapping in RpcError (see common.hpp).
      return error.fuse_status_from_errnum(error.errnum());
    }
  catch(const std::bad_alloc &)
    {
      return -ENOMEM;
    }
  catch(const std::exception &)
    {
      return -EIO;
    }
}

// fd-based variant: resolves the RemoteHandle from the file-info fh and
// rejects a null handle with -EBADF before running the body. Settling is
// scoped to the handle's inode: a handle-based op observes only that file.
// SettleSelf=false leaves the handle's own window to the body.
template<bool Settle = true,bool SettleSelf = true,typename F>
static auto
fuse_guard_fh(const char *metric_name, const uint64_t fh, F &&fn)
  -> decltype(fn(std::declval<RemoteHandle *>()))
{
  using Result = decltype(fn(std::declval<RemoteHandle *>()));
  return fuse_guard<false>(metric_name,[&]() -> Result {
    auto *handle = reinterpret_cast<RemoteHandle *>(fh);
    if(handle == nullptr)
      return Result(-EBADF);
    if constexpr (Settle)
      g_fs->settle_pending_writes(handle,SettleSelf);
    return fn(handle);
  });
}

int
fuse_getattr_cb(const fuse_req_ctx_t *ctx,
                const char *path,
                struct stat *st,
                fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.getattr.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    fill_timeouts(timeouts);
    *st = g_fs->getattr(path);
    return 0;
  });
}

ssize_t
fuse_readlink_cb(const fuse_req_ctx_t *ctx,
                 const char *path,
                 char *buf,
                 const size_t size)
{
  return fuse_guard("client.fuse.readlink.latency_ns",[&]() -> ssize_t {
    RequestCredentialsScope request_credentials(ctx);
    const std::string target = g_fs->readlink(path);
    if(size == 0)
      return 0;

    const size_t copy = std::min(size - 1,target.size());
    std::memcpy(buf,target.data(),copy);
    buf[copy] = '\0';
    return static_cast<ssize_t>(copy);
  });
}

// Register a RemoteHandle and open its remote fh as one step: a failed
// remote open unregisters the handle again so _open_handles never holds a
// freed pointer. Returns the handle pointer as the fuse_file_info fh value.
template<typename OpenFn>
static uint64_t
register_and_open_handle(std::unique_ptr<RemoteHandle> handle, OpenFn &&open_fn)
{
  g_fs->register_handle(handle.get());
  try
    {
      handle->remote_fh = open_fn();
      handle->remote_fh_open = true;
      handle->had_remote_fh = true;
      // The open path seeded the backend identity (lib-armed, Create reply,
      // verified fstat); publish it as the handle's gate scope before the
      // kernel learns the fh, so every read/write on it is keyed.
      RemoteFilesystem::publish_gate_identity(handle.get());
    }
  catch(...)
    {
      g_fs->unregister_handle(handle.get());
      throw;
    }
  return reinterpret_cast<uint64_t>(handle.release());
}

// Shared teardown for release/releasedir: own the handle so it is freed on
// every path (success or throw), drop it from the registry, and run the
// final release (drains pending writes).
static void
release_and_unregister_handle(const fuse_req_ctx_t *ctx,RemoteHandle *handle)
{
  std::unique_ptr<RemoteHandle> owner(handle);
  RequestCredentialsScope request_credentials(ctx);
  g_fs->unregister_handle(handle);
  g_fs->release_fh(handle);
}

int
fuse_open_cb(const fuse_req_ctx_t *ctx,
             const char *path,
             fuse_file_info_t *ffi)
{
  return fuse_guard("client.fuse.open.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    auto handle = std::make_unique<RemoteHandle>(path,ffi->flags,ctx->nodeid);
    RemoteHandle *const prefetch_handle = handle.get();
    const bool ordinary_read_only =
      ((ffi->flags & O_ACCMODE) == O_RDONLY) &&
      ((ffi->flags & (O_DIRECT | O_TRUNC | O_APPEND | O_PATH)) == 0);
    if(ffi->expected_identity_valid != 0)
      {
        // The lib armed this regular node's fgetattr-grade identity under
        // f.lock before ops.open. Seed the handle from it — scalar copies,
        // no RPC — so every later stale-fh reopen validates by-fh.
        handle->reopen_identity_dev = ffi->expected_dev;
        handle->reopen_identity_ino = ffi->expected_ino;
        handle->reopen_identity_known = true;
      }
    const bool verify_shared = (ffi->verify_shared_identity != 0);
    ffi->fh = register_and_open_handle(
      std::move(handle),
      [&]() {
        return ordinary_read_only
          ? g_fs->open_read_fh(path,ffi->flags,prefetch_handle,verify_shared)
          : g_fs->open(path,ffi->flags,prefetch_handle,verify_shared);
      });
    configure_file_info_cache_flags(ffi);
    return 0;
  });
}

int
fuse_release_cb(const fuse_req_ctx_t *ctx, const fuse_file_info_t *ffi)
{
  return fuse_guard_fh<false>("client.fuse.release.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    release_and_unregister_handle(ctx,handle);
    return 0;
  });
}

int
fuse_flush_cb(const fuse_req_ctx_t *ctx, const fuse_file_info_t *ffi)
{
  return fuse_guard_fh<false>("client.fuse.flush.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->flush_fh(handle);
    return 0;
  });
}

int
fuse_fsync_cb(const fuse_req_ctx_t *ctx, const uint64_t fh, const int datasync)
{
  // fsync drains its own window (possibly folding the last buffer and the
  // sync into one RPC), so the pre-op settle skips it.
  return fuse_guard_fh<true,false>("client.fuse.fsync.latency_ns",fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->fsync_fh(handle,datasync != 0);
    return 0;
  });
}

int
fuse_opendir_cb(const fuse_req_ctx_t *ctx,
                const char *path,
                fuse_file_info_t *ffi)
{
  return fuse_guard("client.fuse.opendir.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    ffi->fh = register_and_open_handle(std::make_unique<RemoteHandle>(path,O_RDONLY | O_DIRECTORY,ctx->nodeid),
                                       [&]() { return g_fs->open(path,O_RDONLY | O_DIRECTORY); });
    if(g_readdir_cache)
      {
        ffi->cache_readdir = 1;
        if(g_dir_listing_freshness.fresh(ctx->nodeid))
          ffi->keep_cache = 1;
      }
    return 0;
  });
}

int
fuse_releasedir_cb(const fuse_req_ctx_t *ctx, const fuse_file_info_t *ffi)
{
  return fuse_guard_fh<false>("client.fuse.releasedir.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    release_and_unregister_handle(ctx,handle);
    return 0;
  });
}

int
fuse_fsyncdir_cb(const fuse_req_ctx_t *ctx,
                 const fuse_file_info_t *ffi,
                 const int datasync)
{
  return fuse_guard_fh("client.fuse.fsyncdir.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->fsync_fh(handle,datasync != 0);
    return 0;
  });
}

int
fuse_readdir_cb(const fuse_req_ctx_t *ctx,
                const fuse_file_info_t *ffi,
                fuse_dirents_t *buf)
{
  return fuse_guard_fh("client.fuse.readdir.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    // libfuse supplies a fresh buffer, including on format downshifts under
    // READDIR_PLUS_AUTO. See DirListingFreshness.
    const auto started = std::chrono::steady_clock::now();
    g_fs->readdir_fh(handle,buf);
    if(g_readdir_cache && (g_attr_timeout != 0))
      g_dir_listing_freshness.filled(ctx->nodeid,started);
    return 0;
  });
}

int
fuse_readdir_plus_cb(const fuse_req_ctx_t *ctx,
                     const fuse_file_info_t *ffi,
                     fuse_dirents_t *buf)
{
  return fuse_guard_fh("client.fuse.readdir_plus.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    // Default-initialised: fuse_timeouts_t has only two fields (entry,
    // attr), and fill_timeouts() unconditionally writes both before
    // readdirplus_fh reads them, so the value-init memset that `= {}`
    // would impose is dead work.
    fuse_timeouts_t timeouts;

    fill_timeouts(&timeouts);
    g_fs->readdirplus_fh(handle,buf,timeouts);
    return 0;
  });
}

int
fuse_read_cb(const fuse_req_ctx_t *ctx,
             const fuse_file_info_t *ffi,
             char *buf,
             const size_t size,
             const off_t off)
{
  metric_observe("client.fuse.read.requested_bytes",size);
  return fuse_guard_fh("client.fuse.read.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    const size_t got = g_fs->read_fh(handle,
                                     buf,
                                     static_cast<uint64_t>(off),
                                     static_cast<uint32_t>(size));
    metric_observe("client.fuse.read.returned_bytes",got);
    return static_cast<int>(got);
  });
}

int
fuse_statfs_cb(const fuse_req_ctx_t *ctx,
               const char *path,
               struct statvfs *st)
{
  return fuse_guard("client.fuse.statfs.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    *st = g_fs->statfs(path);
    return 0;
  });
}

void *
fuse_init_cb(fuse_conn_info_t *conn)
{
  if(conn == nullptr)
    return nullptr;

  // P-2 (docs/posix.md): POSIX record locks are forwarded via the
  // Lock/GetLock opcodes to the server, which enforces them with
  // F_OFD_SETLK/F_OFD_GETLK on the handle's fd - cross-client coherent.
  // Request FUSE_CAP_POSIX_LOCKS so the kernel sends FUSE_SETLK/GETLK
  // over the wire instead of handling them locally per-mount. The vendored
  // lowlevel layer sets want because ops.lock is non-NULL (the high-level
  // FLUSH path calls ops.lock unconditionally and expects the -ENOSYS
  // contract, which the forwarding callback honors).
  if(conn->capable & FUSE_CAP_POSIX_LOCKS)
    {
      conn->want |= FUSE_CAP_POSIX_LOCKS;
      metric_count("client.fuse.posix_locks_requested");
    }
  else
    metric_count("client.fuse.posix_locks_unsupported");

  // P-1 (docs/posix.md): kernel FOPEN_DIRECT_IO needs this cap for mmap
  // (FUSE 7.39+, upstream Linux 6.6). If it is absent, the DEFAULT keeps
  // the client's direct RPC receive path but uses kernel-buffered opens so
  // mmap and exec work. Explicit --direct-read deliberately preserves the
  // legacy direct-IO limitation.
  const bool direct_io_allow_mmap =
    ((conn->capable & FUSE_CAP_DIRECT_IO_ALLOW_MMAP) != 0);
  if(direct_io_allow_mmap)
    {
      conn->want |= FUSE_CAP_DIRECT_IO_ALLOW_MMAP;
      metric_count("client.fuse.direct_io_allow_mmap_requested");
    }
  else
    {
      metric_count("client.fuse.direct_io_allow_mmap_unsupported");
      if(g_direct_read && !g_direct_read_explicit)
        {
          g_direct_read_disabled_for_mmap = true;
          metric_count("client.fuse.direct_io_disabled_for_mmap");
        }
    }

  // Linux 6.6 added this cap together with dropping cached pages on every
  // FOPEN_DIRECT_IO write; older kernels never do. There, a direct write-only
  // handle beside a page-cached reader leaves that reader's pages stale (a
  // partial-page append reads back as zeros). By default write-only handles
  // therefore use the page cache too, keeping mmap available and readers and
  // writers coherent. Explicit --fast-write-only keeps every write-only
  // handle direct and accepts the documented stale-reader risk. This keys on
  // DIRECT_IO_ALLOW_MMAP because upstream added both in 6.6; a kernel
  // backporting only the mmap cap would re-enable mixing silently, which is
  // why the decision is exported as a metric.
  const bool readable_page_cache = !g_direct_read || g_direct_read_disabled_for_mmap;
  if(g_direct_write && readable_page_cache && !direct_io_allow_mmap)
    {
      if(g_fast_write_only)
        metric_count("client.fuse.direct_write_mixed_by_request");
      else
        {
          g_direct_write_disabled_for_coherence = true;
          metric_count("client.fuse.direct_write_disabled_for_coherence");
        }
    }

  if(conn->capable & FUSE_CAP_MAX_PAGES)
    {
      conn->want |= FUSE_CAP_MAX_PAGES;
      metric_observe("client.fuse.max_pages_requested",g_fuse_max_pages);
    }
  else
    metric_count("client.fuse.max_pages_unsupported");

  // Large requests avoid splitting buffered writes into per-page FUSE
  // callbacks. Existing RPC chunking and deferred error handling are unchanged.
  if(conn->capable & FUSE_CAP_BIG_WRITES)
    {
      conn->want |= FUSE_CAP_BIG_WRITES;
      metric_count("client.fuse.big_writes_requested");
    }
  else
    metric_count("client.fuse.big_writes_unsupported");

  if(g_kernel_writeback_cache)
    {
      if(conn->capable & FUSE_CAP_WRITEBACK_CACHE)
        {
          conn->want |= FUSE_CAP_WRITEBACK_CACHE;
          g_kernel_writeback_cache_active = true;
          metric_count("client.fuse.writeback_cache_requested");
        }
      else
        metric_count("client.fuse.writeback_cache_unsupported");
    }

  if(conn->capable & FUSE_CAP_PARALLEL_DIROPS)
    {
      conn->want |= FUSE_CAP_PARALLEL_DIROPS;
      metric_count("client.fuse.parallel_dirops_requested");
    }
  else
    metric_count("client.fuse.parallel_dirops_unsupported");

  // P-L3 (docs/posix.md): FUSE_CAP_POSIX_ACL deliberately NOT requested.
  // Negotiating it makes the kernel stop applying umask on create and
  // requires the fs to apply ctx->umask across create/mkdir/mknod plus
  // default-ACL inheritance semantics the server cannot honor (it is a
  // separate process with umask(0) and no ACL awareness). Without the
  // cap, system.posix_acl_* setxattr succeeds but getxattr returns
  // ENODATA and ACL-restricted files are judged by mode bits alone -
  // both documented in docs/posix.md as the known limitation.

  if(conn->capable & FUSE_CAP_ASYNC_READ)
    {
      conn->want |= FUSE_CAP_ASYNC_READ;
      metric_count("client.fuse.async_read_requested");
    }
  else
    metric_count("client.fuse.async_read_unsupported");

  // Without ASYNC_DIO the kernel sends a large direct-IO read()/write()
  // as max_write-sized FUSE requests one at a time, each waiting for the
  // previous reply. With it, all chunks of one syscall are submitted
  // together and the syscall still waits for every chunk (sync kiocb), so
  // application-visible semantics are unchanged.
  if(conn->capable & FUSE_CAP_ASYNC_DIO)
    {
      conn->want |= FUSE_CAP_ASYNC_DIO;
      metric_count("client.fuse.async_dio_requested");
    }
  else
    metric_count("client.fuse.async_dio_unsupported");

  // The server retains the initial mode in each HandleEntry and clears any
  // pre-existing setid bits before content mutation, in addition to its
  // existing unconditional create/chmod stripping. V2 therefore avoids the
  // otherwise unconditional pre-chmod GetAttr RPC without relying on the
  // legacy kernel privilege-removal path.
  if(conn->capable & FUSE_CAP_HANDLE_KILLPRIV_V2)
    {
      conn->want |= FUSE_CAP_HANDLE_KILLPRIV_V2;
      metric_count("client.fuse.handle_killpriv_v2_requested");
    }
  else
    metric_count("client.fuse.handle_killpriv_v2_unsupported");

  // PR-027 (review 2026-11-05): ops.readdir_plus is wired
  // (fuse_readdir_plus_cb) but the kernel never sent FUSE_READDIRPLUS
  // because this handshake never requested the capability, so the
  // fused opendir+readdir+getattr fast path was dead code. Prefer adaptive
  // mode when offered: the kernel can use a plain readdir for subsequent
  // name-only pages instead of making the server fstatat every entry. Keep
  // forced-plus as the fallback for older kernels without adaptive support.
  if(conn->capable & FUSE_CAP_READDIR_PLUS_AUTO)
    {
      conn->want |= FUSE_CAP_READDIR_PLUS | FUSE_CAP_READDIR_PLUS_AUTO;
      metric_count("client.fuse.readdir_plus_auto_requested");
    }
  else if(conn->capable & FUSE_CAP_READDIR_PLUS)
    {
      conn->want |= FUSE_CAP_READDIR_PLUS;
      metric_count("client.fuse.readdir_plus_requested");
    }
  else
    metric_count("client.fuse.readdir_plus_unsupported");

  return nullptr;
}

void
fuse_destroy_cb()
{
  metric_dump();
}

int
fuse_lock_cb(const fuse_req_ctx_t *ctx,
             const fuse_file_info_t *ffi,
             const int cmd,
             struct flock *fl)
{
  // POSIX record locks, forwarded to the server via the Lock/GetLock
  // opcodes (docs/posix.md P-2). The server maps them onto
  // F_OFD_SETLK/F_OFD_GETLK on the handle's open file description, so
  // conflicts are judged by the kernel on the server's local fs. Lock/unlock
  // requests wait for the server's reply. F_GETLK fills *fl with the reply.
  // F_SETLKW (blocking) is retried client-side on EAGAIN in
  // posix_lock_op (same backoff + waiter cap as the flock loop) so it
  // blocks until the lock is free, per POSIX; an interrupting signal
  // surfaces EINTR and waiter-cap overflow fails with ENOLCK.
  return fuse_guard_fh("client.fuse.lock.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->posix_lock_op(handle,
                               cmd,
                               fl,
                               ffi->lock_owner,
                               static_cast<uint32_t>(ctx->pid),
                               ctx->unique);
  });
}

int
fuse_bmap_cb(const fuse_req_ctx_t *,
             const char *,
             const size_t,
             uint64_t *)
{
  return -ENOSYS;
}

int
fuse_ioctl_cb(const fuse_req_ctx_t *,
              const fuse_file_info_t *,
              const unsigned long,
              void *,
              const unsigned int,
              void *,
              uint32_t *)
{
  return -ENOTTY;
}

int
fuse_poll_cb(const fuse_req_ctx_t *,
             const fuse_file_info_t *,
             fuse_pollhandle_t *,
             unsigned *reventsp)
{
  if(reventsp != nullptr)
    *reventsp = 0;
  return -ENOSYS;
}

int
fuse_flock_cb(const fuse_req_ctx_t *ctx,
              const fuse_file_info_t *ffi,
              const int op)
{
  return fuse_guard_fh("client.fuse.flock.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->flock_fh(handle,op,ctx->unique);
    return 0;
  });
}

int
fuse_fallocate_cb(const fuse_req_ctx_t *ctx,
                  const uint64_t fh,
                  const int mode,
                  const off_t offset,
                  const off_t length)
{
  return fuse_guard_fh("client.fuse.fallocate.latency_ns",fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->fallocate_fh(handle,mode,offset,length);
    return 0;
  });
}

ssize_t
fuse_copy_file_range_cb(const fuse_req_ctx_t *ctx,
                        const fuse_file_info_t *src_ffi,
                        const off_t src_off,
                        const fuse_file_info_t *dst_ffi,
                        const off_t dst_off,
                        const size_t size,
                        const unsigned int flags)
{
  metric_observe("client.fuse.copy_file_range.requested_bytes",size);
  return fuse_guard("client.fuse.copy_file_range.latency_ns",[&]() -> ssize_t {
    auto *src_handle = reinterpret_cast<RemoteHandle *>(src_ffi->fh);
    auto *dst_handle = reinterpret_cast<RemoteHandle *>(dst_ffi->fh);
    if((src_handle == nullptr) || (dst_handle == nullptr))
      return -EBADF;
    RequestCredentialsScope request_credentials(ctx);
    return static_cast<ssize_t>(g_fs->copy_file_range_fh(src_handle,
                                                         src_off,
                                                         dst_handle,
                                                         dst_off,
                                                         size,
                                                         flags));
  });
}

int
fuse_syncfs_cb(const fuse_req_ctx_t *ctx)
{
  return fuse_guard("client.fuse.syncfs.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->syncfs();
    return 0;
  });
}

int
fuse_statx_cb(const fuse_req_ctx_t *ctx,
              const char *path,
              const uint32_t flags,
              const uint32_t mask,
              struct fuse_statx *st,
              fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.statx.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    populate_fuse_statx(st,g_fs->statx(path,flags,mask));
    fill_timeouts(timeouts);
    return 0;
  });
}

int
fuse_statx_fh_cb(const fuse_req_ctx_t *ctx,
                 const uint64_t fh,
                 const uint32_t flags,
                 const uint32_t mask,
                 struct fuse_statx *st,
                 fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.statx_fh.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      populate_fuse_statx(st,g_fs->statx_fh(handle,flags,mask));
      fill_timeouts(timeouts);
      return 0;
    });
  });
}

int
fuse_setxattr_cb(const fuse_req_ctx_t *ctx,
                 const char *path,
                 const char *name,
                 const char *value,
                 const size_t size,
                 const int flags)
{
  metric_observe("client.fuse.setxattr.bytes",size);
  return fuse_guard("client.fuse.setxattr.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->setxattr(path,name,value,size,flags);
    return 0;
  });
}

// Kernel xattr size-negotiation contract shared by getxattr/listxattr:
// size==0 queries the required length, a short caller buffer is ERANGE,
// otherwise copy and return the data length.
static int
finish_xattr_reply(const RawByteBuffer &data,char *out,const size_t size)
{
  if(size == 0)
    return static_cast<int>(data.size());
  if(size < data.size())
    return -ERANGE;
  if(!data.empty())
    std::memcpy(out,data.data(),data.size());
  return static_cast<int>(data.size());
}

// The server refuses these namespaces before resolving the path, so answer
// locally, before the lib resolves a path: on a hardlinked node that
// resolution is a verification getattr. Kernel audit reads
// security.capability for every inode a path syscall touches (including
// each write that may strip privileges), and ls -l reads security.selinux
// per entry; each would otherwise cost a round trip that cannot succeed.
// ENODATA is getxattr(2)'s errno for an attribute the caller has no access
// to (the kernel already answers trusted.* that way for unprivileged
// callers), and it keeps ls -l from reporting an error for every entry.
//
// A locally answered xattr probe cannot observe file contents. Do not
// enter the shared settle path here: kernel audit probes this namespace
// around ordinary writes, so settling would drain every deferred write
// and serialize the writer's no-drain window.
bool
fuse_getxattr_local_cb(const char *name,int *res)
{
  if(!vbaurfs::xattr_namespace_restricted(name))
    return false;
  *res = fuse_guard<false>("client.fuse.getxattr.latency_ns",[&]() -> int {
    metric_count("client.xattr.restricted_local");
    return -ENODATA;
  });
  return true;
}

int
fuse_getxattr_cb(const fuse_req_ctx_t *ctx,
                 const char *path,
                 const char *name,
                 char *value,
                 const size_t size)
{
  return fuse_guard("client.fuse.getxattr.latency_ns",[&]() -> int {
    RequestCredentialsScope request_credentials(ctx);
    const auto data = g_fs->getxattr(path,name);
    return finish_xattr_reply(data,value,size);
  });
}

int
fuse_listxattr_cb(const fuse_req_ctx_t *ctx,
                  const char *path,
                  char *list,
                  const size_t size)
{
  return fuse_guard("client.fuse.listxattr.latency_ns",[&]() -> int {
    RequestCredentialsScope request_credentials(ctx);
    const auto data = g_fs->listxattr(path);
    return finish_xattr_reply(data,list,size);
  });
}

int
fuse_removexattr_cb(const fuse_req_ctx_t *ctx,
                    const char *path,
                    const char *name)
{
  return fuse_guard("client.fuse.removexattr.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->removexattr(path,name);
    return 0;
  });
}

int
fuse_mknod_cb(const fuse_req_ctx_t *ctx,
              const char *path,
              const mode_t mode,
              const dev_t rdev)
{
  return fuse_guard("client.fuse.mknod.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->mknod(path,mode,rdev);
    return 0;
  });
}

int
fuse_symlink_cb(const fuse_req_ctx_t *ctx,
                const char *target,
                const char *path,
                struct stat *st,
                fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.symlink.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    *st = g_fs->symlink(target,path);
    fill_timeouts(timeouts);
    return 0;
  });
}

int
fuse_link_cb(const fuse_req_ctx_t *ctx,
             const char *from,
             const char *to,
             struct stat *st,
             fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.link.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    *st = g_fs->link(from,to);
    fill_timeouts(timeouts);
    return 0;
  });
}

int
fuse_chmod_cb(const fuse_req_ctx_t *ctx,
              const char *path,
              const mode_t mode,
              struct stat *st,
              fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.chmod.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    *st = g_fs->chmod(path,mode);
    fill_timeouts(timeouts);
    return 0;
  });
}

int
fuse_fchmod_cb(const fuse_req_ctx_t *ctx,
               const uint64_t fh,
               const mode_t mode,
               struct stat *st,
               fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.fchmod.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      *st = g_fs->fchmod(handle,mode);
      fill_timeouts(timeouts);
      return 0;
    });
  });
}

int
fuse_chown_cb(const fuse_req_ctx_t *ctx,
              const char *path,
              const uid_t uid,
              const gid_t gid)
{
  return fuse_guard("client.fuse.chown.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->chown(path,uid,gid);
    return 0;
  });
}

int
fuse_fchown_cb(const fuse_req_ctx_t *ctx,
               const uint64_t fh,
               const uid_t uid,
               const gid_t gid)
{
  return fuse_guard("client.fuse.fchown.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      g_fs->fchown(handle,uid,gid);
      return 0;
    });
  });
}

int
fuse_utimens_cb(const fuse_req_ctx_t *ctx,
                const char *path,
                const struct timespec tv[2])
{
  return fuse_guard("client.fuse.utimens.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->utimens(path,copy_timespec_pair(tv));
    return 0;
  });
}

int
fuse_futimens_cb(const fuse_req_ctx_t *ctx,
                 const uint64_t fh,
                 const struct timespec tv[2])
{
  return fuse_guard("client.fuse.futimens.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      g_fs->futimens(handle,copy_timespec_pair(tv));
      return 0;
    });
  });
}

int
fuse_mkdir_cb(const fuse_req_ctx_t *ctx, const char *path, const mode_t mode)
{
  return fuse_guard("client.fuse.mkdir.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->mkdir(path,mode);
    return 0;
  });
}

int
fuse_unlink_cb(const fuse_req_ctx_t *ctx, const char *path)
{
  return fuse_guard("client.fuse.unlink.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->unlink(path);
    return 0;
  });
}

// The lib calls this after create/tmpfile consolidation is decided and
// before the reply, with the final kernel nodeid of the just-created handle.
// Closing the fh==0-before-first-op window: without it, a metadata op that
// resolves the unlinked node before any fh op would miss this handle.
int
fuse_rebind_nodeid_cb(const fuse_req_ctx_t *ctx,
                      const uint64_t fh,
                      const uint64_t nodeid)
{
  return fuse_guard("client.fuse.rebind_nodeid.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    if(fh == 0)
      return 0;
    g_fs->rebind_handle_nodeid(reinterpret_cast<RemoteHandle *>(fh),nodeid);
    return 0;
  });
}

int
fuse_rmdir_cb(const fuse_req_ctx_t *ctx, const char *path)
{
  return fuse_guard("client.fuse.rmdir.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->rmdir(path);
    return 0;
  });
}

int
fuse_rename_cb(const fuse_req_ctx_t *ctx, const char *from, const char *to)
{
  return fuse_guard("client.fuse.rename.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->rename(from,to);
    return 0;
  });
}

int
fuse_rename2_cb(const fuse_req_ctx_t *ctx,
                const char *from,
                const char *to,
                const int flags)
{
  return fuse_guard("client.fuse.rename2.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    // flags carries RENAME_NOREPLACE / RENAME_EXCHANGE verbatim from
    // the kernel. The server validates the mask and maps unsupported
    // combinations (RENAME_WHITEOUT and any unknown bits) to EINVAL;
    // no overlayfs whiteout semantics exist in this filesystem.
    g_fs->rename(from,to,static_cast<uint32_t>(flags));
    return 0;
  });
}

int
fuse_truncate_cb(const fuse_req_ctx_t *ctx, const char *path, const off_t size)
{
  return fuse_guard("client.fuse.truncate.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    g_fs->truncate(path,size);
    return 0;
  });
}

int
fuse_create_cb(const fuse_req_ctx_t *ctx,
               const char *path,
               const mode_t mode,
               fuse_file_info_t *ffi)
{
  return fuse_guard("client.fuse.create.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    auto handle = std::make_unique<RemoteHandle>(path,ffi->flags,ctx->nodeid);
    RemoteHandle *const create_handle = handle.get();
    ffi->fh = register_and_open_handle(
      std::move(handle),
      [&]() { return g_fs->create(path,mode,ffi->flags,create_handle); });
    configure_file_info_cache_flags(ffi);
    return 0;
  });
}

int
fuse_ftruncate_cb(const fuse_req_ctx_t *ctx, const uint64_t fh, const off_t size)
{
  return fuse_guard("client.fuse.ftruncate.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      g_fs->truncate_fh(handle,size,fh != 0);
      return 0;
    },RemoteFilesystem::WithMetadataHandlePreference::WriteCapable);
  });
}

int
fuse_fgetattr_cb(const fuse_req_ctx_t *ctx,
                 const uint64_t fh,
                 struct stat *st,
                 fuse_timeouts_t *timeouts)
{
  return fuse_guard("client.fuse.fgetattr.latency_ns",[&] {
    RequestCredentialsScope request_credentials(ctx);
    return g_fs->with_metadata_handle(fh,ctx->nodeid,[&](RemoteHandle *handle) {
      *st = g_fs->getattr_fh(handle,fh == 0);
      fill_timeouts(timeouts);
      return 0;
    });
  });
}

int
fuse_write_cb(const fuse_req_ctx_t *ctx,
              const fuse_file_info_t *ffi,
              const char *data,
              const size_t size,
              const off_t off)
{
  metric_observe("client.fuse.write.requested_bytes",size);
  return fuse_guard_fh<false>("client.fuse.write.latency_ns",ffi->fh,[&](RemoteHandle *handle) {
    RequestCredentialsScope request_credentials(ctx);
    const int wrote = g_fs->write_fh(handle,data,size,off,
                                     ffi->writepage != 0,ffi->flags);
    if(wrote > 0)
      metric_observe("client.fuse.write.accepted_bytes",static_cast<uint64_t>(wrote));
    return wrote;
  });
}
fuse_operations
build_fuse_ops()
{
  fuse_operations ops = {};

  ops.getattr = fuse_getattr_cb;
  ops.readlink = fuse_readlink_cb;
  ops.mknod = fuse_mknod_cb;
  ops.mkdir = fuse_mkdir_cb;
  ops.unlink = fuse_unlink_cb;
  ops.rebind_nodeid = fuse_rebind_nodeid_cb;
  ops.rmdir = fuse_rmdir_cb;
  ops.symlink = fuse_symlink_cb;
  ops.rename = fuse_rename_cb;
  ops.rename2 = fuse_rename2_cb;
  ops.link = fuse_link_cb;
  ops.chmod = fuse_chmod_cb;
  ops.fchmod = fuse_fchmod_cb;
  ops.chown = fuse_chown_cb;
  ops.fchown = fuse_fchown_cb;
  ops.truncate = fuse_truncate_cb;
  ops.open = fuse_open_cb;
  ops.statfs = fuse_statfs_cb;
  ops.flush = fuse_flush_cb;
  ops.release = fuse_release_cb;
  ops.fsync = fuse_fsync_cb;
  ops.opendir = fuse_opendir_cb;
  ops.readdir = fuse_readdir_cb;
  ops.readdir_plus = fuse_readdir_plus_cb;
  ops.releasedir = fuse_releasedir_cb;
  ops.fsyncdir = fuse_fsyncdir_cb;
  ops.init = fuse_init_cb;
  ops.destroy = fuse_destroy_cb;
  ops.create = fuse_create_cb;
  ops.ftruncate = fuse_ftruncate_cb;
  ops.fgetattr = fuse_fgetattr_cb;
  ops.utimens = fuse_utimens_cb;
  ops.futimens = fuse_futimens_cb;
  ops.setxattr = fuse_setxattr_cb;
  ops.getxattr = fuse_getxattr_cb;
  ops.getxattr_local = fuse_getxattr_local_cb;
  ops.listxattr = fuse_listxattr_cb;
  ops.removexattr = fuse_removexattr_cb;
  ops.bmap = fuse_bmap_cb;
  ops.ioctl = fuse_ioctl_cb;
  ops.poll = fuse_poll_cb;
  ops.lock = fuse_lock_cb;
  ops.flock = fuse_flock_cb;
  ops.fallocate = fuse_fallocate_cb;
  ops.copy_file_range = fuse_copy_file_range_cb;
  ops.syncfs = fuse_syncfs_cb;
  ops.statx = fuse_statx_cb;
  ops.statx_fh = fuse_statx_fh_cb;
  ops.write = fuse_write_cb;
  ops.read = fuse_read_cb;

  return ops;
}
}

int
main(int argc, char **argv)
{
  vbaurfs::ClientConfig config;
  std::string server_endpoint;
  bool dump_config = false;
  CLI::App app;
  vbaurfs::configure_cli(&app,&config,&server_endpoint);
  app.add_flag("--dump-config",
               dump_config,
               "Print the resolved client config as INI and exit")
    ->configurable(false);

  // --version must bypass required-option validation, so scan argv first.
  for(int i = 1; i < argc; ++i)
    {
      if(std::strcmp(argv[i],"--version") == 0)
        {
          std::printf("vbaurfs-client %s\n",VBAURFS_VERSION);
          return 0;
        }
    }

  try
    {
      app.parse(argc,argv);
      config.kernel_writeback_cache_explicit =
        (app.count("--kernel-writeback-cache") > 0);
    }
  catch(const CLI::ParseError &error)
    {
      return app.exit(error);
    }

  try
    {
      // A maximum-only configuration must not become invalid merely because
      // the new default minimum is the default maximum. Keep strict handling
      // of an explicitly supplied minimum via the existing pool validation.
      if(app.count("--min-connections") == 0 &&
         config.min_connections > config.max_connections)
        {
          config.min_connections = config.max_connections;
          // --dump-config uses captured option defaults, not this derived value.
          app.get_option("--min-connections")->capture_default_str();
        }

      if(vbaurfs::maybe_dump_config(app,dump_config))
        return 0;

      if(!config.auth_token_file.empty())
        {
          if(!config.auth_token.empty())
            throw std::invalid_argument("--auth-token and --auth-token-file are mutually exclusive");
          config.auth_token = vbaurfs::read_auth_token_file(config.auth_token_file);
        }

      // CT-002 / PR-005: the shipped --fuse-max-pages default is tuned for
      // 4 KiB pages; on 64 KiB-page kernels the untouched default violates the
      // 8 MiB request cap and validation would reject it, so the client could
      // not start at all. Clamp the DEFAULT only: if the option was given
      // explicitly (flag or env - CLI11 count() covers both), the operator's
      // value is validated strictly below and rejects loudly.
      if(app.count("--fuse-max-pages") == 0)
        {
          config.fuse_max_pages =
            vbaurfs::default_fuse_max_pages(vbaurfs::kFuseMaxPages,
                                             sysconf(_SC_PAGESIZE));
        }
      vbaurfs::validate_client_config(config);
      vbaurfs::set_request_deadline_ms(config.request_deadline_ms);
      vbaurfs::set_io_timeout_ms(config.io_timeout_ms);
      vbaurfs::set_tcp_socket_buffer_sizes(config.tcp_send_buffer_size,
                                           config.tcp_recv_buffer_size);

      ::signal(SIGPIPE,SIG_IGN);

      config.endpoint = vbaurfs::parse_endpoint(server_endpoint);
      // EOF trust follows the attr timeout when left unset (sentinel); an
      // explicit --eof-trust-timeout always wins, including 0 (disable).
      if(config.eof_trust_timeout == vbaurfs::ClientConfig::kEofTrustTimeoutUnset)
        config.eof_trust_timeout = config.attr_timeout;
      auto fs = std::make_unique<vbaurfs::RemoteFilesystem>(config);
      if(!config.benchmark_mode.empty())
        {
          if(config.benchmark_mib > (std::numeric_limits<uint64_t>::max() / 1048576ULL))
            throw std::invalid_argument("benchmark MiB count is too large");
          const auto result = fs->benchmark_transfer(config.benchmark_mode,
                                                     config.benchmark_mib * 1048576ULL,
                                                     config.benchmark_chunk);
          std::printf("mode,bytes,chunk_bytes,seconds,mib_per_second\n");
          std::printf("%s,%llu,%llu,%.6f,%.3f\n",
                      result.mode.c_str(),
                      static_cast<unsigned long long>(result.bytes),
                      static_cast<unsigned long long>(result.chunk_bytes),
                      result.seconds,
                      result.mib_per_second);
          return 0;
        }

      if(config.mountpoint.empty())
        throw std::invalid_argument("--mount is required unless --benchmark is set");

      vbaurfs::g_fs = fs.get();
      vbaurfs::g_attr_timeout = config.attr_timeout;
      vbaurfs::g_entry_timeout = config.entry_timeout;
      vbaurfs::g_readdir_cache = config.readdir_cache;
      vbaurfs::g_keep_cache = config.keep_cache;
      vbaurfs::g_direct_read = config.direct_read;
      vbaurfs::g_direct_read_explicit = (app.count("--direct-read") != 0);
      vbaurfs::g_direct_write = config.direct_write;
      vbaurfs::g_fast_write_only = config.fast_write_only;
      // P-13 (docs/posix.md): --direct-write (default on) and the kernel
      // writeback cache are contradictory on write-only handles - direct_io
      // bypasses the page cache the writeback cache manages, so the kernel
      // never adopts the server's mtime and stats go stale. When the user
      // did not explicitly choose the writeback cache, auto-disable it
      // (measured cost ~6% on seq/small/parallel writes vs the 100% mtime
      // breakage; --no-direct-write instead costs 60% of small writes).
      // An explicit --kernel-writeback-cache wins (stale mtime is then the
      // user's documented tradeoff).
      if(config.direct_write &&
         !config.kernel_writeback_cache_explicit)
        {
          vbaurfs::g_kernel_writeback_cache = false;
          vbaurfs::metric_count("client.fuse.writeback_cache_disabled_by_direct_write");
        }
      else
        vbaurfs::g_kernel_writeback_cache = config.kernel_writeback_cache;
      vbaurfs::g_fuse_max_pages = config.fuse_max_pages;
      fuse_cfg.max_pages = config.fuse_max_pages;
      fuse_cfg.max_background = config.fuse_max_background;
      fuse_cfg.congestion_threshold = config.fuse_congestion_threshold;
      fuse_cfg.read_thread_count = config.fuse_read_threads;
      fuse_cfg.process_thread_count = config.fuse_process_threads;
      fuse_cfg.process_thread_queue_depth = config.fuse_process_thread_queue_depth;
      fuse_cfg.clone_fd = config.clone_fd;
      fuse_cfg.read_spin_ns = (s64)(config.fuse_read_spin_us * 1000);

      std::vector<std::string> args;
      args.push_back(argv[0]);
      args.push_back(config.mountpoint);
      args.push_back("-o");
      std::string mount_options = "default_permissions,use_ino,auto_cache,fsname=vbaurfs";
      mount_options += ",max_read=" +
        std::to_string(vbaurfs::fuse_max_read_bytes(config.fuse_max_pages));
      if(config.mount_read_only)
        mount_options += ",ro";
      args.push_back(std::move(mount_options));
      // Always run fuse in the foreground: RemoteFilesystem's ctor spawns the
      // connection-pool sender/reader threads before fuse_main, and libfuse's
      // daemonize fork() would not duplicate them into the child (first op
      // would then deadlock). Daemon mode is therefore unsupported.
      args.push_back("-f");

      std::vector<char *> fuse_argv;
      fuse_argv.reserve(args.size());
      for(auto &arg : args)
        fuse_argv.push_back(arg.data());

      const fuse_operations ops = vbaurfs::build_fuse_ops();

      return fuse_main(static_cast<int>(fuse_argv.size()),
                       fuse_argv.data(),
                       &ops);
    }
  catch(const std::exception &error)
    {
      std::fprintf(stderr,"vbaurfs-client: %s\n",error.what());
      return 1;
    }
}
