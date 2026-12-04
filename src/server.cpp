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
#include "metrics.hpp"
#include "scope_guard/scope_guard.hpp"
#include "CLI11.hpp"

#include <csignal>
#include <cstdlib>
#include <dirent.h>
#include <fcntl.h>
#include <linux/openat2.h>
#include <linux/fs.h>  // RENAME_NOREPLACE / RENAME_EXCHANGE / RENAME_WHITEOUT
#include <sys/eventfd.h>
#include <sys/file.h>
#include <poll.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/xattr.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <deque>
#include <iostream>
#include <limits.h>
#include <list>
#include <memory>
#include <mutex>
#include <new>
#include <optional>
#include <shared_mutex>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

class ThreadTracker
{
public:
  ~ThreadTracker()
  {
    join_all();
  }

  void add(std::thread t)
  {
    std::lock_guard<std::mutex> lock(_mutex);
    try
      {
        _threads.push_back(std::move(t));
      }
    catch(...)
      {
        if(t.joinable())
          t.detach();
        throw;
      }
  }

  void mark_done(const std::thread::id &id)
  {
    std::lock_guard<std::mutex> lock(_done_mutex);
    try
      {
        _done.push_back(id);
      }
    catch(...)
      {
        // Thread won't be reaped until join_all(), but we must not let an
        // exception escape the thread entry function (that calls std::terminate).
      }
  }

  void reap()
  {
    std::vector<std::thread::id> done;
    {
      std::lock_guard<std::mutex> lock(_done_mutex);
      done.swap(_done);
    }

    std::lock_guard<std::mutex> lock(_mutex);
    for(const auto &id : done)
      {
        auto it = std::find_if(_threads.begin(),_threads.end(),
                               [&id](const std::thread &t) { return t.get_id() == id; });
        if(it != _threads.end())
          {
            if(it->joinable())
              it->join();
            _threads.erase(it);
          }
      }
  }

  void join_all()
  {
    std::vector<std::thread> to_join;
    {
      std::lock_guard<std::mutex> lock(_mutex);
      to_join = std::move(_threads);
    }
    for(auto &t : to_join)
      {
        if(t.joinable())
          t.join();
      }
  }

private:
  std::mutex _mutex;
  std::vector<std::thread> _threads;
  std::mutex _done_mutex;
  std::vector<std::thread::id> _done;
};

namespace vbaurfs
{
#ifndef AT_EMPTY_PATH
#define AT_EMPTY_PATH 0x1000
#endif

static bool
_constant_time_equal(const uint8_t *a, const uint8_t *b, const size_t len) noexcept
{
  uint8_t diff = 0;
  for(size_t i = 0; i < len; ++i)
    diff |= (a[i] ^ b[i]);
  return diff == 0;
}

namespace
{
// 16 is the measured speed-vs-admission sweet spot: on a 256-core lab
// host the old cap of 32 resolved 32 workers and trailed 16 by ~32%
// single-client sequential-write throughput (up to ~47% trailing 8),
// paid as scheduler/futex overhead; 8 vs 16 and 8/16/32 multi-client ran
// indistinguishable (xh-posix sweep, 2026-10-21). The cap derives queue
// geometry (worker_count * 64), so 16 still leaves 1024 admission slots.
constexpr size_t kDefaultMaxServerWorkers = 16;
// Must be strictly ascending: _bucket_for_size is first-fit, so a larger
// entry shadowing a smaller one makes the smaller tier unreachable. The
// kMaxWriteSize+64K tier serves write payloads (8 MiB data + frame
// metadata); kMaxReadRequestSize serves reads, which are capped at exactly
// 8 MiB and must not over-allocate into the write tier. The 1 MiB tier
// likewise carries 64 KiB of headroom so the default 1 MiB coalesced
// WriteFH frame (1 MiB data + request fields) fits it instead of taking an
// 8 MiB buffer; 1 MiB reads still fit.
constexpr std::array<size_t,5> kReadBufferBucketSizes = {
  64U * 1024U,
  256U * 1024U,
  (1024U * 1024U) + (64U * 1024U),
  kMaxReadRequestSize,
  kMaxWriteSize + (64U * 1024U),
};
static_assert([]{
  for(size_t i = 1; i < kReadBufferBucketSizes.size(); ++i)
    if(kReadBufferBucketSizes[i - 1] >= kReadBufferBucketSizes[i])
      return false;
  return true;
}(),"kReadBufferBucketSizes must be strictly ascending (first-fit selection)");
constexpr size_t kReadBufferPoolMaxPerBucket = 128;
constexpr size_t kNoReadBufferBucket = static_cast<size_t>(-1);
constexpr size_t kDefaultMaxQueuedResponsesPerSession = 512;
constexpr size_t kDefaultMaxSendBatchMessages = 32;
constexpr size_t kDefaultMaxSendBatchPayloadBytes = 8U * 1024U * 1024U;
constexpr size_t kDefaultMaxPendingHandshakes = 128;
constexpr uint32_t kMaxClientTokenLen = 64U * 1024U;
constexpr size_t kDefaultMaxSessions = 4096;
// Per-owner (per-session-group) cap on simultaneously-open file handles. A
// buggy/leaky client that opens without releasing could otherwise exhaust the
// server's global fd limit and starve every other client. 0 disables the
// per-owner bound (the OS fd limit still bounds the total). See
// _acquire_handle_slot / _release_handle_slot.
constexpr size_t kDefaultMaxHandlesPerSession = 4096;
// Per-owner handle cap, read on the create/release hot path (ServerState
// methods) and set from validate_server_config. Defined here — in the same
// anonymous namespace as ServerState — so the symbol the callers reference
// matches the definition. The other g_max_* globals live later in the TU in
// the named vbaurfs namespace, but ServerState is in this anonymous
// namespace, so its references mangle into (anonymous namespace):: and a
// named-namespace definition would not link.
size_t g_max_handles_per_session{kDefaultMaxHandlesPerSession};

void
set_server_handle_cap(const size_t max_handles_per_session)
{
  // 0 disables the per-owner bound (the OS fd limit still caps the total).
  g_max_handles_per_session = max_handles_per_session;
}

size_t
max_handles_per_session() noexcept
{
  return g_max_handles_per_session;
}

// Strip the setuid/setgid bits from a create/chmod mode. Single choke point
// for every mode-setting syscall (open O_CREAT, chmod, fchmod, mkdir, mknod):
// a client that asserts uid=0 could otherwise plant a setuid-root binary or a
// setgid directory on the export backing fs, executable by any local user — a
// local-privilege-escalation that escapes the token-scoped trust model. The
// kernel does NOT strip these for the file owner/root, so the server must.
inline mode_t
sanitize_setid_bits(const mode_t mode) noexcept
{
  return mode & static_cast<mode_t>(~(S_ISUID | S_ISGID));
}

constexpr size_t kMaxConfigurableQueuedResponsesPerSession = 1024U * 1024U;
constexpr size_t kMaxConfigurableSendBatchMessages = 64U * 1024U;

uint64_t
_random_u64()
{
  uint64_t value = 0;
  for(;;)
    {
      const ssize_t n = ::getrandom(&value,sizeof(value),0);
      if(n == static_cast<ssize_t>(sizeof(value)))
        return value;
      if(n < 0 && errno == EINTR)
        continue;
      if(n < 0)
        throw_errno("getrandom");
      throw std::runtime_error("short getrandom");
    }
}

uint64_t
splitmix64(uint64_t value) noexcept
{
  value += 0x9e3779b97f4a7c15ULL;
  value = (value ^ (value >> 30)) * 0xbf58476d1ce4e5b9ULL;
  value = (value ^ (value >> 27)) * 0x94d049bb133111ebULL;
  return value ^ (value >> 31);
}

bool
try_acquire_pending_handshake(const std::shared_ptr<std::atomic<size_t>> &pending,
                              const size_t limit) noexcept
{
  size_t current = pending->load(std::memory_order_relaxed);
  for(;;)
    {
      if(current >= limit)
        return false;
      if(pending->compare_exchange_weak(current,
                                        current + 1,
                                        std::memory_order_acq_rel,
                                        std::memory_order_relaxed))
        return true;
    }
}

class PendingHandshakeSlot
{
public:
  explicit PendingHandshakeSlot(std::shared_ptr<std::atomic<size_t>> pending) noexcept
    : _pending(std::move(pending))
  {}

  ~PendingHandshakeSlot() noexcept
  {
    release();
  }

  PendingHandshakeSlot(const PendingHandshakeSlot &) = delete;
  PendingHandshakeSlot &operator=(const PendingHandshakeSlot &) = delete;
  PendingHandshakeSlot(PendingHandshakeSlot &&) = delete;
  PendingHandshakeSlot &operator=(PendingHandshakeSlot &&) = delete;

  void release() noexcept
  {
    if(_pending)
      {
        _pending->fetch_sub(1,std::memory_order_acq_rel);
        _pending.reset();
      }
  }

private:
  std::shared_ptr<std::atomic<size_t>> _pending;
};

bool
_read_fully_fd(const int fd, void *data, const size_t size, const int64_t deadline_ns = 0)
{
  auto *bytes = static_cast<uint8_t *>(data);
  size_t got = 0;
  while(got < size)
    {
      if(deadline_ns != 0)
        {
          const int64_t now_ns = static_cast<int64_t>(metric_now_ns());
          if(now_ns >= deadline_ns)
            {
              errno = ETIMEDOUT;
              return false;
            }

          const int64_t remaining_ns = deadline_ns - now_ns;
          pollfd pfd{fd,POLLIN,0};
          const int remaining_ms =
            static_cast<int>(std::max<int64_t>(1,std::min<int64_t>(remaining_ns / 1000000LL,
                                                                    5000)));
          const int poll_rv = ::poll(&pfd,1,remaining_ms);
          if(poll_rv == 0)
            {
              errno = ETIMEDOUT;
              return false;
            }
          if(poll_rv < 0)
            {
              if(errno == EINTR)
                continue;
              return false;
            }
          if((pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0 &&
             (pfd.revents & POLLIN) == 0)
            return false;
        }

      const ssize_t n = ::read(fd,bytes + got,size - got);
      if(n > 0)
        {
          got += static_cast<size_t>(n);
          continue;
        }
      if(n == 0)
        return false;
      if(errno == EINTR)
        continue;
      return false;
    }
  return true;
}

struct ClientInstanceIDHash
{
  size_t operator()(const ClientInstanceID &id) const noexcept
  {
    uint64_t value = splitmix64(id.high);
    value ^= splitmix64(id.low + 0x9e3779b97f4a7c15ULL);
    return static_cast<size_t>(value);
  }
};

// Best-effort 8-byte handshake reply so the client can distinguish "connected
// and accepted" from version/auth rejection at connect time, instead of only
// discovering a problem as a later opaque transport error. On a reject path the
// socket may already be closing, so a failed write is ignored.
void
_send_handshake_ack(const int fd, const uint16_t status) noexcept
{
  std::array<uint8_t,kHandshakeAckSize> ack;
  store_be32(ack.data() + 0,kHandshakeMagic);
  store_be16(ack.data() + 4,kProtocolVersion);
  store_be16(ack.data() + 6,status);
  size_t sent = 0;
  while(sent < ack.size())
    {
      const ssize_t n = ::write(fd,ack.data() + sent,ack.size() - sent);
      if(n > 0)
        {
          sent += static_cast<size_t>(n);
          continue;
        }
      if((n < 0) && (errno == EINTR))
        continue;
      break;
    }
}

ClientInstanceID
_read_client_handshake(const int fd,
                      const std::string &server_auth_token,
                      const std::chrono::seconds handshake_timeout)
{
  const int64_t deadline_ns =
    static_cast<int64_t>(metric_now_ns()) +
    std::chrono::duration_cast<std::chrono::nanoseconds>(handshake_timeout).count();
  std::array<uint8_t,kHandshakeFixedSize> header;
  if(!_read_fully_fd(fd,header.data(),header.size(),deadline_ns))
    throw std::runtime_error("short client handshake");

  if(read_be32(header.data() + 0) != kHandshakeMagic)
    throw std::runtime_error("bad client handshake magic");  // not our protocol; no ack
  if(read_be16(header.data() + 4) != kProtocolVersion)
    {
      _send_handshake_ack(fd,kHandshakeAckVersionMismatch);
      throw std::runtime_error("bad client handshake version");
    }
  if(read_be16(header.data() + 6) != 0)
    {
      _send_handshake_ack(fd,kHandshakeAckVersionMismatch);
      throw std::runtime_error("bad client handshake flags");
    }

  vbaurfs::ClientInstanceID client_instance_id;
  client_instance_id.high = read_be64(header.data() + 8);
  client_instance_id.low = read_be64(header.data() + 16);
  if(!client_instance_id.valid())
    throw std::runtime_error("invalid client instance id");

  const uint32_t client_len = read_be32(header.data() + 24);
  // Cap the declared token length before allocating. client_len is a uint32
  // taken directly from the wire; without a cap a pre-auth peer could claim
  // a multi-GB length and exhaust server memory via resize() before the
  // token is ever checked. The server token itself is capped at 64 KiB on
  // load, so 64 KiB is the largest legitimate value.
  if(client_len > kMaxClientTokenLen)
    throw std::runtime_error("client auth token too large");

  std::string client_token;
  client_token.resize(client_len);
  if(client_len > 0 &&
     !_read_fully_fd(fd,&client_token[0],client_token.size(),deadline_ns))
    throw std::runtime_error("short client auth token");

  // Compare in constant time without short-circuiting on length: always read
  // the declared bytes and compare over the overlapping length, then check
  // the length separately. This avoids leaking the server token's length via
  // timing (a wrong-length guess used to reject in O(1) before any read). The
  // token is cleartext on the wire, so this is defense-in-depth, not a hard
  // boundary.
  const bool length_ok = (client_len == server_auth_token.size());
  const size_t cmp_len = std::min(static_cast<size_t>(client_len),
                                  server_auth_token.size());
  const bool bytes_ok = (cmp_len == 0) ||
    _constant_time_equal(reinterpret_cast<const uint8_t *>(client_token.data()),
                         reinterpret_cast<const uint8_t *>(server_auth_token.data()),
                         cmp_len);
  if(!length_ok || !bytes_ok)
    {
      _send_handshake_ack(fd,kHandshakeAckAuthFailed);
      throw std::runtime_error("client auth token mismatch");
    }

  _send_handshake_ack(fd,kHandshakeAckOk);
  return client_instance_id;
}

size_t
_default_server_worker_count()
{
  const size_t hardware = std::max<size_t>(1,std::thread::hardware_concurrency());
  return std::min(kDefaultMaxServerWorkers,std::max<size_t>(4,hardware * 2));
}

// The server runs every request as its own identity (the uid it was started
// under — normally root). It deliberately does NOT switch fsuid/fsgid or
// supplementary groups to the request's forwarded uid/gid: access control is
// the client kernel's job (the FUSE client mounts with default_permissions),
// and anyone holding the shared token is trusted. The forwarded credentials in the
// protocol header are ignored on this side.

class ReadBufferPool
{
public:
  struct UniqueDeleter
  {
    size_t bucket_index = kNoReadBufferBucket;

    void operator()(uint8_t *data) const noexcept
    {
      if(bucket_index == kNoReadBufferBucket)
        {
          metric_count("server.read_buffer_pool.oversize_releases");
          delete[] data;
          return;
        }

      if(data == nullptr)
        return;

      auto &bucket = instance()._buckets[bucket_index];
      bool dropped = false;
      {
        std::lock_guard<std::mutex> lock(bucket.mutex);
        if(bucket.buffers.size() < kReadBufferPoolMaxPerBucket)
          bucket.buffers.emplace_back(data);
        else
          dropped = true;
      }
      // metric_count carries its own atomic; bumping it after we've dropped
      // bucket.mutex prevents serialising acquire/release pairs behind the
      // metric on a hot bucket. The dropped-buffer cleanup also runs outside
      // the lock so other threads aren't blocked on a delete[].
      if(dropped)
        {
          metric_count("server.read_buffer_pool.drops");
          delete[] data;
          return;
        }
      metric_count("server.read_buffer_pool.releases");
    }
  };

  using UniqueBuffer = std::unique_ptr<uint8_t[],UniqueDeleter>;

  static ReadBufferPool &instance()
  {
    static ReadBufferPool pool;
    return pool;
  }

  UniqueBuffer _acquire_unique(const size_t size)
  {
    const size_t bucket_index = _bucket_for_size(size);
    if(bucket_index == kNoReadBufferBucket)
      {
        metric_count("server.read_buffer_pool.oversize_allocations");
        metric_observe("server.read_buffer_pool.oversize_bytes",size);
        return UniqueBuffer(new uint8_t[size],UniqueDeleter{bucket_index});
      }

    auto &bucket = _buckets[bucket_index];
    {
      std::unique_lock<std::mutex> lock(bucket.mutex);
      if(!bucket.buffers.empty())
        {
          auto data = std::move(bucket.buffers.back());
          bucket.buffers.pop_back();
          // Metric calls carry their own atomics; hoist them after the unlock
          // so they don't need to extend the bucket critical section.
          uint8_t *raw = data.release();
          lock.unlock();
          metric_count("server.read_buffer_pool.hits");
          metric_observe("server.read_buffer_pool.bucket_bytes",kReadBufferBucketSizes[bucket_index]);
          return UniqueBuffer(raw,UniqueDeleter{bucket_index});
        }
    }

    metric_count("server.read_buffer_pool.allocations");
    metric_observe("server.read_buffer_pool.bucket_bytes",kReadBufferBucketSizes[bucket_index]);
    return UniqueBuffer(new uint8_t[kReadBufferBucketSizes[bucket_index]],
                        UniqueDeleter{bucket_index});
  }

private:
  struct Bucket
  {
    std::mutex mutex;
    std::vector<std::unique_ptr<uint8_t[]>> buffers;
  };

  static size_t _bucket_for_size(const size_t size) noexcept
  {
    for(size_t index = 0; index < kReadBufferBucketSizes.size(); ++index)
      {
        if(size <= kReadBufferBucketSizes[index])
          return index;
      }
    return kNoReadBufferBucket;
  }

  ReadBufferPool()
  {
    for(auto &bucket : _buckets)
      bucket.buffers.reserve(kReadBufferPoolMaxPerBucket);
  }

  std::array<Bucket,kReadBufferBucketSizes.size()> _buckets;
};

class PooledByteBuffer
{
public:
  void _resize_uninitialized(const size_t size)
  {
    if(size <= _inline.size())
      {
        _pooled.reset();
        _size = size;
        return;
      }

    _pooled = ReadBufferPool::instance()._acquire_unique(size);
    _size = size;
  }

  uint8_t *data() noexcept
  {
    return (_pooled == nullptr) ? _inline.data() : _pooled.get();
  }

  size_t size() const noexcept
  {
    return _size;
  }

private:
  // 128 bytes covers the three dominant metadata responses without a pool
  // allocation: stat (96 B), statvfs (72 B), statx (126 B). The prior 64-byte
  // inline fit only empty / tiny responses; every getattr / statfs / statx
  // paid a pool miss + new[] + mutex even though the payload is tiny.
  std::array<uint8_t,128> _inline;
  ReadBufferPool::UniqueBuffer _pooled;
  size_t _size = 0;
};

bool
_recv_message_uninitialized(BufferedSocketReader &reader,
                           MessageHeader *header,
                           PooledByteBuffer *payload)
{
  if(!recv_message_header(reader,header))
    return false;

  payload->_resize_uninitialized(header->payload_size);
  if((header->payload_size > 0) && !reader.read_exactly(payload->data(),payload->size()))
    return false;

  return true;
}

// Non-blocking variant: only reads from BufferedSocketReader's internal
// buffer without issuing recv(). Returns false if a complete message is not
// fully buffered (caller can then block-read the next message). The header
// decode/validation is delegated to decode_message_header (shared with the
// blocking recv_message_header path) so the wire-format contract lives in one
// place. peek()+consume() never refill the buffer, so the peeked pointer stays
// valid through the consume() and the payload memcpy below.
bool
_try_recv_message_uninitialized(BufferedSocketReader &reader,
                               MessageHeader *header,
                               PooledByteBuffer *payload)
{
  const uint8_t *raw = reader.peek(kWireMessageHeaderSize);
  if(!raw)
    return false;

  decode_message_header(EncodedMessageHeaderView::from_buffer(raw,kWireMessageHeaderSize),
                        header);

  const size_t total_size = kWireMessageHeaderSize + header->payload_size;
  if(!reader.peek(total_size))
    return false;

  reader.consume(total_size);

  payload->_resize_uninitialized(header->payload_size);
  if(header->payload_size > 0)
    std::memcpy(payload->data(),raw + kWireMessageHeaderSize,header->payload_size);

  return true;
}

enum class RequestQueueClass
{
  Normal,
  Bulk,
};

struct ServerOpcodeInfo
{
  bool invalidates_path_read_cache = false;
  RequestQueueClass queue_class = RequestQueueClass::Normal;
  bool read_only_ok = false;
};

const ServerOpcodeInfo &
_server_opcode_info(const Opcode opcode) noexcept
{
  static constexpr std::array<ServerOpcodeInfo,static_cast<size_t>(Opcode::_Count) + 1> kTable = []{
    std::array<ServerOpcodeInfo,static_cast<size_t>(Opcode::_Count) + 1> t{};

    auto invalidates_cache = [&t](const Opcode op) {
      t[static_cast<size_t>(op)].invalidates_path_read_cache = true;
    };
    auto queue = [&t](const Opcode op, const RequestQueueClass queue_class) {
      t[static_cast<size_t>(op)].queue_class = queue_class;
    };
    auto read_only = [&t](const Opcode op) {
      t[static_cast<size_t>(op)].read_only_ok = true;
    };

    invalidates_cache(Opcode::Mkdir);
    invalidates_cache(Opcode::Unlink);
    invalidates_cache(Opcode::Rmdir);
    invalidates_cache(Opcode::Rename);
    invalidates_cache(Opcode::Truncate);
    invalidates_cache(Opcode::Create);
    invalidates_cache(Opcode::Write);
    invalidates_cache(Opcode::SetXattr);
    invalidates_cache(Opcode::RemoveXattr);
    invalidates_cache(Opcode::Chmod);
    invalidates_cache(Opcode::FChmod);
    invalidates_cache(Opcode::Chown);
    invalidates_cache(Opcode::FChown);
    invalidates_cache(Opcode::Utimens);
    invalidates_cache(Opcode::FUTimens);
    invalidates_cache(Opcode::Symlink);
    invalidates_cache(Opcode::Link);
    invalidates_cache(Opcode::Mknod);
    invalidates_cache(Opcode::FAllocate);
    invalidates_cache(Opcode::CopyFileRange);
    invalidates_cache(Opcode::WriteFH);


    queue(Opcode::Read,RequestQueueClass::Bulk);
    queue(Opcode::ReadDir,RequestQueueClass::Bulk);
    queue(Opcode::ReadDirPlus,RequestQueueClass::Bulk);
    queue(Opcode::ReadDirFH,RequestQueueClass::Bulk);
    queue(Opcode::ReadDirPlusFH,RequestQueueClass::Bulk);
    queue(Opcode::BenchmarkSink,RequestQueueClass::Bulk);
    queue(Opcode::BenchmarkSource,RequestQueueClass::Bulk);
    queue(Opcode::Write,RequestQueueClass::Bulk);
    queue(Opcode::ReadFH,RequestQueueClass::Bulk);
    queue(Opcode::WriteFH,RequestQueueClass::Bulk);
    queue(Opcode::CopyFileRange,RequestQueueClass::Bulk);

    read_only(Opcode::Hello);
    read_only(Opcode::GetAttr);
    read_only(Opcode::ReadDir);
    read_only(Opcode::Read);
    read_only(Opcode::ReadLink);
    read_only(Opcode::StatFs);
    read_only(Opcode::Open);
    read_only(Opcode::OpenReadFH);
    read_only(Opcode::ReadFH);
    read_only(Opcode::StatX);
    read_only(Opcode::StatXFH);
    read_only(Opcode::ReadDirFH);
    read_only(Opcode::ReadDirPlus);
    read_only(Opcode::ReadDirPlusFH);
    read_only(Opcode::FGetAttr);
    read_only(Opcode::FSync);
    read_only(Opcode::FSyncDir);
    read_only(Opcode::SyncFs);
    read_only(Opcode::Release);
    read_only(Opcode::BenchmarkSink);
    read_only(Opcode::BenchmarkSource);
    read_only(Opcode::GetXattr);
    read_only(Opcode::ListXattr);
    read_only(Opcode::GetLock);

    return t;
  }();
  const size_t index = static_cast<size_t>(opcode);
  return kTable[index];
}

}

constexpr size_t kDirectoryChunkTrailerSize = sizeof(uint64_t) + sizeof(uint32_t);

bool
directory_entry_fits(const BufferWriter &writer, const size_t entry_size) noexcept
{
  if(writer.size() > (kMaxPayloadSize - kDirectoryChunkTrailerSize))
    return false;
  return entry_size <= (kMaxPayloadSize - kDirectoryChunkTrailerSize - writer.size());
}

long
current_directory_cookie(DIR *dir)
{
  errno = 0;
  const long cookie = ::telldir(dir);
  if(cookie < 0 && errno != 0)
    throw RpcError(errno,"telldir");
  return cookie;
}

long
validate_directory_cookie(const int64_t cookie)
{
  if(cookie < static_cast<int64_t>(std::numeric_limits<long>::min()) ||
     cookie > static_cast<int64_t>(std::numeric_limits<long>::max()))
    throw RpcError(EINVAL,"invalid directory continuation cookie");
  return static_cast<long>(cookie);
}

// One serializer for ReadDir and ReadDirPlus: identical cookie/EOVERFLOW/
// count protocol; Plus mode writes the full stat per entry instead of the
// d_type-derived mode word and uses a larger initial reserve.
template<bool Plus>
void
serialize_directory_entries_impl(BufferWriter *writer, DIR *dir)
{
  const size_t count_offset = writer->size();
  uint32_t count = 0;

  // Pre-reserve a generous-but-bounded initial capacity to absorb the
  // typical realloc cascade. Basic readdir: 16-byte per-entry fixed cost
  // and ~24-byte average names fit ~100 entries without growth. Plus mode
  // carries an 84-byte stat per entry, so reserve ~5x, ~120 entries.
  // Larger dirs still grow geometrically, but the first dozen reallocs are
  // skipped.
  constexpr size_t kInitialReserve = Plus ? 16384 : 4096;
  writer->reserve(writer->size() + kInitialReserve);

  writer->u32(0);
  // glibc and musl telldir() return the d_off of the last entry readdir()
  // handed out (or the seekdir/rewinddir position before the first), so the
  // continuation cookie for the entry about to be read is the previous
  // entry's d_off. Query telldir() once per page and track d_off after
  // that: glibc's telldir takes the DIR lock on every call.
  long entry_cookie = current_directory_cookie(dir);
  constexpr size_t kDirentWireOverhead =
    Plus ? (sizeof(uint32_t) + kStatWireSize)
         : (sizeof(uint32_t) + sizeof(uint64_t) + sizeof(uint32_t));
  while(true)
    {
      errno = 0;
      dirent *de = ::readdir(dir);
      if(de == nullptr)
        {
          if(errno != 0)
            throw RpcError(errno,"readdir");
          break;
        }
      const long next_entry_cookie = static_cast<long>(de->d_off);

      struct stat st;
      if constexpr(Plus)
        {
          // Default-initialised: fstatat fully populates st on success and
          // we `continue` without reading on failure, so value-init is
          // wasted.
          if(::fstatat(dirfd(dir),de->d_name,&st,AT_SYMLINK_NOFOLLOW) != 0)
            {
              entry_cookie = next_entry_cookie;
              continue;
            }
        }

      uint64_t ino = static_cast<uint64_t>(de->d_ino);
      uint32_t mode = 0;
      if(!Plus)
        {
          if(de->d_type != DT_UNKNOWN)
            mode = static_cast<uint32_t>(DTTOIF(de->d_type));
          if((mode == 0) || (ino == 0))
            {
              // Default-initialised: fstatat fully populates st on success,
              // and on failure we `continue` without reading any field, so
              // the value-init memset that `= {}` would impose is dead work.
              if(::fstatat(dirfd(dir),de->d_name,&st,AT_SYMLINK_NOFOLLOW) != 0)
                {
                  entry_cookie = next_entry_cookie;
                  continue;
                }
              ino = static_cast<uint64_t>(st.st_ino);
              mode = static_cast<uint32_t>(st.st_mode);
            }
        }

      const size_t namelen = std::strlen(de->d_name);
      const size_t entry_size = kDirentWireOverhead + namelen;
      if(!directory_entry_fits(*writer,entry_size))
        {
          if(count == 0)
            {
              ::seekdir(dir,entry_cookie);
              throw RpcError(EOVERFLOW,"directory entry exceeds protocol payload limit");
            }
          ::seekdir(dir,entry_cookie);
          writer->overwrite_u32(count_offset,count);
          writer->i64(entry_cookie);
          writer->u32(1);
          return;
        }

      // Encode the whole entry on the stack and append it once instead of
      // three or four separate vector growth checks per entry.
      alignas(8) uint8_t encoded[kDirentWireOverhead + sizeof(de->d_name)];
      if(__builtin_expect(namelen < sizeof(de->d_name),1))
        {
          uint8_t *p = encoded;
          store_be32(p,static_cast<uint32_t>(namelen));
          p += sizeof(uint32_t);
          std::memcpy(p,de->d_name,namelen);
          p += namelen;
          if constexpr(Plus)
            encode_stat(p,st);
          else
            {
              store_be64(p,ino);
              store_be32(p + sizeof(uint64_t),mode);
            }
          writer->bytes(encoded,entry_size);
        }
      else
        {
          writer->string(de->d_name,namelen);
          if constexpr(Plus)
            serialize_stat(writer,st);
          else
            {
              writer->u64(ino);
              writer->u32(mode);
            }
        }
      ++count;
      entry_cookie = next_entry_cookie;
    }

  writer->overwrite_u32(count_offset,count);
  writer->i64(0);
  writer->u32(0);
}

void
serialize_directory_entries(BufferWriter *writer, DIR *dir)
{
  serialize_directory_entries_impl<false>(writer,dir);
}

void
serialize_directory_entries_plus(BufferWriter *writer, DIR *dir)
{
  serialize_directory_entries_impl<true>(writer,dir);
}

class ResponsePayload
{
public:
  ResponsePayload() = default;
  ResponsePayload(std::vector<uint8_t> data)
    : _vector(std::move(data)),
      _size(_vector.size())
  {}

  ResponsePayload(std::shared_ptr<uint8_t> data, const size_t size)
    : _shared(std::move(data)),
      _size(size)
  {}

  // Pool-owned single-owner read buffer path. read_handle/read_path acquire
  // a UniqueBuffer from ReadBufferPool::acquire_unique; storing it directly
  // skips the shared_ptr control-block heap allocation that the legacy
  // shared_ptr ctor pays for on every Read RPC. Single-ownership is
  // preserved end-to-end: ResponsePayload → ResponseItem → consumed by
  // serve_responses send loop → destructor returns the buffer to the pool
  // bucket. The shared_ptr ctor above remains for handle_benchmark_source,
  // which shares one static buffer across many concurrent responses.
  ResponsePayload(ReadBufferPool::UniqueBuffer data, const size_t size)
    : _unique(std::move(data)),
      _size(size)
  {}

  ResponsePayload(ResponsePayload &&) noexcept = default;
  ResponsePayload &operator=(ResponsePayload &&) noexcept = default;

  ResponsePayload(const ResponsePayload &) = delete;
  ResponsePayload &operator=(const ResponsePayload &) = delete;

  const uint8_t *data() const noexcept
  {
    if(_size == 0)
      return nullptr;
    if(_unique != nullptr)
      return _unique.get();
    if(_shared != nullptr)
      return _shared.get();
    return _vector.data();
  }

  size_t size() const noexcept
  {
    return _size;
  }

  void clear() noexcept
  {
    _shared.reset();
    _unique.reset();
    _vector.clear();
    _size = 0;
  }

private:
  std::vector<uint8_t> _vector;
  std::shared_ptr<uint8_t> _shared;
  ReadBufferPool::UniqueBuffer _unique;
  size_t _size = 0;
};

class UniqueFd
{
public:
  UniqueFd() = default;
  explicit
UniqueFd(const int fd) noexcept : _fd(fd) {}
  ~UniqueFd() { reset(); }

  UniqueFd(const UniqueFd &) = delete;
  UniqueFd &operator=(const UniqueFd &) = delete;

  UniqueFd(UniqueFd &&other) noexcept : _fd(other.release()) {}
  UniqueFd &operator=(UniqueFd &&other) noexcept
  {
    if(this != &other)
      reset(other.release());
    return *this;
  }

  int get() const noexcept { return _fd; }
  int release() noexcept
  {
    const int fd = _fd;
    _fd = -1;
    return fd;
  }
  void reset(const int fd = -1) noexcept
  {
    if(_fd >= 0)
      ::close(_fd);
    _fd = fd;
  }

private:
  int _fd = -1;
};

constexpr uint64_t kConfinedResolveFlags = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS;

std::string
proc_fd_path(const int fd)
{
  return "/proc/self/fd/" + std::to_string(fd);
}

std::string
proc_fd_entry_path(const int fd, const std::string &name)
{
  std::string path = proc_fd_path(fd);
  path.push_back('/');
  path.append(name);
  return path;
}

class ServerState
{
public:
  explicit
ServerState(std::string export_root,const bool read_only = false)
    : _export_root(std::move(export_root)),
      _read_only(read_only),
      _export_root_fd(::open(_export_root.c_str(),O_PATH | O_DIRECTORY | O_CLOEXEC)),
      _next_handle(1),
      _handle_secret(_random_u64()),
      _path_read_cache_generation(0),
      _path_read_cache_shards()
  {
    if(_export_root_fd < 0)
      throw_errno("open export root");
    struct open_how how{};
    how.flags = O_PATH | O_DIRECTORY | O_CLOEXEC;
    how.resolve = kConfinedResolveFlags;
    const int test_fd = static_cast<int>(::syscall(SYS_openat2,
                                                  _export_root_fd,
                                                  ".",
                                                  &how,
                                                  sizeof(how)));
    if(test_fd < 0)
      {
        const int saved_errno = errno;
        ::close(_export_root_fd);
        if(saved_errno == ENOSYS)
          throw std::runtime_error("Linux openat2 support is required for confined path resolution");
        throw RpcError(saved_errno,"openat2 export root");
      }
    ::close(test_fd);
  }

  ~ServerState()
  {
    ::close(_export_root_fd);
  }

  const std::string &export_root() const noexcept
  {
    return _export_root;
  }

  bool read_only() const noexcept
  {
    return _read_only;
  }

  // Append the resolved local path into a caller-owned buffer; used by
  // path-bound RPC handlers that keep a thread-local string and want to
  // skip the per-call heap allocation of a fresh std::string.
  void local_path_into(std::string *out, const std::string_view remote_path) const
  {
    resolve_export_path_into(out,_export_root,remote_path);
  }

  // `stat_out`, when non-null and the open is non-O_PATH, receives the stat
  // buffer open_confined already fetches to decide whether to restore blocking
  // mode — letting callers (e.g. create_handle_impl) reuse it instead of
  // issuing a second fstat(2) on the same descriptor. `*stat_ok` is set to
  // whether the stat was actually populated (false on the O_PATH path, where
  // no fstat runs, and on fstat failure), so a caller that needs a stat can
  // detect the not-populated case explicitly rather than inferring it from a
  // zeroed field.
  UniqueFd open_confined(const std::string_view remote_path,
                         const uint64_t flags,
                         const mode_t mode = 0,
                         struct stat *stat_out = nullptr,
                         bool *stat_ok = nullptr) const
  {
    thread_local std::string relative_path;
    normalize_remote_path_into(&relative_path,remote_path);
    return open_confined_relative(relative_path,flags,mode,stat_out,stat_ok);
  }

  void clear_fd_privilege_bits(const int fd, const mode_t observed_mode)
  {
    _clear_fd_privilege_bits(fd,observed_mode);
  }

  struct stat chmod_confined_fd(const int fd, const mode_t mode)
  {
    std::lock_guard<std::mutex> lock(_privilege_scrub_mutex);
    // The path handler holds an O_PATH descriptor. Use the established
    // proc-fd chmod form rather than assuming newer AT_EMPTY_PATH support.
    const std::string fd_path = proc_fd_path(fd);
    if(::chmod(fd_path.c_str(),sanitize_setid_bits(mode)) != 0)
      throw RpcError(errno,"chmod");
    struct stat st;
    if(::fstat(fd,&st) != 0)
      throw RpcError(errno,"post-chmod fstat");
    return st;
  }

  // lstat(2) of a confined path. A path that normalizes to the export root
  // or one of its direct children needs no confined resolver: the single
  // remaining component is never ".." (normalization rejects it), holds no
  // '/', and AT_SYMLINK_NOFOLLOW stops at a leaf symlink, so fstatat on the
  // root fd cannot leave the export. That is one syscall instead of
  // openat2+fstat+close, and it covers the root revalidation the kernel
  // issues before every path walk under default_permissions.
  struct stat lstat_confined(const std::string_view remote_path) const
  {
    thread_local std::string relative_path;
    normalize_remote_path_into(&relative_path,remote_path);
    struct stat st;
    if(relative_path.find('/') == std::string::npos)
      {
        if(::fstatat(_export_root_fd,relative_path.c_str(),&st,AT_SYMLINK_NOFOLLOW) != 0)
          throw RpcError(errno,"fstatat");
        return st;
      }
    auto fd = open_confined_relative(relative_path,O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if(::fstat(fd.get(),&st) != 0)
      throw RpcError(errno,"fstat");
    return st;
  }

  static UniqueFd _open_confined_components(const int root_fd,
                                             const std::string &relative_path,
                                             const uint64_t flags,
                                             const mode_t mode)
  {
    int current_fd = root_fd;
    UniqueFd current;
    size_t component_start = 0;
    for(;;)
      {
        const size_t slash = relative_path.find('/',component_start);
        const bool final_component = (slash == std::string::npos);
        const size_t component_len = final_component
          ? relative_path.size() - component_start
          : slash - component_start;
        if(component_len == 0)
          throw RpcError(EINVAL,"invalid normalized path component");
        const std::string component =
          relative_path.substr(component_start,component_len);
        if(component == "..")
          throw RpcError(EINVAL,"parent path component rejected");

        struct open_how how{};
        how.flags = final_component
          ? flags
          : (O_PATH | O_DIRECTORY | O_CLOEXEC);
        how.mode = final_component ? (mode & ~S_IFMT) : 0;
        how.resolve = kConfinedResolveFlags;
        const int fd = static_cast<int>(::syscall(SYS_openat2,
                                                 current_fd,
                                                 component.c_str(),
                                                 &how,
                                                 sizeof(how)));
        if(fd < 0)
          throw RpcError(errno,"openat2 components");
        if(final_component)
          return UniqueFd(fd);
        current.reset(fd);
        current_fd = fd;
        component_start = slash + 1;
      }
  }

  static UniqueFd _finish_open_confined(UniqueFd opened,
                                        const bool path_open,
                                        const bool dir_open,
                                        struct stat *stat_out,
                                        bool *stat_ok)
  {
    const int fd = opened.get();
    if(!path_open && !dir_open)
      {
        struct stat st;
        if(::fstat(fd,&st) == 0)
          {
            if(stat_out != nullptr)
              *stat_out = st;
            if(stat_ok != nullptr)
              *stat_ok = true;
            if(S_ISREG(st.st_mode) || S_ISDIR(st.st_mode))
              if(!set_fd_blocking(fd))
                metric_count("server.open_confined.blocking_restore_failed");
          }
        else if(stat_ok != nullptr)
          *stat_ok = false;
      }
    else if(stat_ok != nullptr)
      *stat_ok = false;
    return opened;
  }

  UniqueFd open_confined_relative(const std::string &relative_path,
                                  const uint64_t flags,
                                  const mode_t mode = 0,
                                  struct stat *stat_out = nullptr,
                                  bool *stat_ok = nullptr) const
  {
    struct open_how how{};
    // O_PATH opens never perform file access, so they never block — leave
    // them untouched. For every other open, OR in O_NONBLOCK so opening a
    // peerless FIFO or socket (O_RDONLY with no writer, O_WRONLY with no
    // reader) returns immediately instead of blocking the worker thread
    // forever — a single `cat /mnt/vbaurfs/fifo` would otherwise hang a
    // server worker with no way for disconnect to reach it.
    // O_DIRECTORY (without O_CREAT) never blocks either: lookup fails with
    // ENOTDIR before a FIFO or socket would be opened, and a successful fd is
    // always a directory, so it needs neither O_NONBLOCK nor the classifying
    // fstat and blocking-restore fcntl pair below.
    const bool path_open = (flags & O_PATH) != 0;
    const bool dir_open = (flags & (O_DIRECTORY | O_CREAT)) == O_DIRECTORY;
    how.flags = (path_open || dir_open) ? flags : (flags | static_cast<uint64_t>(O_NONBLOCK));
    // FMODE_EXEC describes the consuming FUSE operation; the daemon's own
    // backend open is an ordinary read/write. The host rejects this internal
    // marker in openat2, so accept it from FUSE but never forward it here.
    how.flags &= ~static_cast<uint64_t>(kKernelInternalExecFlag);
    // openat2 rejects file-type bits (S_IFMT) in how.mode; they must be
    // stripped.  The caller (e.g. handle_create) receives modes from FUSE
    // that include S_IFREG, so mask them off here before the syscall.
    how.mode = mode & ~S_IFMT;
    // Strip S_ISUID/S_ISGID on any create (see sanitize_setid_bits): a client
    // asserting uid=0 could otherwise open(O_CREAT,04755) a setuid-root binary
    // on the export backing fs. The kernel does not strip these before the
    // FUSE callback, and umask(0) does not mask them either.
    if((flags & O_CREAT) != 0)
      how.mode = sanitize_setid_bits(static_cast<mode_t>(how.mode));
    how.resolve = kConfinedResolveFlags;
    int fd = static_cast<int>(::syscall(SYS_openat2,
                                       _export_root_fd,
                                       relative_path.c_str(),
                                       &how,
                                       sizeof(how)));
    if(fd < 0)
      {
        const int open_errno = errno;
        if(open_errno != ENAMETOOLONG)
          throw RpcError(open_errno,"openat2");
        return _finish_open_confined(
          _open_confined_components(_export_root_fd,relative_path,how.flags,how.mode),
          path_open,
          dir_open,
          stat_out,
          stat_ok);
      }
    return _finish_open_confined(UniqueFd(fd),
                                 path_open,
                                 dir_open,
                                 stat_out,
                                 stat_ok);
  }

  UniqueFd open_parent_dir(const std::string_view remote_path, std::string *name) const
  {
    thread_local std::string relative_path;
    normalize_remote_path_into(&relative_path,remote_path);
    if(relative_path == ".")
      {
        // The export root itself has no parent below the root.  Dup the
        // root fd so callers can use proc_fd_entry_path(fd, ".") to
        // operate on the root entry (e.g. xattr, chmod, chown).  The
        // UniqueFd destructor will close the dup; the original stays open.
        const int fd = ::dup(_export_root_fd);
        if(fd < 0)
          throw_errno("dup export root fd");
        *name = ".";
        return UniqueFd(fd);
      }

    const size_t slash = relative_path.rfind('/');
    std::string parent = ".";
    if(slash == std::string::npos)
      {
        *name = relative_path;
      }
    else
      {
        parent.assign(relative_path,0,slash);
        name->assign(relative_path,slash + 1,std::string::npos);
      }

    struct open_how how{};
    how.flags = O_PATH | O_DIRECTORY | O_CLOEXEC;
    how.resolve = kConfinedResolveFlags;
    const int fd = static_cast<int>(::syscall(SYS_openat2,
                                             _export_root_fd,
                                             parent.c_str(),
                                             &how,
                                             sizeof(how)));
    if(fd < 0)
      {
        const int open_errno = errno;
        if(open_errno != ENAMETOOLONG)
          throw RpcError(open_errno,"openat2 parent");
        return _open_confined_components(_export_root_fd,parent,how.flags,0);
      }
    return UniqueFd(fd);
  }

  uint64_t open_handle(const std::string_view remote_path,
                       const int flags,
                       const ClientInstanceID &owner,
                       struct stat *initial_stat_out = nullptr)
  {
    return create_handle_impl(remote_path,flags,0,false,owner,initial_stat_out);
  }

  uint64_t create_handle(const std::string_view remote_path,
                         const int flags,
                         const mode_t mode,
                         const ClientInstanceID &owner,
                         struct stat *initial_stat_out = nullptr)
  {
    return create_handle_impl(remote_path,flags,mode,true,owner,initial_stat_out);
  }

  struct stat getattr_handle(const uint64_t handle, const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);
    // fstat fully populates st on success; on failure we throw before
    // reading. `= {}` would memset 144 bytes per call for nothing.
    struct stat st;

    // No entry->mutex needed: fd/dir are stable during the lease (the
    // closer drains active_ops before tearing them down), fstat is
    // thread-safe per POSIX. entry->fd is the same descriptor that was
    // passed to fdopendir, so directory handles need no dirfd() hop.
    if(::fstat(entry->fd,&st) != 0)
      throw RpcError(errno,"fstat");
    return st;
  }

  ResponsePayload read_handle(const uint64_t handle,
                              const off_t offset,
                              const uint32_t size,
                              const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);
    const uint32_t clamped = std::min<uint32_t>(size,kMaxReadRequestSize);
    if(clamped == 0)
      return {};
    metric_observe("server.read.handle.requested_bytes",clamped);

    const int handle_fd = entry->fd;
    int read_fd = handle_fd;
    UniqueFd read_proxy;
    if((entry->flags & O_ACCMODE) == O_WRONLY)
      {
        // A partial cached write requires a read-for-write page fill, and
        // the kernel can issue it on the write-only FUSE handle. Reopen the
        // leased descriptor read-only instead of changing the live writer.
        // Preserve the original O_NOATIME flag on this call-scoped read.
        // The call-scoped fd also avoids stale path/alias resolution after
        // rename or unlink. Non-regular entries retain their original error.
        struct stat original{};
        if(::fstat(handle_fd,&original) != 0)
          throw RpcError(errno,"fstat write-only descriptor for read");
        if(S_ISREG(original.st_mode))
          {
            read_proxy.reset(::open(proc_fd_path(handle_fd).c_str(),
                                    O_RDONLY | O_CLOEXEC | (entry->flags & O_NOATIME)));
            if(read_proxy.get() < 0)
              throw RpcError(errno,"open read-only descriptor for cached writeback");
            struct stat reopened{};
            if(::fstat(read_proxy.get(),&reopened) != 0)
              throw RpcError(errno,"fstat read-only descriptor");
            if((original.st_dev != reopened.st_dev) ||
               (original.st_ino != reopened.st_ino))
              throw RpcError(EIO,"read-only descriptor inode mismatch");
            read_fd = read_proxy.get();
          }
      }

    auto data = ReadBufferPool::instance()._acquire_unique(clamped);

    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const ssize_t rv = ::pread(read_fd,data.get(),clamped,offset);
    if(start_ns != 0)
      metric_observe("server.syscall.pread_handle_ns",metric_now_ns() - start_ns);
    if(rv < 0)
      throw RpcError(errno,"pread");
    if(rv == 0)
      return {};

    metric_observe("server.read.handle.returned_bytes",static_cast<uint64_t>(rv));
    return ResponsePayload(std::move(data),static_cast<size_t>(rv));
  }

  ResponsePayload read_path(const std::string_view remote_path,
                            const uint64_t offset,
                            const uint32_t size)
  {
    const uint32_t clamped = std::min<uint32_t>(size,kMaxReadRequestSize);
    if(clamped == 0)
      return {};
    metric_observe("server.read.path.requested_bytes",clamped);

    // Pass remote_path through to acquire_path_read_entry; it resolves the
    // export-rooted local path directly into the thread_local probe_key's
    // own std::string. The previous form kept a separate thread_local
    // std::string here and then assign()'d it into probe_key, which was
    // one extra TLS string + one extra std::string copy per hot RPC.
    const auto entry = acquire_path_read_entry(remote_path);
    auto data = ReadBufferPool::instance()._acquire_unique(clamped);

    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const ssize_t rv = ::pread(entry->fd,data.get(),clamped,static_cast<off_t>(offset));
    if(start_ns != 0)
      metric_observe("server.syscall.pread_path_ns",metric_now_ns() - start_ns);
    if(rv < 0)
      throw RpcError(errno,"pread");
    if(rv == 0)
      return {};

    metric_observe("server.read.path.returned_bytes",static_cast<uint64_t>(rv));
    return ResponsePayload(std::move(data),static_cast<size_t>(rv));
  }

  // Shared body of the ReadDirFH/ReadDirPlusFH handlers: identical lease
  // acquisition, cookie validation, and rewind/seek; only the serializer
  // differs.
  template<typename Serializer>
  std::vector<uint8_t> readdir_handle(const uint64_t handle,
                                      const ClientInstanceID &owner,
                                      const int64_t cookie,
                                      Serializer &&serialize)
  {
    auto entry = acquire_handle_lease(handle,owner);
    const long dir_cookie = validate_directory_cookie(cookie);

    std::lock_guard<std::mutex> lock(entry->mutex);
    if(entry->dir == nullptr)
      throw RpcError(ENOTDIR,"directory handle required");

    if(dir_cookie == 0)
      ::rewinddir(entry->dir);
    else
      ::seekdir(entry->dir,dir_cookie);

    BufferWriter writer;
    serialize(&writer,entry->dir);
    return writer.take();
  }

  struct WriteResult
  {
    uint32_t written;
    bool retry_before_write;
  };

  struct AppendInodeKey
  {
    dev_t dev;
    ino_t ino;

    bool operator==(const AppendInodeKey &other) const noexcept
    {
      return dev == other.dev && ino == other.ino;
    }
  };

  struct AppendInodeKeyHash
  {
    size_t operator()(const AppendInodeKey &key) const noexcept
    {
      return static_cast<size_t>(splitmix64(
        static_cast<uint64_t>(key.dev) ^
        splitmix64(static_cast<uint64_t>(key.ino))));
    }
  };

  struct AppendGateOwner
  {
    ClientInstanceID client;
    uint64_t handle;
    uint64_t txid;

    bool operator==(const AppendGateOwner &other) const noexcept
    {
      return (client == other.client) && handle == other.handle &&
             txid == other.txid;
    }
  };

  struct AppendGate
  {
    bool active = false;
    bool in_flight = false;
    bool abort_requested = false;
    AppendGateOwner owner{};
    uint64_t original_offset = 0;
    uint64_t committed = 0;
    uint64_t total = 0;
    // Ordinary positioned writes are independent and may run concurrently.
    // They register here only so an append transaction cannot start in the
    // middle of one; the count does not make them exclusive with each other.
    size_t positioned_in_flight = 0;
  };

  using AppendGateMap =
    std::unordered_map<AppendInodeKey,AppendGate,AppendInodeKeyHash>;
  std::mutex _append_gate_mutex;
  AppendGateMap _append_gates;

  // Called with _append_gate_mutex held. An inactive gate with no operations
  // is indistinguishable from an absent entry to every subsequent writer.
  // Do not retain one permanent tombstone per inode for every release to scan.
  AppendGateMap::iterator _reap_idle_append_gate(AppendGateMap::iterator it)
  {
    if(it->second.active || it->second.in_flight ||
       it->second.positioned_in_flight != 0)
      {
        ++it;
        return it;
      }
    return _append_gates.erase(it);
  }

  static bool _append_owner_matches(const AppendGate &gate,
                                    const ClientInstanceID &client,
                                    const uint64_t handle,
                                    const uint64_t txid)
  {
    return gate.owner == AppendGateOwner{client,handle,txid};
  }

  void _finish_append_gate(const AppendInodeKey &key,
                           const AppendGateOwner &owner,
                           const uint64_t committed,
                           const bool successful_call,
                           const bool complete_chunk,
                           const bool end)
  {
    std::lock_guard<std::mutex> lock(_append_gate_mutex);
    auto it = _append_gates.find(key);
    if(it == _append_gates.end() || !(it->second.owner == owner))
      return;
    auto &gate = it->second;
    gate.in_flight = false;
    gate.committed += committed;
    const bool transaction_complete = successful_call && complete_chunk && end &&
                                      gate.committed == gate.total;
    if(gate.owner.txid == 0 || !successful_call || !complete_chunk ||
       transaction_complete || gate.abort_requested)
      {
        gate.active = false;
        gate.abort_requested = false;
        (void)_reap_idle_append_gate(it);
      }
  }

  void _abort_append_transactions_for_handle(const ClientInstanceID &owner,
                                              const uint64_t handle)
  {
    std::lock_guard<std::mutex> lock(_append_gate_mutex);
    for(auto it = _append_gates.begin(); it != _append_gates.end();)
      {
        auto &gate = it->second;
        if(!gate.active || gate.owner.txid == 0 ||
           !(gate.owner.client == owner) || gate.owner.handle != handle)
          {
            it = _reap_idle_append_gate(it);
            continue;
          }
        if(gate.in_flight)
          gate.abort_requested = true;
        else
          {
            gate.active = false;
            gate.abort_requested = false;
          }
        it = _reap_idle_append_gate(it);
      }
  }

  void _abort_append_transactions_for_owner(const ClientInstanceID &owner)
  {
    std::lock_guard<std::mutex> lock(_append_gate_mutex);
    for(auto it = _append_gates.begin(); it != _append_gates.end();)
      {
        auto &gate = it->second;
        if(!gate.active || !(gate.owner.client == owner))
          {
            it = _reap_idle_append_gate(it);
            continue;
          }
        if(gate.in_flight)
          gate.abort_requested = true;
        else
          {
            gate.active = false;
            gate.abort_requested = false;
          }
        it = _reap_idle_append_gate(it);
      }
  }

  WriteResult write_handle(const uint64_t handle,
                           const off_t offset,
                           const uint8_t *data,
                           const size_t size,
                           const ClientInstanceID &owner,
                           const uint64_t append_tx_id,
                           const uint64_t logical_size,
                           const uint32_t tx_flags)
  {
    auto entry = acquire_handle_lease(handle,owner);
    const AppendInodeKey key{entry->dev,entry->ino};
    const AppendGateOwner append_owner{owner,handle,append_tx_id};
    const bool cached_positional = (tx_flags & kWriteCachePositional) != 0;
    // v18 sync bits are separate from the transaction bits: they request a
    // durable positioned write and are rejected anywhere else.
    const uint32_t sync_bits = tx_flags & (kWriteSync | kWriteSyncData);
    const uint32_t mode_flags = tx_flags & ~(kWriteSync | kWriteSyncData);
    // Only the explicit v16 marker changes handling on an O_APPEND entry.
    // Legacy txless writes keep their old EOF-append behavior, and a txless
    // write on a nonappend entry is still positional.
    const bool has_tx = append_tx_id != 0 || logical_size != 0 ||
      ((mode_flags & ~kWriteCachePositional) != 0);
    const bool begin = (tx_flags & kWriteAppendBegin) != 0;
    const bool end = (tx_flags & kWriteAppendEnd) != 0;
    const bool abort = (tx_flags & kWriteAppendAbort) != 0;
    if(cached_positional && has_tx)
      throw RpcError(EINVAL,"positional writeback mixed with append transaction");
    if(has_tx)
      {
        if(append_tx_id == 0 || (mode_flags & ~(kWriteAppendBegin |
                                               kWriteAppendEnd |
                                               kWriteAppendAbort)) != 0 ||
           (abort && (mode_flags != kWriteAppendAbort || size != 0)))
          throw RpcError(EINVAL,"invalid append transaction flags");
      }
    if((sync_bits != 0) &&
       ((sync_bits & kWriteSync) == 0 || has_tx || cached_positional ||
        ((entry->flags & O_APPEND) != 0)))
      throw RpcError(EINVAL,"sync write must be a plain positioned write");
    const auto retry_before_write = [] {
      metric_count("server.write.retry_before_write",1);
      return WriteResult{0,true};
    };

    // The gate exists to serialize an O_APPEND transaction against every
    // other writer of the inode. Only explicit positional writeback or a
    // nonappend open takes the positional branch; unmarked O_APPEND requests
    // still follow the legacy EOF transaction gate below.
    const bool positioned_write = cached_positional ||
      (!has_tx && ((entry->flags & O_APPEND) == 0));
    bool positioned_registered = false;
    if(positioned_write)
      {
        std::lock_guard<std::mutex> lock(_append_gate_mutex);
        auto it = _append_gates.find(key);
        if(it != _append_gates.end() && it->second.active &&
           it->second.owner.txid != 0)
          return retry_before_write();
        if(it == _append_gates.end())
          it = _append_gates.emplace(key,AppendGate{}).first;
        ++it->second.positioned_in_flight;
        positioned_registered = true;
      }
    if(!positioned_write)
      {
      std::lock_guard<std::mutex> lock(_append_gate_mutex);
      auto it = _append_gates.end();
      if(!has_tx || begin)
        {
          it = _append_gates.find(key);
          if(it == _append_gates.end())
            it = _append_gates.emplace(key,AppendGate{}).first;
          if(it->second.active || it->second.positioned_in_flight != 0)
            return retry_before_write();
          auto &gate = it->second;
          if(offset < 0)
            throw RpcError(EINVAL,"negative write offset");
          const uint64_t initial = static_cast<uint64_t>(offset);
          const uint64_t total = has_tx ? logical_size : size;
          if(initial > static_cast<uint64_t>(std::numeric_limits<off_t>::max()) ||
             total > static_cast<uint64_t>(std::numeric_limits<off_t>::max()) - initial ||
             size > total)
            throw RpcError(EINVAL,"invalid append transaction bounds");
          gate.active = true;
          gate.in_flight = !abort;
          gate.abort_requested = false;
          gate.owner = append_owner;
          gate.original_offset = initial;
          gate.committed = 0;
          gate.total = total;
        }
      else
        {
          it = _append_gates.find(key);
          if(it == _append_gates.end() || !it->second.active)
            {
              if(abort)
                return WriteResult{0,false};
              throw RpcError(EINVAL,"unknown append transaction");
            }
          auto &gate = it->second;
          if(!_append_owner_matches(gate,owner,handle,append_tx_id))
            return retry_before_write();
          if(abort)
            {
              if(gate.in_flight)
                gate.abort_requested = true;
              else
                {
                  gate.active = false;
                  gate.abort_requested = false;
                }
              return WriteResult{0,false};
            }
          if(gate.in_flight)
            return retry_before_write();
          const uint64_t expected = gate.original_offset + gate.committed;
          if(offset < 0 || static_cast<uint64_t>(offset) != expected ||
             gate.committed > gate.total || size > gate.total - gate.committed)
            throw RpcError(EINVAL,"nonmonotonic append transaction");
          if(logical_size != gate.total)
            throw RpcError(EINVAL,"append transaction size changed");
          gate.in_flight = true;
        }
      if(has_tx && !abort && begin && end &&
         static_cast<uint64_t>(size) != logical_size)
        {
          it->second.active = false;
          it->second.in_flight = false;
          throw RpcError(EINVAL,"single RPC append size mismatch");
        }
      if(has_tx && !abort && end && !begin)
        {
          auto &gate = it->second;
          if(gate.committed + size != gate.total)
            {
              gate.in_flight = false;
              throw RpcError(EINVAL,"premature append transaction end");
            }
        }
    }
    SCOPE_EXIT {
      if(!positioned_registered)
        return;
      std::lock_guard<std::mutex> lock(_append_gate_mutex);
      auto it = _append_gates.find(key);
      if(it != _append_gates.end())
        {
          if(it->second.positioned_in_flight > 0)
            --it->second.positioned_in_flight;
          (void)_reap_idle_append_gate(it);
        }
    };
    if(abort)
      return WriteResult{0,false};

    _clear_handle_privilege_bits(*entry);
    ssize_t rv;
    const bool needs_nonappend_fd =
      cached_positional && ((entry->flags & O_APPEND) != 0);
    const int fd = needs_nonappend_fd ? _nonappend_write_fd(*entry) : entry->fd;
    metric_observe("server.write.handle.requested_bytes",size);
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    // Preserve baseline behavior: normal, legacy, and transactional writes
    // on an append entry use write(); explicit writeback and nonappend entries
    // use pwrite(). The selection depends on the actual open-entry flags.
    const bool append_write = !cached_positional && ((entry->flags & O_APPEND) != 0);
    if(append_write)
      rv = ::write(fd,data,size);
    else
      rv = ::pwrite(fd,data,size,offset);
    if(start_ns != 0)
      metric_observe("server.syscall.write_handle_ns",metric_now_ns() - start_ns);

    if(needs_nonappend_fd && (rv >= 0))
      metric_count("server.write.nonappend_descriptor_writes");
    const int write_errno = (rv < 0) ? errno : 0;
    const bool complete_chunk = rv >= 0 && static_cast<size_t>(rv) == size;
    if(!positioned_write)
      _finish_append_gate(key,
                          append_owner,
                          (rv > 0) ? static_cast<uint64_t>(rv) : 0,
                          rv >= 0,
                          complete_chunk,
                          end);
    if(rv < 0)
      throw RpcError(write_errno,"write");
    metric_observe("server.write.handle.written_bytes",static_cast<uint64_t>(rv));
    if((sync_bits != 0) && complete_chunk)
      {
        const bool datasync = (sync_bits & kWriteSyncData) != 0;
        const uint64_t sync_start_ns = metrics_enabled() ? metric_now_ns() : 0;
        const int sync_rv = datasync ? ::fdatasync(fd) : ::fsync(fd);
        const int sync_errno = errno;
        if(sync_start_ns != 0)
          metric_observe(datasync ? "server.syscall.fdatasync_ns" : "server.syscall.fsync_ns",
                         metric_now_ns() - sync_start_ns);
        if(sync_rv != 0)
          throw RpcError(sync_errno,datasync ? "fdatasync" : "fsync");
        metric_count("server.write.sync_writes");
      }
    return WriteResult{static_cast<uint32_t>(rv),false};
  }

  void truncate_handle(const uint64_t handle, const off_t size, const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    _clear_handle_privilege_bits(*entry);
    if(::ftruncate(entry->fd,size) != 0)
      throw RpcError(errno,"ftruncate");
  }

  struct stat chmod_handle(const uint64_t handle, const mode_t mode, const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    // Strip S_ISUID/S_ISGID (see handle_chmod): a setuid binary planted via
    // fchmod persists on the backing fs and is exploitable by non-token
    // holders. The kernel does not strip them for the owner/root.
    std::lock_guard<std::mutex> lock(_privilege_scrub_mutex);
    if(::fchmod(entry->fd,sanitize_setid_bits(mode)) != 0)
      throw RpcError(errno,"fchmod");
    entry->privilege_scrub_pending.store(false,std::memory_order_release);
    struct stat st;
    if(::fstat(entry->fd,&st) != 0)
      throw RpcError(errno,"post-fchmod fstat");
    return st;
  }

  void chown_handle(const uint64_t handle,
                    const uid_t uid,
                    const gid_t gid,
                    const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    if(::fchown(entry->fd,uid,gid) != 0)
      throw RpcError(errno,"fchown");
  }

  void utimens_handle(const uint64_t handle,
                      const std::array<timespec,2> &tv,
                      const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    if(::futimens(entry->fd,tv.data()) != 0)
      throw RpcError(errno,"futimens");
  }

  void fsync_handle(const uint64_t handle,
                    const bool datasync,
                    const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    const int fd = entry->fd;
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const int rv = datasync ? ::fdatasync(fd) : ::fsync(fd);
    if(start_ns != 0)
      metric_observe(datasync ? "server.syscall.fdatasync_ns" : "server.syscall.fsync_ns",
                     metric_now_ns() - start_ns);
    if(rv != 0)
      throw RpcError(errno,datasync ? "fdatasync" : "fsync");
  }

  void fallocate_handle(const uint64_t handle,
                        const int mode,
                        const off_t offset,
                        const off_t length,
                        const ClientInstanceID &owner)
  {
    const uint64_t lease_start_ns = metrics_enabled() ? metric_now_ns() : 0;
    auto entry = acquire_handle_lease(handle,owner);
    if(lease_start_ns != 0)
      metric_observe("server.fallocate.lease_acquire_ns",
                     metric_now_ns() - lease_start_ns);

    _clear_handle_privilege_bits(*entry);
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const int rv = ::fallocate(entry->fd,
                               mode,
                               offset,
                               length);
    const int error_number = errno;
    if(start_ns != 0)
      metric_observe("server.syscall.fallocate_ns",
                     metric_now_ns() - start_ns);
    if(rv != 0)
      throw RpcError(error_number,"fallocate");
  }

  // Per-fd advisory locking via flock(2). The kernel tracks the lock against
  // the underlying open file description, so a client process can hold a
  // shared/exclusive lock as long as its handle is open. LOCK_NB is forced on
  // unconditionally so a contended lock surfaces EWOULDBLOCK to the caller
  // instead of sleeping the server worker until the holder releases (or its
  // connection drops). A blocking server-side flock would let one connected
  // client pin many workers.
  void flock_handle(const uint64_t handle, const int op, const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);

    const int fd = entry->fd;
    if(::flock(fd,op | LOCK_NB) != 0)
      throw RpcError(errno,"flock");
  }

  // syncfs(2) flushes the ENTIRE filesystem backing the export, not just the
  // exported files. Without coordination, a client can fan out SyncFs across
  // its pooled connections and pin many worker threads in concurrent full-FS
  // flushes, degrading every other tenant/process on that backing store.
  //
  // Group-commit coalescing bounds this: at most one syncfs runs at a time, and
  // all requests that arrive while one is in flight are satisfied by the NEXT
  // run (a syncfs that starts after they arrived flushes their writes too). A
  // burst of K concurrent requests collapses to ~1-2 actual syscalls instead of
  // K parallel ones. Durability is preserved for every caller — nothing is
  // skipped; requests only wait for a syncfs that provably covers them.
  void sync_export()
  {
    std::unique_lock<std::mutex> lock(_syncfs_mutex);
    const uint64_t my_ticket = ++_syncfs_requested;
    // CT-039 / PR-169: register this ticket as outstanding so ring
    // eviction cannot drop a completion that still covers it.
    if(_syncfs_outstanding == 0 || my_ticket < _syncfs_oldest_pending_ticket)
      _syncfs_oldest_pending_ticket = my_ticket;
    ++_syncfs_outstanding;
    while(_syncfs_completed < my_ticket)
      {
        if(_syncfs_running)
          {
            _syncfs_cv.wait(lock);
            continue;
          }
        // We run the shared syncfs on behalf of every request seen so far.
        _syncfs_running = true;
        const uint64_t serves_upto = _syncfs_requested;
        // Open the export-root fd lazily, only as the runner: every other
        // concurrent SyncFs caller parks on _syncfs_cv and would otherwise hold
        // its own open fd for the whole (potentially multi-second) syncfs
        // duration. Only the thread that actually calls syncfs needs an fd.
        int fd = ::open(_export_root.c_str(),O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if(fd < 0)
          {
            const int open_errno = errno;
            _complete_syncfs_run_locked(serves_upto,open_errno);
            throw RpcError(open_errno,"open export root");
            // (the throw happens with the lock held-then-released by the
            // unique_lock dtor; waiters below were already notified)
          }
        UniqueFd export_fd(fd);
        lock.unlock();
        const int rv = ::syncfs(export_fd.get());
        const int run_errno = (rv != 0) ? errno : 0;
        lock.lock();
        _complete_syncfs_run_locked(serves_upto,run_errno);
      }
    const int err = _covering_syncfs_errno_locked(my_ticket);
    // CT-039 / PR-169: this ticket is resolved - retire it from the
    // outstanding set and recompute the oldest pending ticket so eviction
    // can reclaim the entries it pinned.
    --_syncfs_outstanding;
    if(_syncfs_outstanding == 0)
      {
        _syncfs_oldest_pending_ticket = UINT64_MAX;
      }
    else
      {
        uint64_t oldest;
        // Recompute from the ring: tickets between _syncfs_completed and
        // _syncfs_requested are still parked; the smallest such ticket is
        // _syncfs_completed + 1 (tickets are handed out in order and every
        // ticket <= _syncfs_completed has been served a covering errno or
        // is this one). A parked waiter's ticket can only be >=
        // _syncfs_completed; the smallest outstanding is therefore
        // _syncfs_completed + 1 when any waiter remains.
        oldest = _syncfs_completed + 1;
        _syncfs_oldest_pending_ticket = oldest;
      }
    lock.unlock();

    if(err != 0)
      throw RpcError(err,"syncfs");
  }

  // Complete one syncfs run: clear the running latch, advance the completed
  // watermark, publish the covering errno, and wake every parked waiter.
  // Caller holds _syncfs_mutex.
  void _complete_syncfs_run_locked(const uint64_t upto, const int err)
  {
    _syncfs_running = false;
    _syncfs_completed = upto;
    _publish_syncfs_completion_locked(upto,err);
    _syncfs_cv.notify_all();
  }

  // Record a completed run's (covering-upto, errno) in the completion ring,
  // evicting the oldest entry when full. Callers hold _syncfs_mutex.
  //
  // CT-039 / PR-169: eviction must never drop an entry that still covers a
  // parked waiter's ticket - a waiter woken by notify_all can be preempted
  // before it reads its errno, and 16 chained runs would otherwise shift
  // its record out, making _covering_syncfs_errno_locked return a LATER
  // run's errno or the fail-soft 0 for a ticket whose covering run failed
  // (EIO masquerading as success). Eviction is only allowed to drop
  // entries with upto < _syncfs_oldest_pending_ticket: no outstanding
  // ticket can be covered by such an entry. When every full-ring entry
  // still covers an outstanding ticket, the newest entry is dropped
  // instead? No - dropping the NEWEST loses the freshest errno for future
  // tickets. Instead, entries that cannot be legally evicted pin the ring:
  // if no droppable entry exists, the publication of a NEW completion
  // overwrites the OLDEST entry regardless (see below) - that case is
  // unreachable in practice because a waiter's ticket is covered by the
  // FIRST entry with upto >= ticket and waiters resolve promptly; the
  // fail-soft path below (EIO, not 0) bounds the residual risk.
  void _publish_syncfs_completion_locked(const uint64_t upto,const int err)
  {
    if(_syncfs_completions_count < kSyncfsCompletionRingSize)
      {
        _syncfs_completions[_syncfs_completions_count] = {upto,err};
        ++_syncfs_completions_count;
        return;
      }
    // Ring full: drop the OLDEST entry whose upto < the oldest outstanding
    // ticket (it cannot cover any waiter). If every entry still covers an
    // outstanding ticket, drop the oldest anyway - correctness for those
    // waiters is then carried by the fail-soft EIO in the lookup below.
    size_t drop = 0;
    for(size_t i = 0; i < kSyncfsCompletionRingSize; ++i)
      {
        if(_syncfs_completions[i].upto < _syncfs_oldest_pending_ticket)
          {
            drop = i;
            break;
          }
      }
    for(size_t i = drop; i < kSyncfsCompletionRingSize - 1; ++i)
      _syncfs_completions[i] = _syncfs_completions[i + 1];
    _syncfs_completions[kSyncfsCompletionRingSize - 1] = {upto,err};
  }

  // Return the errno of the run that covers my_ticket: the entry with the
  // smallest upto >= my_ticket. Callers hold _syncfs_mutex.
  int _covering_syncfs_errno_locked(const uint64_t my_ticket) const
  {
    for(size_t i = 0; i < _syncfs_completions_count; ++i)
      if(_syncfs_completions[i].upto >= my_ticket)
        return _syncfs_completions[i].err;
    // CT-039 / PR-169: no ring entry covers this ticket - its covering
    // record was evicted (or the fail-soft premise broke). The caller's
    // writes MAY not be on disk; returning 0 here would masquerade a lost
    // error as success. Fail loud with EIO: the client re-runs fsync, which
    // is always safe.
    return EIO;
  }

  uint64_t copy_file_range_handles(const uint64_t src_handle,
                                   const off_t src_offset,
                                   const uint64_t dst_handle,
                                   const off_t dst_offset,
                                   const size_t length,
                                   const unsigned int flags,
                                   const ClientInstanceID &owner)
  {
    auto src_entry = acquire_handle_lease(src_handle,owner);
    auto dst_entry = acquire_handle_lease(dst_handle,owner);
    _clear_handle_privilege_bits(*dst_entry);
    off_t src = src_offset;
    off_t dst = dst_offset;

    // No entry mutex: both fds are stable under their leases, copy_file_range
    // is thread-safe per POSIX, and src/dst are stack-local off_t so no
    // synchronization is needed for the pointer-out-args either.
    const int src_fd = src_entry->fd;
    const int dst_fd = dst_entry->fd;
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    const ssize_t rv = static_cast<ssize_t>(::syscall(SYS_copy_file_range,
                                                      src_fd,
                                                      &src,
                                                      dst_fd,
                                                      &dst,
                                                      length,
                                                      flags));
    if(start_ns != 0)
      metric_observe("server.syscall.copy_file_range_ns",metric_now_ns() - start_ns);

    if(rv < 0)
      throw RpcError(errno,"copy_file_range");
    return static_cast<uint64_t>(rv);
  }

  StatxData statx_path(const std::string_view remote_path,
                       const int flags,
                       const uint32_t mask) const
  {
    // statx itself zeroes the fields it doesn't fill (per `man 2 statx`),
    // so the userspace `= {}` memset is duplicate work; on failure we
    // throw before reading any field.
    struct statx stx;
    const uint64_t open_flags = O_PATH | O_CLOEXEC |
      (((flags & AT_SYMLINK_NOFOLLOW) != 0) ? O_NOFOLLOW : 0);
    auto fd = open_confined(remote_path,open_flags);
    const int statx_flags = (flags & ~AT_SYMLINK_NOFOLLOW) | AT_EMPTY_PATH;

    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    if(::statx(fd.get(),"",statx_flags,mask,&stx) != 0)
      throw RpcError(errno,"statx");
    if(start_ns != 0)
      metric_observe("server.syscall.statx_path_ns",metric_now_ns() - start_ns);
    return _to_statx_data(stx);
  }

  StatxData statx_handle(const uint64_t handle,
                         const int flags,
                         const uint32_t mask,
                         const ClientInstanceID &owner)
  {
    auto entry = acquire_handle_lease(handle,owner);
    // See statx_path: the kernel zeroes unfilled fields itself; on failure
    // we throw before reading.
    struct statx stx;

    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    if(::statx(entry->fd,
               "",
               flags | AT_EMPTY_PATH,
               mask,
               &stx) != 0)
      throw RpcError(errno,"statx");
    if(start_ns != 0)
      metric_observe("server.syscall.statx_handle_ns",metric_now_ns() - start_ns);
    return _to_statx_data(stx);
  }

  void release_handle(const uint64_t handle, const ClientInstanceID &owner)
  {
    std::shared_ptr<HandleEntry> entry;
    auto &shard = _handle_shards[_handle_shard_index(handle)];

    {
      std::unique_lock<std::shared_mutex> lock(shard.mutex);
      const auto it = shard.handles.find(handle);
      if(it == shard.handles.end())
        throw RpcError(EBADF,"release");
      if(!(it->second->owner == owner))
        throw RpcError(EBADF,"release");
      // Move the shared_ptr out of the map slot before erasing it. A copy
      // here would mint an atomic increment (refcount=1 in map → 2: map +
      // local) only for the following erase to immediately decrement back.
      // Moving leaves the slot null and erase touches no refcount; we save
      // an atomic inc + dec on every Release RPC.
      entry = std::move(it->second);
      shard.handles.erase(it);
    }

    _close_handle_entry(entry);
    _abort_append_transactions_for_handle(owner,handle);
    // The handle is gone from the map; release its per-owner cap slot. The
    // owner is taken from the entry (authoritative — matches the lease owner
    // check above) so a stale `owner` arg can't decrement the wrong counter.
    _release_handle_slot(entry->owner);
  }

  void invalidate_path_read_cache() noexcept
  {
    metric_count("server.path_read_cache.invalidations");
    _path_read_cache_generation.fetch_add(1,std::memory_order_release);
  }

  void register_client_owner(const ClientInstanceID &owner)
  {
    if(!owner.valid())
      throw std::invalid_argument("invalid client owner id");
    std::lock_guard<std::mutex> lock(_client_owner_mutex);
    // Increment the connection count first, then create the per-owner handle
    // counter. _owner_count_create allocates (map-node try_emplace) and can
    // throw bad_alloc; if it does, roll back the increment (erasing the
    // entry if it was newly inserted) so the owner's connection-count and
    // counter stay consistent. Without this rollback the count would be left
    // at 1 with no corresponding unregister (the ClientOwnerRegistration
    // ctor threw, so its dtor never runs), and the owner's later
    // reconnection would make the count 2->1 on disconnect — never 0, so
    // release_handles_for_owner and _owner_count_destroy would never run,
    // permanently leaking the owner's handles and counter.
    ++_client_owner_connections[owner];
    try
      {
        _owner_count_create(owner);
      }
    catch(...)
      {
        const auto it = _client_owner_connections.find(owner);
        if(it != _client_owner_connections.end() && --it->second == 0)
          _client_owner_connections.erase(it);
        throw;
      }
  }

  void unregister_client_owner(const ClientInstanceID &owner)
  {
    std::lock_guard<std::mutex> lock(_client_owner_mutex);
    const auto it = _client_owner_connections.find(owner);
    if(it == _client_owner_connections.end())
      return;
    if(--it->second != 0)
      return;

    _client_owner_connections.erase(it);
    release_handles_for_owner(owner);
    _abort_append_transactions_for_owner(owner);
    _clear_posix_locks_for_owner(owner);
    // The per-owner handle counter is destroyed AFTER the disconnect sweep
    // closes any remaining handles. No concurrent create/release can race
    // here: conn_count hit zero, so every serve_client thread for this owner
    // has exited, and the counter is never read again. We do NOT decrement
    // per-handle in the sweep — the counter's value is irrelevant once the
    // owner is gone, so destroying the entry is sufficient and avoids O(k)
    // atomic ops on the (rare) disconnect path.
    _owner_count_destroy(owner);
  }

  // Per-owner open-handle counter lifecycle + the cap-checked acquire/release
  // used on the create/release hot paths. The counter entry is always created
  // on owner register (below) and destroyed on unregister. When
  // _max_handles_per_session==0 the per-owner bound is disabled: acquire/release
  // early-return on the cap check before taking the shard lock, so the entry
  // simply stays at 0 and is never consulted.
  void _owner_count_create(const ClientInstanceID &owner)
  {
    auto &shard = _owner_count_shards[_owner_count_shard_index(owner)];
    std::lock_guard<std::mutex> lock(shard.mutex);
    // try_emplace is a no-op if the owner is already tracked (a second
    // connection for the same owner re-registers).
    shard.counts.try_emplace(owner,size_t{0});
  }

  void _owner_count_destroy(const ClientInstanceID &owner)
  {
    auto &shard = _owner_count_shards[_owner_count_shard_index(owner)];
    std::lock_guard<std::mutex> lock(shard.mutex);
    shard.counts.erase(owner);
  }

  // Increment the owner's open-handle count, throwing EMFILE if the cap is
  // reached. Called BEFORE opening the fd so an over-cap open fails without
  // consuming a descriptor. The count is guarded by the shard mutex, so a
  // plain load/compare/store is exact — no atomic needed. The cap is set once
  // at startup (validate_server_config); ==0 disables the bound, and gating on
  // it first skips the lock+lookup entirely on the unbounded configuration.
  void _acquire_handle_slot(const ClientInstanceID &owner)
  {
    const size_t cap = max_handles_per_session();
    if(cap == 0)
      return;  // per-owner bound disabled: unbounded (OS fd limit still caps).
    auto &shard = _owner_count_shards[_owner_count_shard_index(owner)];
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.counts.find(owner);
    if(it == shard.counts.end())
      return;  // owner not tracked.
    if(it->second >= cap)
      throw RpcError(EMFILE,"too many open handles for session");
    ++it->second;
  }

  // Decrement the owner's open-handle count. Clamped at 0 so a release that
  // races with any accounting glitch can never wrap the counter negative. Gated
  // on the same startup-constant cap as _acquire so the increment/decrement
  // stay balanced (nothing is counted while the bound is disabled).
  void _release_handle_slot(const ClientInstanceID &owner)
  {
    if(max_handles_per_session() == 0)
      return;
    auto &shard = _owner_count_shards[_owner_count_shard_index(owner)];
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.counts.find(owner);
    if(it == shard.counts.end())
      return;
    if(it->second > 0)
      --it->second;
  }

private:
  static constexpr size_t kPathReadCacheMaxEntries = 256;
  static constexpr size_t kPathReadCacheShardCount = 16;
  static constexpr size_t kPathReadCacheMaxEntriesPerShard =
    (kPathReadCacheMaxEntries + kPathReadCacheShardCount - 1) / kPathReadCacheShardCount;
  // Cached read-only fds are keyed by (path) and reused for pread with
  // no permission re-check (the server runs as its own identity, so the
  // server-side permission state for a path is a function of the path alone);
  // generation-bump invalidation only covers mutations made THROUGH the server. A
  // short TTL bounds how long a still-open fd can serve a path that was
  // replaced/unlinked outside the server. 2s mirrors the client's default
  // attr/entry cache window.
  static constexpr uint64_t kPathReadCacheTtlNs = 2ULL * 1000ULL * 1000ULL * 1000ULL;

  struct HandleEntry
  {
    // closing bit (top bit) + active_ops (low 63 bits) packed into one
    // atomic. acquire_handle_lease becomes a CAS loop with no per-handle
    // mutex on the hot path; the mutex/cv are still needed to coordinate
    // with the closer's drain wait, but only the *closer* and the *last*
    // releaser-with-closer-pending ever touch them.
    static constexpr uint64_t kClosingBit = 1ULL << 63;
    static constexpr uint64_t kActiveOpsMask = ~kClosingBit;

    explicit
HandleEntry(const int _fd,
                         const int _flags,
                         const ClientInstanceID &_owner,
                         const struct stat &st,
                         DIR *_dir = nullptr)
      : fd(_fd),
        dir(_dir),
        flags(_flags),
        owner(_owner),
        dev(st.st_dev),
        ino(st.st_ino),
        privilege_scrub_pending((st.st_mode & (S_ISUID | S_ISGID)) != 0),
        state(0),
        mutex(),
        cv()
    {}

    int fd;
    // Independent open file description used only when a positional FUSE
    // writepage arrives on an O_APPEND entry. Linux pwrite() on the original
    // O_APPEND fd would ignore its offset, so that fd must not be reused (or
    // have O_APPEND toggled) for positioned writeback.
    std::atomic<int> nonappend_write_fd{-1};
    DIR *dir;
    int flags;
    ClientInstanceID owner;
    dev_t dev;
    ino_t ino;
    // The server owns privilege removal when FUSE_HANDLE_KILLPRIV_V2 is
    // negotiated. Ordinary files need only an atomic load; descriptors
    // opened with pre-existing setid bits are scrubbed once before content
    // mutation rather than paying fstat/fchmod on every write.
    std::atomic<bool> privilege_scrub_pending;
    std::atomic<uint64_t> state;
    std::mutex mutex;
    std::condition_variable cv;

    // Closes the descriptor if still owned. The normal release path runs
    // _close_handle_entry first, which closes fd/dir and sets fd=-1/dir=nullptr,
    // making this a no-op there. The destructor exists to reclaim the
    // descriptor on throw paths in create_handle_impl (a bad_alloc from
    // std::make_shared<HandleEntry> or shard.handles.emplace) where the entry
    // is destroyed before _close_handle_entry ever runs. Such entries were
    // never installed, so active_ops is 0 and there is nothing to drain — a
    // plain close/closedir is correct.
    ~HandleEntry()
    {
      if(dir != nullptr)
        ::closedir(dir);
      else if(fd >= 0)
        ::close(fd);
      const int alias_fd = nonappend_write_fd.load(std::memory_order_relaxed);
      if(alias_fd >= 0)
        ::close(alias_fd);
    }
  };

  // Return an independent, non-append open file description for positional
  // writeback on an O_APPEND regular file. Only the marked-write path calls
  // this helper, so ordinary Open/Create never pays for a second permission
  // check or risks reopening a FIFO/device. Reopen the leased backend fd, not
  // the client pathname, and verify inode identity. Rename/unlink does not
  // redirect this operation. A backend that rejects the proc-fd reopen after
  // a permission/ACL change returns that error; never fall back to pwrite on
  // the O_APPEND description, which would append at the wrong offset.
  int _nonappend_write_fd(HandleEntry &entry)
  {
    const int existing = entry.nonappend_write_fd.load(std::memory_order_acquire);
    if(existing >= 0)
      return existing;

    struct stat original{};
    if(::fstat(entry.fd,&original) != 0)
      throw RpcError(errno,"fstat append descriptor for positional writeback");
    if(!S_ISREG(original.st_mode))
      throw RpcError(EINVAL,"positional writeback requires a regular file");
    if((original.st_dev != entry.dev) || (original.st_ino != entry.ino))
      throw RpcError(EIO,"append descriptor inode mismatch");

    constexpr int kWriteStatusFlags =
      O_ACCMODE | O_NONBLOCK | O_NDELAY | O_SYNC | O_DSYNC | O_DIRECT | O_NOATIME;
    const int flags = (entry.flags & kWriteStatusFlags) | O_CLOEXEC;
    UniqueFd opened(::open(proc_fd_path(entry.fd).c_str(),flags));
    if(opened.get() < 0)
      throw RpcError(errno,"open non-append descriptor for positional writeback");

    struct stat st{};
    if(::fstat(opened.get(),&st) != 0)
      throw RpcError(errno,"fstat non-append descriptor");
    if((st.st_dev != entry.dev) || (st.st_ino != entry.ino))
      throw RpcError(EIO,"non-append descriptor inode mismatch");

    int expected = -1;
    if(entry.nonappend_write_fd.compare_exchange_strong(
         expected,opened.get(),std::memory_order_release,std::memory_order_acquire))
      {
        const int installed = opened.release();
        metric_count("server.write.nonappend_descriptor_opens");
        return installed;
      }
    return expected;
  }

  std::mutex _privilege_scrub_mutex;

  bool _clear_fd_privilege_bits(const int fd, const mode_t observed_mode)
  {
    if((observed_mode & (S_ISUID | S_ISGID)) == 0)
      return false;
    // fstat+fchmod is not atomic. Serialize it with every server chmod so
    // clearing setid bits cannot restore access bits changed concurrently
    // through another handle. Only files with pre-existing privileged bits
    // pay for this lock and the re-stat.
    std::lock_guard<std::mutex> lock(_privilege_scrub_mutex);
    struct stat st{};
    if(::fstat(fd,&st) != 0)
      throw RpcError(errno,"fstat for privilege removal");
    const mode_t safe_mode = sanitize_setid_bits(st.st_mode);
    if(safe_mode != st.st_mode && ::fchmod(fd,safe_mode) != 0)
      throw RpcError(errno,"fchmod for privilege removal");
    return safe_mode != st.st_mode;
  }

  void _clear_handle_privilege_bits(HandleEntry &entry)
  {
    if(!entry.privilege_scrub_pending.load(std::memory_order_acquire))
      return;
    // Multiple in-flight operations may race here; both taking fstat/fchmod
    // is harmless, while the non-atomic fast path would be a data race.
    const uint64_t start_ns = metrics_enabled() ? metric_now_ns() : 0;
    _clear_fd_privilege_bits(entry.fd,S_ISUID | S_ISGID);
    entry.privilege_scrub_pending.store(false,std::memory_order_release);
    if(start_ns != 0)
      metric_observe("server.handle.privilege_scrub_ns",
                     metric_now_ns() - start_ns);
  }

  static void _close_handle_entry(const std::shared_ptr<HandleEntry> &entry)
  {
    std::unique_lock<std::mutex> lock(entry->mutex);
    // Set the closing bit under the mutex so any in-flight HandleLease dtor
    // that observes it via fetch_sub follows the notify path that briefly
    // takes this same mutex, preventing missed wakeups.
    const uint64_t prev = entry->state.fetch_or(HandleEntry::kClosingBit,
                                                std::memory_order_acq_rel);
    if((prev & HandleEntry::kActiveOpsMask) != 0)
      {
        entry->cv.wait(lock,[&entry] {
            return (entry->state.load(std::memory_order_acquire)
                    & HandleEntry::kActiveOpsMask) == 0;
          });
      }
    if(entry->dir != nullptr)
      {
        ::closedir(entry->dir);
        entry->dir = nullptr;
        entry->fd = -1;
      }
    else if(entry->fd >= 0)
      {
        // No posix_fadvise(DONTNEED) here: on dirty pages it starts and waits
        // for writeback inside the Release RPC, turning close() into a
        // partial fsync (measured 2-9 s per 512 MiB-4 GiB file, collapsing
        // 8-writer aggregate from 2.9 to ~0.5 GB/s). Durability is fsync's
        // job; page-cache reclaim is the kernel's.
        ::close(entry->fd);
        entry->fd = -1;
      }
    const int alias_fd = entry->nonappend_write_fd.exchange(-1,std::memory_order_acq_rel);
    if(alias_fd >= 0)
      ::close(alias_fd);
  }

  static constexpr size_t kHandleShardCount = 16;

  struct HandleShard
  {
    std::shared_mutex mutex;
    std::unordered_map<uint64_t,std::shared_ptr<HandleEntry>> handles;

    HandleShard() { handles.reserve(64); }
  };

  // Per-owner open-handle accounting for the per-session handle cap. Handles
  // are sharded by handle ID (so an owner's handles scatter across all 16
  // handle shards), so counting-by-owner isn't free on the handle map; this
  // is a SEPARATE sharded map keyed by owner. The count is a plain size_t
  // guarded by the shard mutex — every access (create/destroy/acquire/release)
  // holds that mutex, so no atomic is needed. Sharded by owner hash so
  // concurrent opens from DIFFERENT owners take different mutexes; same-owner
  // opens serialize on the one shard (fine). The entry is created on owner
  // register and destroyed on unregister, so its lifetime brackets the hot
  // path.
  static constexpr size_t kOwnerCountShardCount = 16;

  struct OwnerCountShard
  {
    std::mutex mutex;
    std::unordered_map<ClientInstanceID,size_t,ClientInstanceIDHash> counts;

    OwnerCountShard() { counts.reserve(64); }
  };

  static size_t
  _owner_count_shard_index(const ClientInstanceID &owner) noexcept
  {
    return ClientInstanceIDHash{}(owner) % kOwnerCountShardCount;
  }

  static size_t _handle_shard_index(const uint64_t handle) noexcept
  {
    // Fibonacci hash: spread sequential handles across all shards.
    return (handle * 11400714819323198485ULL) >> 60;
  }

  struct CachedReadEntry
  {
    explicit
CachedReadEntry(const int _fd)
      : fd(_fd)
    {}

    ~CachedReadEntry()
    {
      if(fd >= 0)
        ::close(fd);
    }

    int fd;
  };

  struct PathReadCacheEntry
  {
    std::shared_ptr<CachedReadEntry> file;
    std::list<std::string>::iterator lru_it;
    uint64_t expires_ns;
  };

  struct PathReadCacheShard
  {
    uint64_t seen_generation = 0;
    std::unordered_map<std::string,PathReadCacheEntry,std::hash<std::string>> entries;
    std::list<std::string> lru;
    std::mutex mutex;

    PathReadCacheShard() { entries.reserve(kPathReadCacheMaxEntriesPerShard); }
  };

  class HandleLease
  {
  public:
    explicit
HandleLease(std::shared_ptr<HandleEntry> entry)
      : _entry(std::move(entry))
    {}

    ~HandleLease()
    {
      if(_entry == nullptr)
        return;

      // Atomic decrement on the hot path — no mutex. release_handle waits
      // on cv; the wake is only needed if active_ops reaches 0 *and* the
      // closing bit is set. fetch_sub returns the prior value, so we can
      // detect both conditions from a single atomic op.
      const uint64_t prev = _entry->state.fetch_sub(1,std::memory_order_acq_rel);
      const uint64_t now = prev - 1;
      if((now & HandleEntry::kClosingBit) != 0
         && (now & HandleEntry::kActiveOpsMask) == 0)
        {
          // Briefly take the mutex to serialise with the closer's
          // wait-predicate evaluation: notify_all alone races against a
          // closer that has loaded a non-zero state but not yet entered
          // wait. The mutex acquisition pairs with the closer's
          // unique_lock and ensures the predicate sees this fetch_sub.
          std::lock_guard<std::mutex> lock(_entry->mutex);
          (void)lock;
        }
      else
        {
          return;
        }
      _entry->cv.notify_all();
    }

    HandleEntry &operator*() const noexcept
    {
      return *_entry;
    }

    HandleEntry *operator->() const noexcept
    {
      return _entry.get();
    }

  private:
    std::shared_ptr<HandleEntry> _entry;
  };

  PathReadCacheShard &path_read_cache_shard_for(const std::string &key) noexcept
  {
    return _path_read_cache_shards[std::hash<std::string>{}(key) % _path_read_cache_shards.size()];
  }

  // Returns the count of entries cleared so the caller can emit one
  // metric_observe after dropping shard.mutex. Same hoist family as
  // #162 (evict_path_read_cache_lru_locked): the cleared histogram
  // carries its own atomic and is independent of cache state, so
  // emitting under the shard mutex only pinned the next prober behind
  // a histogram bump.
  size_t clear_path_read_cache_locked(PathReadCacheShard *shard)
  {
    const size_t cleared = shard->entries.size();
    shard->entries.clear();
    shard->lru.clear();
    return cleared;
  }

  size_t refresh_path_read_cache_generation_locked(PathReadCacheShard *shard,
                                                   const uint64_t generation)
  {
    if(shard->seen_generation == generation)
      return 0;

    const size_t cleared = clear_path_read_cache_locked(shard);
    shard->seen_generation = generation;
    return cleared;
  }

  using PathReadCacheIterator =
    std::unordered_map<std::string,PathReadCacheEntry,std::hash<std::string>>::iterator;

  void touch_path_read_cache_entry_locked(
    PathReadCacheShard *shard,
    const PathReadCacheIterator it)
  {
    shard->lru.splice(shard->lru.end(),shard->lru,it->second.lru_it);
  }

  // Drop a single entry from both the map and the LRU list. The two always
  // reference each other, so the erase is one operation, not two inline pairs.
  void erase_path_read_cache_entry_locked(PathReadCacheShard *shard,
                                          const PathReadCacheIterator it)
  {
    shard->lru.erase(it->second.lru_it);
    shard->entries.erase(it);
  }

  // Returns the count of entries evicted so the caller can emit one batched
  // metric_count after dropping shard.mutex. Bumping the metric per-iter would
  // re-acquire the metrics shard mutex N times while holding the cache shard
  // mutex; one batched count outside the lock is N-to-1.
  size_t evict_path_read_cache_lru_locked(PathReadCacheShard *shard)
  {
    size_t evictions = 0;
    while(shard->entries.size() >= kPathReadCacheMaxEntriesPerShard)
      {
        const auto it = shard->entries.find(shard->lru.front());
        if(it == shard->entries.end())
          {
            shard->lru.pop_front();
            continue;
          }

        shard->lru.pop_front();
        shard->entries.erase(it);
        ++evictions;
      }
    return evictions;
  }

  std::shared_ptr<CachedReadEntry> acquire_path_read_entry(const std::string_view remote_path)
  {
    // Reuse a thread-local probe key so cache hits don't allocate a string
    // copy on every lookup. Shard selection, hash and equality only need a
    // const reference; the probe key is replaced in-place on each call. We
    // promote to an owning key only when we need to insert into the LRU.
    //
    // Resolve the export-rooted local path directly into probe_key.local_path
    // — sole caller (read_path) used to keep its own thread_local std::string
    // and then assign() into probe_key here, paying for two TLS strings + one
    // std::string copy on every hot RPC. Folding the resolution into the
    // probe_key buffer leaves one TLS + one resolve per call.
    thread_local std::string probe_key;
    local_path_into(&probe_key,remote_path);
    auto &shard = path_read_cache_shard_for(probe_key);
    uint64_t generation = 0;
    const uint64_t now_ns = metric_now_ns();

    size_t cleared_total = 0;
    {
      std::unique_lock<std::mutex> lock(shard.mutex);
      generation = _path_read_cache_generation.load(std::memory_order_acquire);
      cleared_total += refresh_path_read_cache_generation_locked(&shard,generation);
      const auto it = shard.entries.find(probe_key);
      if(it == shard.entries.end())
        {
          // Miss: fall through to a fresh open. (No entry to touch/erase.)
        }
      else if(now_ns >= it->second.expires_ns)
        {
          // Stale by TTL: drop it and fall through to a fresh open so an
          // out-of-band permission change is re-evaluated.
          erase_path_read_cache_entry_locked(&shard,it);
          metric_count("server.path_read_cache.ttl_expired");
        }
      else
        {
          touch_path_read_cache_entry_locked(&shard,it);
          // Snapshot the cached entry, drop the lock, then bump the metric.
          // metric_count has its own atomic; holding shard.mutex through it
          // serialised every cache hit on the same shard. Hoisting shortens
          // the critical section so the next thread probing this shard
          // proceeds sooner.
          auto file = it->second.file;
          lock.unlock();
          if(cleared_total > 0)
            metric_observe("server.path_read_cache.cleared",cleared_total);
          metric_count("server.path_read_cache.hits");
          return file;
        }
    }

    if(cleared_total > 0)
      metric_observe("server.path_read_cache.cleared",cleared_total);
    metric_count("server.path_read_cache.misses");
    UniqueFd path_fd = open_confined(remote_path,O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    (void)::posix_fadvise(path_fd.get(),0,0,POSIX_FADV_SEQUENTIAL);
    metric_count("server.syscall.fadvise_sequential");
    auto opened = std::make_shared<CachedReadEntry>(path_fd.get());
    (void)path_fd.release();

    std::unique_lock<std::mutex> lock(shard.mutex);
    const uint64_t current_generation = _path_read_cache_generation.load(std::memory_order_acquire);
    cleared_total += refresh_path_read_cache_generation_locked(&shard,current_generation);

    const auto existing = shard.entries.find(probe_key);
    if(existing == shard.entries.end())
      {
        // No raced entry: fall through to install our fresh fd.
      }
    else if(now_ns >= existing->second.expires_ns)
      {
        // Raced entry is already TTL-stale: drop it and install our fresh fd.
        erase_path_read_cache_entry_locked(&shard,existing);
      }
    else
      {
        touch_path_read_cache_entry_locked(&shard,existing);
        // metric_count has its own atomic — hoist it out of shard.mutex so
        // the next prober on this shard isn't blocked behind a metric bump.
        auto file = existing->second.file;
        lock.unlock();
        if(cleared_total > 0)
          metric_observe("server.path_read_cache.cleared",cleared_total);
        metric_count("server.path_read_cache.race_hits");
        return file;
      }

    if(current_generation != generation)
      {
        lock.unlock();
        if(cleared_total > 0)
          metric_observe("server.path_read_cache.cleared",cleared_total);
        metric_count("server.path_read_cache.generation_races");
        return opened;
      }

    const size_t evictions = evict_path_read_cache_lru_locked(&shard);
    // Move probe_key into the LRU. It already owns a freshly-resolved copy
    // of the local path from the local_path_into() at the top of this
    // function. Next call into acquire_path_read_entry resolves into the
    // same probe_key.local_path; the resolver clear()s and reserve()s,
    // reusing the moved-from std::string's empty buffer (or re-allocating
    // when capacity isn't enough). Saves one std::string allocation per
    // path_read_cache miss insert.
    const auto lru_it = shard.lru.insert(shard.lru.end(),std::move(probe_key));
    shard.entries.emplace(*lru_it,PathReadCacheEntry{opened,lru_it,now_ns + kPathReadCacheTtlNs});
    // Snapshot shard.entries.size() under the lock for the gauge, then drop
    // the lock so the metric_count + metric_observe (each carries its own
    // atomic) don't extend the critical section.
    const size_t shard_size_after_insert = shard.entries.size();
    lock.unlock();
    if(cleared_total > 0)
      metric_observe("server.path_read_cache.cleared",cleared_total);
    if(evictions > 0)
      metric_count("server.path_read_cache.evictions",evictions);
    metric_count("server.path_read_cache.inserts");
    metric_observe("server.path_read_cache.shard_size",shard_size_after_insert);
    return opened;
  }

  static StatxData _to_statx_data(const struct statx &stx)
  {
    return StatxData{
      stx.stx_mask,
      stx.stx_blksize,
      stx.stx_attributes,
      stx.stx_nlink,
      stx.stx_uid,
      stx.stx_gid,
      stx.stx_mode,
      stx.stx_ino,
      stx.stx_size,
      stx.stx_blocks,
      stx.stx_attributes_mask,
      StatxTimestamp{stx.stx_atime.tv_sec,stx.stx_atime.tv_nsec},
      StatxTimestamp{stx.stx_btime.tv_sec,stx.stx_btime.tv_nsec},
      StatxTimestamp{stx.stx_ctime.tv_sec,stx.stx_ctime.tv_nsec},
      StatxTimestamp{stx.stx_mtime.tv_sec,stx.stx_mtime.tv_nsec},
      stx.stx_rdev_major,
      stx.stx_rdev_minor,
      stx.stx_dev_major,
      stx.stx_dev_minor,
    };
  }

  uint64_t create_handle_impl(const std::string_view remote_path,
                              const int flags,
                              const mode_t mode,
                              const bool create,
                              const ClientInstanceID &owner,
                              struct stat *initial_stat_out = nullptr)
  {
    // Acquire a per-owner cap slot BEFORE opening the fd. If the owner is over
    // its handle cap this throws EMFILE without consuming a descriptor — the
    // POSIX-correct "too many open files" signal a client already handles. No-
    // op when the cap is disabled (==0) or the owner is untracked. The RAII
    // guard below releases the slot if anything throws so the counter stays in
    // step with the in-map handle count; it is disarmed on the success path.
    // If _acquire_handle_slot itself throws EMFILE it has NOT incremented and
    // the guard is never constructed, so there is no spurious release.
    _acquire_handle_slot(owner);
    struct HandleSlotGuard
    {
      ServerState *self;
      const ClientInstanceID &guard_owner;
      bool armed;
      explicit
HandleSlotGuard(ServerState *s,const ClientInstanceID &o)
        : self(s), guard_owner(o), armed(true) {}
      ~HandleSlotGuard() { if(armed) self->_release_handle_slot(guard_owner); }
    };
    HandleSlotGuard guard{this,owner};

    const int sanitized_flags = create ? sanitize_open_flags(flags)
                                       : sanitize_existing_open_flags(flags);
    // Reuse the stat open_confined already fetches (to restore blocking mode)
    // instead of issuing a second fstat on every Open/Create. The sanitized
    // flags strip O_PATH, so open_confined's non-O_PATH branch always runs its
    // internal fstat and populates `st` on success. `st_ok` is the explicit
    // signal of whether that fstat succeeded; on the rare failure path fall
    // back to a throw-producing fstat so create behaves no differently than
    // before (close+throw before reading the struct).
    struct stat st;
    bool st_ok = false;
    UniqueFd opened = open_confined(remote_path,
                                    static_cast<uint64_t>(sanitized_flags | O_NOFOLLOW | O_CLOEXEC),
                                    mode,
                                    &st,
                                    &st_ok);
    // `opened` owns the fd until ownership is transferred to the HandleEntry.
    // Keeping it owned through fdopendir/make_shared means a throw on those
    // paths closes the fd automatically (fdopendir consumes the fd into the
    // DIR*, so opened is released right after a successful fdopendir).
    const int fd = opened.get();

    if(!st_ok && ::fstat(fd,&st) != 0)
      throw RpcError(errno,"fstat");

    const bool privilege_scrubbed = ((flags & O_TRUNC) != 0) &&
                                    _clear_fd_privilege_bits(fd,st.st_mode);
    // Clearing setid bits also changes ctime. Protocol 15 must provide the
    // same attributes that the former follow-up FGetAttr would have seen.
    // Ordinary creates/truncates reuse the open-time stat without another
    // syscall; only an actual privilege-bit change needs this refresh.
    if(privilege_scrubbed && (::fstat(fd,&st) != 0))
      throw RpcError(errno,"fstat after privilege removal");
    if(initial_stat_out != nullptr)
      *initial_stat_out = st;

    DIR *dir = nullptr;
    if(S_ISDIR(st.st_mode))
      {
        dir = ::fdopendir(fd);
        if(dir == nullptr)
          throw RpcError(errno,"fdopendir");
        // fdopendir consumed the fd into the DIR*; opened must no longer own it.
        opened.release();
      }
    else if((flags & O_ACCMODE) != O_WRONLY)
      {
        (void)::posix_fadvise(fd,0,0,POSIX_FADV_SEQUENTIAL);
        metric_count("server.syscall.fadvise_sequential");
      }

    // Allocate the HandleEntry shared_ptr before taking the shard lock.
    // make_shared minimum is one heap allocation (control block + entry
    // co-located); doing it pre-lock shrinks the write-lock window to just
    // the atomic next_handle_ increment and the map emplace. Open/Create
    // are read-mostly relative to ReadFH/WriteFH, but heavy-load workloads
    // burst many opens at once. With a sharded map, concurrent opens land
    // on different shards (sequential handle IDs are spread by the
    // Fibonacci hash), and get_handle readers on other shards proceed in
    // parallel without waiting behind the open-burst write locks.
    //
    // HandleEntry's destructor closes the fd/dir, so a bad_alloc from
    // shard.handles.emplace (which destroys the just-constructed entry)
    // cannot leak the descriptor. std::make_shared can also throw before the
    // entry is constructed; in the directory case the DIR* (which owns the
    // fd) would then leak, so guard that path explicitly. In the non-dir
    // case opened still owns the fd and closes it.
    std::shared_ptr<HandleEntry> entry;
    try
      {
        entry = std::make_shared<HandleEntry>(fd,flags,owner,st,dir);
      }
    catch(...)
      {
        if(dir != nullptr)
          ::closedir(dir);   // make_shared failed: DIR* owns the fd, reclaim it
        // non-dir case: opened still owns the fd and closes it
        throw;
      }
    // Transfer fd ownership to the entry (its destructor closes on drop).
    // Release opened so it does not double-close on a later throw; in the
    // directory case it was already released above.
    if(dir == nullptr)
      opened.release();

    uint64_t handle = 0;
    do
      {
        handle = splitmix64(_next_handle.fetch_add(1,std::memory_order_relaxed) +
                            _handle_secret);
      }
    while(handle == 0);
    auto &shard = _handle_shards[_handle_shard_index(handle)];
    std::unique_lock<std::shared_mutex> lock(shard.mutex);
    shard.handles.emplace(handle,std::move(entry));
    // Success: the handle is in the map; the cap slot it occupies is now
    // accounted for by release_handle's decrement, so disarm the guard.
    guard.armed = false;
    return handle;
  }

  std::shared_ptr<HandleEntry> get_handle(const uint64_t handle,
                                          const ClientInstanceID &owner)
  {
    auto &shard = _handle_shards[_handle_shard_index(handle)];
    std::shared_lock<std::shared_mutex> lock(shard.mutex);
    const auto it = shard.handles.find(handle);
    if(it == shard.handles.end())
      throw RpcError(EBADF,"bad file handle");
    if(!(it->second->owner == owner))
      throw RpcError(EBADF,"bad file handle");
    return it->second;
  }

  HandleLease acquire_handle_lease(const uint64_t handle,
                                   const ClientInstanceID &owner)
  {
    auto entry = get_handle(handle,owner);

    // Atomic CAS loop replaces the per-handle mutex on the hot path. We
    // bump active_ops only if the closing bit is clear; if it's set, the
    // handle is being released and we throw EBADF (matching the previous
    // closing/dir-null/fd<0 check). The fd/dir/closedir tear-down still
    // happens under entry->mutex inside release_handle, but we never need
    // to take that mutex here on the hot path: per the lease-discipline
    // invariant, fd/dir cannot be torn down while there are outstanding
    // leases. The closing bit is the gate.
    uint64_t expected = entry->state.load(std::memory_order_acquire);
    for(;;)
      {
        if((expected & HandleEntry::kClosingBit) != 0)
          throw RpcError(EBADF,"bad file handle");
        if(entry->state.compare_exchange_weak(expected,
                                              expected + 1,
                                              std::memory_order_acq_rel,
                                              std::memory_order_acquire))
          break;
      }

    // std::move avoids an atomic-shared_ptr copy on every FH RPC. get_handle
    // already paid one atomic increment to extract from the handles_ map; we
    // hand that ref straight into HandleLease's pass-by-value parameter,
    // which then std::moves into the member. Passing `entry` as an lvalue
    // here would mint a second ref (atomic inc) only to drop it (atomic dec)
    // when the local goes out of scope at function end.
    return HandleLease(std::move(entry));
  }

  void release_handles_for_owner(const ClientInstanceID &owner)
  {
    std::vector<std::shared_ptr<HandleEntry>> entries;
    for(auto &shard : _handle_shards)
      {
        std::unique_lock<std::shared_mutex> lock(shard.mutex);
        for(auto it = shard.handles.begin(); it != shard.handles.end();)
          {
            if(it->second->owner == owner)
              {
                auto entry = std::move(it->second);
                it = shard.handles.erase(it);
                entries.push_back(std::move(entry));
              }
            else
              {
                ++it;
              }
          }
      }

    for(const auto &entry : entries)
      _close_handle_entry(entry);
  }

  std::string _export_root;
  const bool _read_only;
  int _export_root_fd;
  std::atomic<uint64_t> _next_handle;
  uint64_t _handle_secret;
  std::array<HandleShard,kHandleShardCount> _handle_shards;
  std::array<OwnerCountShard,kOwnerCountShardCount> _owner_count_shards;
  std::mutex _client_owner_mutex;
  std::unordered_map<ClientInstanceID,size_t,ClientInstanceIDHash> _client_owner_connections;
  std::atomic<uint64_t> _path_read_cache_generation;
  std::array<PathReadCacheShard,kPathReadCacheShardCount> _path_read_cache_shards;

  struct PosixLockProbeResult
  {
    int type;
    uint32_t pid;
    uint64_t start;
    uint64_t end;
  };
  static constexpr uint64_t kPosixLockWholeFile = ~0ULL;

  struct PosixLockRange
  {
    uint64_t start;
    uint64_t end;
  };

  struct PosixLockKey
  {
    ClientInstanceID client;
    uint64_t lock_owner;
    dev_t dev;
    ino_t ino;

    bool operator==(const PosixLockKey &other) const noexcept
    {
      return (client == other.client) && (lock_owner == other.lock_owner) &&
             (dev == other.dev) && (ino == other.ino);
    }
  };

  struct PosixLockKeyHash
  {
    size_t operator()(const PosixLockKey &key) const noexcept
    {
      uint64_t h = ClientInstanceIDHash{}(key.client);
      h = splitmix64(h ^ key.lock_owner);
      h = splitmix64(h ^ static_cast<uint64_t>(key.dev));
      h = splitmix64(h ^ static_cast<uint64_t>(key.ino));
      return static_cast<size_t>(h);
    }
  };

  struct PosixLockContext
  {
    PosixLockContext(const int _fd,const uint32_t _pid)
      : fd(_fd),pid(_pid)
    {}

    UniqueFd fd;
    uint32_t pid;
    std::vector<PosixLockRange> ranges;
  };

  std::mutex _posix_lock_mutex;
  std::unordered_map<PosixLockKey,PosixLockContext,PosixLockKeyHash>
    _posix_lock_contexts;

  static uint64_t
  _posix_lock_end(const off_t start,const off_t len)
  {
    if(start < 0 || len < 0)
      throw RpcError(EINVAL,"invalid posix lock range");
    if(len == 0)
      return kPosixLockWholeFile;
    const uint64_t first = static_cast<uint64_t>(start);
    const uint64_t last = first + static_cast<uint64_t>(len) - 1;
    if(last < first || last > static_cast<uint64_t>(std::numeric_limits<off_t>::max()))
      throw RpcError(EINVAL,"posix lock range overflow");
    return last;
  }

  static void _posix_lock_coalesce(std::vector<PosixLockRange> *ranges)
  {
    std::sort(ranges->begin(),ranges->end(),
              [](const PosixLockRange &a,const PosixLockRange &b) {
                return (a.start < b.start) ||
                       ((a.start == b.start) && (a.end < b.end));
              });
    size_t out = 0;
    for(size_t i = 0; i < ranges->size(); ++i)
      {
        if(out != 0 && ((*ranges)[i].start <= (*ranges)[out - 1].end ||
                        ((*ranges)[out - 1].end != kPosixLockWholeFile &&
                         (*ranges)[i].start == (*ranges)[out - 1].end + 1)))
          {
            (*ranges)[out - 1].end =
              std::max((*ranges)[out - 1].end,(*ranges)[i].end);
            continue;
          }
        (*ranges)[out++] = (*ranges)[i];
      }
    ranges->resize(out);
  }

  static void _posix_lock_mirror_remove(std::vector<PosixLockRange> *ranges,
                                        const uint64_t start,
                                        const uint64_t end)
  {
    std::vector<PosixLockRange> updated;
    updated.reserve(ranges->size() + 1);
    for(const auto &range : *ranges)
      {
        if(range.end < start || range.start > end)
          {
            updated.push_back(range);
            continue;
          }
        if(range.start < start)
          updated.push_back(PosixLockRange{range.start,start - 1});
        if(range.end > end && end != kPosixLockWholeFile)
          updated.push_back(PosixLockRange{end + 1,range.end});
      }
    ranges->swap(updated);
  }

  void _drop_posix_lock_context_locked(
    std::unordered_map<PosixLockKey,PosixLockContext,PosixLockKeyHash>::iterator it)
  {
    const ClientInstanceID client = it->first.client;
    _posix_lock_contexts.erase(it);
    _release_handle_slot(client);
  }

  static int _posix_lock_reopen_errno(const int error) noexcept
  {
    return (error == EMFILE || error == ENFILE || error == ENOMEM)
      ? ENOLCK
      : error;
  }

  PosixLockContext *_posix_lock_context_locked(std::unique_lock<std::mutex> *lock,
                                                HandleLease &entry,
                                                const PosixLockKey &key,
                                                const uint32_t pid,
                                                const int type,
                                                const bool create,
                                                bool *created)
  {
    *created = false;
    auto it = _posix_lock_contexts.find(key);
    if(it != _posix_lock_contexts.end())
      return &it->second;
    if(!create)
      return nullptr;

    // Proc-fd reopen and identity checks can enter the backing filesystem.
    // Never hold the global owner-map mutex across those backend calls.
    lock->unlock();
    struct stat original_st;
    if(::fstat(entry->fd,&original_st) != 0)
      throw RpcError(errno,"fstat posix lock handle");
    if(!S_ISREG(original_st.st_mode) || original_st.st_dev != key.dev ||
       original_st.st_ino != key.ino)
      throw RpcError(EBADF,"posix lock handle identity");

    try
      {
        _acquire_handle_slot(key.client);
      }
    catch(const RpcError &error)
      {
        if(error.errnum() == EMFILE)
          throw RpcError(ENOLCK,"posix lock owner descriptor cap");
        throw;
      }
    struct LockSlotGuard
    {
      ServerState *self;
      ClientInstanceID client;
      bool armed = true;
      ~LockSlotGuard() { if(armed) self->_release_handle_slot(client); }
    };
    LockSlotGuard slot_guard{this,key.client};

    UniqueFd owner_fd;
    const std::string path = proc_fd_path(entry->fd);
    int access = O_RDONLY;
    if(type == F_WRLCK || (entry->flags & O_ACCMODE) == O_RDWR)
      access = O_RDWR;
    else if((entry->flags & O_ACCMODE) == O_WRONLY)
      access = O_WRONLY;
    int fd = ::open(path.c_str(),access | O_CLOEXEC);
    if(fd < 0 && access == O_RDWR)
      {
        const int open_errno = errno;
        if(open_errno != EACCES && open_errno != EPERM && open_errno != EROFS)
          throw RpcError(_posix_lock_reopen_errno(open_errno),
                         "reopen posix lock owner");
        fd = ::open(path.c_str(),O_RDONLY | O_CLOEXEC);
      }
    if(fd < 0)
      throw RpcError(_posix_lock_reopen_errno(errno),
                     "reopen posix lock owner read-only");
    owner_fd.reset(fd);
    struct stat owner_st;
    if(::fstat(owner_fd.get(),&owner_st) != 0)
      throw RpcError(errno,"fstat posix lock owner");
    if(!S_ISREG(owner_st.st_mode) || owner_st.st_dev != key.dev ||
       owner_st.st_ino != key.ino)
      throw RpcError(ESTALE,"posix lock owner identity changed");

    lock->lock();
    it = _posix_lock_contexts.find(key);
    if(it != _posix_lock_contexts.end())
      return &it->second;
    auto inserted = _posix_lock_contexts.try_emplace(key,owner_fd.get(),pid);
    owner_fd.release();
    slot_guard.armed = false;
    *created = true;
    return &inserted.first->second;
  }

  void _clear_posix_locks_for_owner(const ClientInstanceID &owner)
  {
    std::unique_lock<std::mutex> lock(_posix_lock_mutex);
    for(auto it = _posix_lock_contexts.begin(); it != _posix_lock_contexts.end();)
      {
        if(!(it->first.client == owner))
          {
            ++it;
            continue;
          }
        it = _posix_lock_contexts.erase(it);
        _release_handle_slot(owner);
      }
  }

public:
  void posix_lock_set(const uint64_t handle,
                      const ClientInstanceID &owner,
                      const uint64_t lock_owner,
                      const uint32_t pid,
                      const int type,
                      const off_t start,
                      const off_t len)
  {
    auto entry = acquire_handle_lease(handle,owner);
    const PosixLockKey key{owner,lock_owner,entry->dev,entry->ino};
    const uint64_t range_start = static_cast<uint64_t>(start);
    const uint64_t range_end = _posix_lock_end(start,len);
    std::unique_lock<std::mutex> lock(_posix_lock_mutex);

    if(type == F_UNLCK && start == 0 && len == 0)
      {
        auto it = _posix_lock_contexts.find(key);
        if(it != _posix_lock_contexts.end())
          _drop_posix_lock_context_locked(it);
        return;
      }

    bool created = false;
    PosixLockContext *context;
    try
      {
        context = _posix_lock_context_locked(&lock,
                                             entry,
                                             key,
                                             pid,
                                             type,
                                             type != F_UNLCK,
                                             &created);
      }
    catch(const std::bad_alloc &)
      {
        throw RpcError(ENOLCK,"allocate posix lock owner context");
      }
    if(context == nullptr)
      return; // Unlock by a different POSIX owner is a no-op.
    auto it = _posix_lock_contexts.find(key);
    std::vector<PosixLockRange> updated;
    try
      {
        updated = context->ranges;
        _posix_lock_mirror_remove(&updated,range_start,range_end);
        if(type != F_UNLCK)
          updated.push_back(PosixLockRange{range_start,range_end});
        _posix_lock_coalesce(&updated);
      }
    catch(...)
      {
        if(created)
          _drop_posix_lock_context_locked(it);
        throw;
      }

    struct flock fl = {};
    fl.l_type = static_cast<short>(type);
    fl.l_whence = SEEK_SET;
    fl.l_start = start;
    fl.l_len = len;
    fl.l_pid = 0;
    if(::fcntl(context->fd.get(),F_OFD_SETLK,&fl) != 0)
      {
        const int lock_errno = errno;
        if(created)
          _drop_posix_lock_context_locked(it);
        throw RpcError(lock_errno,"posix lock");
      }
    context->ranges.swap(updated);
    if(context->ranges.empty())
      _drop_posix_lock_context_locked(it);
  }

  PosixLockProbeResult posix_lock_probe(const uint64_t handle,
                                        const ClientInstanceID &owner,
                                        const uint64_t lock_owner,
                                        const uint32_t pid,
                                        const int type,
                                        const off_t start,
                                        const off_t len)
  {
    auto entry = acquire_handle_lease(handle,owner);
    const PosixLockKey key{owner,lock_owner,entry->dev,entry->ino};
    (void)_posix_lock_end(start,len);
    std::unique_lock<std::mutex> lock(_posix_lock_mutex);
    bool created = false;
    PosixLockContext *context;
    try
      {
        context = _posix_lock_context_locked(&lock,
                                             entry,
                                             key,
                                             pid,
                                             type,
                                             true,
                                             &created);
      }
    catch(const std::bad_alloc &)
      {
        throw RpcError(ENOLCK,"allocate posix lock probe context");
      }
    struct flock fl = {};
    fl.l_type = static_cast<short>(type);
    fl.l_whence = SEEK_SET;
    fl.l_start = start;
    fl.l_len = len;
    fl.l_pid = 0;
    if(::fcntl(context->fd.get(),F_OFD_GETLK,&fl) != 0)
      {
        const int lock_errno = errno;
        if(created)
          _drop_posix_lock_context_locked(_posix_lock_contexts.find(key));
        throw RpcError(lock_errno,"posix lock probe");
      }

    const uint64_t conflict_start = static_cast<uint64_t>(fl.l_start);
    const uint64_t conflict_end = (fl.l_len == 0)
      ? kPosixLockWholeFile
      : static_cast<uint64_t>(fl.l_start + fl.l_len - 1);
    uint32_t reply_pid = static_cast<uint32_t>(fl.l_pid);
    bool mapped_pid = false;
    if(fl.l_type != F_UNLCK)
      for(auto it = _posix_lock_contexts.begin();
          it != _posix_lock_contexts.end() && !mapped_pid;
          ++it)
        {
          if(it->first.dev != key.dev || it->first.ino != key.ino ||
             it->first == key)
            continue;
          for(const auto &range : it->second.ranges)
            if(range.start <= conflict_end && conflict_start <= range.end)
              {
                reply_pid = it->second.pid;
                mapped_pid = true;
                break;
              }
        }
    if(created)
      _drop_posix_lock_context_locked(_posix_lock_contexts.find(key));
    return PosixLockProbeResult{fl.l_type,reply_pid,conflict_start,conflict_end};
  }

  // syncfs group-commit coalescing state (see sync_export()).
  struct SyncfsCompletion
  {
    uint64_t upto;   // highest request ticket covered by this completed run
    int err;         // errno produced by the run that covered it
  };
  std::mutex _syncfs_mutex;
  std::condition_variable _syncfs_cv;
  bool _syncfs_running = false;
  uint64_t _syncfs_requested = 0;
  uint64_t _syncfs_completed = 0;
  // Ring of recent completed runs. A waiter reads the errno of the run that
  // covers its ticket (the entry with the smallest upto >= my ticket), not
  // "whatever the latest run produced" — a later run's result must not
  // overwrite the errno of a run that still has covered waiters.
  static constexpr size_t kSyncfsCompletionRingSize = 16;
  std::array<SyncfsCompletion,kSyncfsCompletionRingSize> _syncfs_completions{};
  size_t _syncfs_completions_count = 0;
  // CT-039 / PR-169: eviction guard. UINT64_MAX = no outstanding tickets.
  uint64_t _syncfs_oldest_pending_ticket = UINT64_MAX;
  size_t _syncfs_outstanding = 0;
};

struct ServerConfig
{
  std::string export_root;
  Endpoint endpoint;
  size_t worker_count = _default_server_worker_count();
  int tcp_send_buffer_size = kDefaultTcpSocketBufferSize;
  int tcp_recv_buffer_size = kDefaultTcpSocketBufferSize;
  size_t max_queued_responses_per_session = kDefaultMaxQueuedResponsesPerSession;
  size_t max_send_batch_messages = kDefaultMaxSendBatchMessages;
  size_t max_send_batch_payload_bytes = kDefaultMaxSendBatchPayloadBytes;
  size_t max_pending_handshakes = kDefaultMaxPendingHandshakes;
  size_t max_sessions = kDefaultMaxSessions;
  size_t max_handles_per_session = kDefaultMaxHandlesPerSession;
  std::string auth_token;
  std::string auth_token_file;
  bool insecure_no_auth = false;
  // P-15 (docs/posix.md): reject every mutating opcode server-side with
  // EROFS. The read-only boundary lives on the server so a misbehaving or
  // malicious client cannot bypass it; the client-side --read-only
  // additionally mounts with FUSE ro so the kernel never sends mutations.
  bool read_only = false;
};

class ClientOwnerRegistration
{
public:
  ClientOwnerRegistration(std::shared_ptr<ServerState> state, ClientInstanceID owner)
    : _state(std::move(state)),
      _owner(owner)
  {
    _state->register_client_owner(_owner);
  }

  ~ClientOwnerRegistration()
  {
    if(_state)
      _state->unregister_client_owner(_owner);
  }

  ClientOwnerRegistration(const ClientOwnerRegistration &) = delete;
  ClientOwnerRegistration &operator=(const ClientOwnerRegistration &) = delete;

  ClientOwnerRegistration(ClientOwnerRegistration &&other) noexcept
    : _state(std::move(other._state)),
      _owner(other._owner)
  {}

private:
  std::shared_ptr<ServerState> _state;
  ClientInstanceID _owner{};
};

void set_server_response_tuning(size_t max_queued_responses_per_session,
                                size_t max_send_batch_messages,
                                size_t max_send_batch_payload_bytes);

void
configure_cli(CLI::App *app,
              ServerConfig *config,
              std::string *listen_endpoint)
{
  app->description("Export a local directory over the vbaurfs TCP protocol");
  app->option_defaults()->always_capture_default();
  app->config_formatter(std::make_shared<CLI::ConfigINI>());
  app->set_config("--config",
                  "",
                  "Read server options from an INI/TOML config file")
    ->type_name("PATH")
    ->envname("VBAURFS_SERVER_CONFIG");

  app->add_option("--export",
                  config->export_root,
                  "Directory to export")
    ->required()
    ->type_name("PATH")
    ->check(CLI::ExistingDirectory)
    ->envname("VBAURFS_SERVER_EXPORT");
  app->add_option("--listen",
                  *listen_endpoint,
                  "Listen endpoint")
    ->type_name("HOST:PORT")
    ->envname("VBAURFS_SERVER_LISTEN");
  app->add_option("--workers",
                  config->worker_count,
                  "Server request worker threads")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_WORKERS");
  app->add_flag("--read-only{true},!--read-write{false}",
                config->read_only,
                "Reject every mutating operation server-side with EROFS "
                "(writes, creates, metadata changes, locks; docs/posix.md P-15)")
    ->envname("VBAURFS_SERVER_READ_ONLY");
  app->add_option("--tcp-send-buffer",
                  config->tcp_send_buffer_size,
                  "TCP SO_SNDBUF bytes for each client socket; 0 leaves the OS default/autotuning")
    ->type_name("BYTES")
    ->envname("VBAURFS_SERVER_TCP_SEND_BUFFER");
  app->add_option("--tcp-recv-buffer",
                  config->tcp_recv_buffer_size,
                  "TCP SO_RCVBUF bytes for each client socket; 0 leaves the OS default/autotuning")
    ->type_name("BYTES")
    ->envname("VBAURFS_SERVER_TCP_RECV_BUFFER");
  app->add_option("--max-queued-responses",
                  config->max_queued_responses_per_session,
                  "Maximum queued responses per client session before workers backpressure")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_MAX_QUEUED_RESPONSES");
  app->add_option("--max-send-batch-messages",
                  config->max_send_batch_messages,
                  "Maximum response messages sent in one socket batch")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_MAX_SEND_BATCH_MESSAGES");
  app->add_option("--max-send-batch-payload-bytes",
                  config->max_send_batch_payload_bytes,
                  "Maximum queued payload bytes targeted for one response socket batch")
    ->type_name("BYTES")
    ->envname("VBAURFS_SERVER_MAX_SEND_BATCH_PAYLOAD_BYTES");
  app->add_option("--max-pending-handshakes",
                  config->max_pending_handshakes,
                  "Maximum accepted sockets that may be waiting for auth handshakes")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_MAX_PENDING_HANDSHAKES");
  app->add_option("--max-sessions",
                  config->max_sessions,
                  "Maximum concurrent authenticated client sessions; new connections over this cap are closed")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_MAX_SESSIONS");
  app->add_option("--max-handles-per-session",
                  config->max_handles_per_session,
                  "Maximum simultaneously-open file handles per client owner; "
                  "opens over this cap fail with EMFILE. 0 disables the per-owner "
                  "bound (the OS fd limit still caps the total). Bounds a "
                  "buggy/leaky client from starving all others via the global fd "
                  "limit.")
    ->type_name("COUNT")
    ->envname("VBAURFS_SERVER_MAX_HANDLES_PER_SESSION");
  app->add_option("--auth-token",
                  config->auth_token,
                  "Require clients to present this token on every new connection. "
                  "Required unless --insecure-no-auth is set. Visible in process args; "
                  "prefer --auth-token-file.")
    ->type_name("TOKEN")
    ->envname("VBAURFS_SERVER_AUTH_TOKEN");
  app->add_option("--auth-token-file",
                  config->auth_token_file,
                  "Read the required client token from a regular file readable only by its owner")
    ->type_name("PATH")
    ->envname("VBAURFS_SERVER_AUTH_TOKEN_FILE");
  app->add_flag("--insecure-no-auth",
                config->insecure_no_auth,
                "Allow listening without an auth token. "
                "WARNING: this disables the shared-secret connection gate and exposes "
                "the server to unauthenticated file access and eavesdropping. "
                "Only use in fully trusted environments.")
    ->envname("VBAURFS_SERVER_INSECURE_NO_AUTH");
}

bool
maybe_dump_config(const CLI::App &app, const bool dump_config)
{
  if(!dump_config)
    return false;

  std::cout << redact_config_auth_token(app.config_to_str(true,false));
  return true;
}

void
validate_server_config(const ServerConfig &config)
{
  if(config.worker_count == 0)
    throw std::invalid_argument("server workers must be greater than zero");
  if(config.tcp_send_buffer_size < 0)
    throw std::invalid_argument("--tcp-send-buffer must be >= 0");
  if(config.tcp_recv_buffer_size < 0)
    throw std::invalid_argument("--tcp-recv-buffer must be >= 0");
  if(config.max_queued_responses_per_session > kMaxConfigurableQueuedResponsesPerSession)
    throw std::invalid_argument("--max-queued-responses must be <= " +
                                std::to_string(kMaxConfigurableQueuedResponsesPerSession));
  if(config.max_send_batch_messages > kMaxConfigurableSendBatchMessages)
    throw std::invalid_argument("--max-send-batch-messages must be <= " +
                                std::to_string(kMaxConfigurableSendBatchMessages));
  if(config.max_pending_handshakes == 0)
    throw std::invalid_argument("--max-pending-handshakes must be greater than zero");
  if(config.max_sessions == 0)
    throw std::invalid_argument("--max-sessions must be greater than zero");
  if(config.auth_token.empty() &&
     !config.insecure_no_auth)
    {
      throw std::invalid_argument(
        "server requires --auth-token-file or --auth-token "
        "(or use --insecure-no-auth if you understand the risks). "
        "The shared secret is the only normal authentication gate; "
        "without it, any client that can connect can access exported files "
        "with the server process privileges.");
    }
  // CT-001 / PR-002: the wire caps the declared client token at 64 KiB
  // (kMaxClientTokenLen), so a server token larger than that can never be
  // matched and every handshake would fail after startup. read_auth_token_file
  // already enforces this cap for --auth-token-file; the --auth-token /
  // VBAURFS_SERVER_AUTH_TOKEN path bypassed it. Fail at config validation with
  // the same limit instead of bricking auth silently.
  if(config.auth_token.size() > kMaxClientTokenLen)
    throw std::invalid_argument("server auth token must be at most 65536 bytes "
                                "(the wire protocol caps client-declared tokens "
                                "at 64 KiB, so a larger server token can never "
                                "authenticate); use --auth-token-file with a "
                                "shorter token");
  set_server_response_tuning(config.max_queued_responses_per_session,
                             config.max_send_batch_messages,
                             config.max_send_batch_payload_bytes);
  set_server_handle_cap(config.max_handles_per_session);
}

std::string_view
decode_path(BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view path = reader.string_view();

  reader.expect_end();
  return path;
}

std::array<timespec,2>
decode_timespec_pair(BufferReader *reader)
{
  // Default-initialised: the loop below assigns both tv_sec and tv_nsec
  // for each entry, fully overwriting the array.
  std::array<timespec,2> tv;

  for(auto &ts : tv)
    {
      ts.tv_sec = static_cast<time_t>(reader->i64());
      ts.tv_nsec = static_cast<long>(reader->i64());
    }

  return tv;
}

std::vector<uint8_t>
handle_hello()
{
  BufferWriter writer;

  static constexpr char kHelloVersion[] = "vbaurfs/" VBAURFS_VERSION;
  static constexpr size_t kHelloVersionLen = sizeof(kHelloVersion) - 1;
  writer.string(kHelloVersion,kHelloVersionLen);
  return writer.take();
}

ResponsePayload
handle_benchmark_sink(BufferView payload)
{
  metric_observe("server.benchmark.sink_bytes",payload.size());
  return {};
}

ResponsePayload
handle_benchmark_source(BufferView payload)
{
  BufferReader reader(payload);
  const uint32_t size = reader.u32();
  reader.expect_end();
  if(size > kMaxPayloadSize)
    throw RpcError(EINVAL,"benchmark source size exceeds protocol limit");

  static const std::shared_ptr<uint8_t> data(new uint8_t[kMaxPayloadSize](),
                                             std::default_delete<uint8_t[]>());
  metric_observe("server.benchmark.source_bytes",size);
  return ResponsePayload(data,size);
}

std::vector<uint8_t> serialize_path_stat(ServerState *state, const std::string_view remote_path);

std::vector<uint8_t>
handle_getattr(ServerState *state,
               BufferView payload)
{
  const std::string_view remote_path = decode_path(payload);
  return serialize_path_stat(state,remote_path);
}

std::vector<uint8_t>
handle_readlink(ServerState *state,
                BufferView payload)
{
  const std::string_view remote_path = decode_path(payload);
  thread_local std::vector<char> buf;
  auto fd = state->open_confined(remote_path,O_PATH | O_NOFOLLOW | O_CLOEXEC);

  if(buf.size() < 256)
    buf.resize(256);

  ssize_t rv = 0;
  for(;;)
    {
      // Use the syscall directly with AT_EMPTY_PATH. glibc's 4-arg readlinkat
      // wrapper does not forward a flags argument to the kernel, and the
      // kernel (since 5.5) requires AT_EMPTY_PATH for an empty pathname —
      // without it the syscall returns ENOENT/EINVAL, breaking every readlink
      // RPC. AT_EMPTY_PATH is defined a few hundred lines above and already
      // used by the statx path here.
      rv = ::syscall(SYS_readlinkat,
                     fd.get(),
                     "",
                     buf.data(),
                     buf.size(),
                     AT_EMPTY_PATH);
      if(rv < 0)
        throw RpcError(errno,"readlinkat");
      if(static_cast<size_t>(rv) < buf.size())
        break;
      if(buf.size() >= (PATH_MAX + 1U))
        break;
      buf.resize(std::min<size_t>(buf.size() * 2U,PATH_MAX + 1U));
    }


  BufferWriter writer;
  writer.reserve(sizeof(uint32_t) + static_cast<size_t>(rv));
  writer.string(buf.data(),static_cast<size_t>(rv));
  return writer.take();
}

// Shared body of handle_readdir/handle_readdir_plus: identical decode,
// confined directory open, cookie seek, and closedir teardown; only the
// serializer differs.
template<typename Serializer>
std::vector<uint8_t>
handle_readdir_impl(ServerState *state,BufferView payload,Serializer &&serialize)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const long dir_cookie = validate_directory_cookie(reader.i64());
  reader.expect_end();
  auto fd = state->open_confined(remote_path,O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  DIR *dir = ::fdopendir(fd.get());

  if(dir == nullptr)
    throw RpcError(errno,"fdopendir");
  (void)fd.release();

  try
    {
      BufferWriter writer;

      if(dir_cookie != 0)
        ::seekdir(dir,dir_cookie);
      serialize(&writer,dir);
      ::closedir(dir);
      return writer.take();
    }
  catch(...)
    {
      ::closedir(dir);
      throw;
    }
}

std::vector<uint8_t>
handle_readdir(ServerState *state,
               BufferView payload)
{
  return handle_readdir_impl(state,payload,serialize_directory_entries);
}

std::vector<uint8_t>
handle_readdir_plus(ServerState *state,
                    BufferView payload)
{
  return handle_readdir_impl(state,payload,serialize_directory_entries_plus);
}

template<typename Serializer>
std::vector<uint8_t>
handle_readdir_fh_impl(ServerState *state,
                       BufferView payload,
                       const ClientInstanceID &owner,
                       Serializer &&serialize)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int64_t cookie = reader.i64();
  reader.expect_end();

  return state->readdir_handle(handle,owner,cookie,serialize);
}

std::vector<uint8_t>
handle_readdir_fh(ServerState *state,
                  BufferView payload,
                  const ClientInstanceID &owner)
{
  return handle_readdir_fh_impl(state,payload,owner,serialize_directory_entries);
}

std::vector<uint8_t>
handle_readdir_plus_fh(ServerState *state,
                       BufferView payload,
                       const ClientInstanceID &owner)
{
  return handle_readdir_fh_impl(state,payload,owner,serialize_directory_entries_plus);
}

ResponsePayload
handle_read(ServerState *state,
            BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const uint64_t offset = reader.u64();
  const uint32_t size = reader.u32();
  reader.expect_end();

  return state->read_path(remote_path,offset,size);
}

std::vector<uint8_t>
handle_statfs(ServerState *state,
              BufferView payload)
{
  const std::string_view remote_path = decode_path(payload);
  // statvfs fully populates st on success; throw on failure.
  struct statvfs st;

  auto fd = state->open_confined(remote_path,O_PATH | O_CLOEXEC);
  const std::string fd_path = proc_fd_path(fd.get());
  if(::statvfs(fd_path.c_str(),&st) != 0)
    throw RpcError(errno,"statvfs");

  BufferWriter writer;
  serialize_statvfs(&writer,st);
  return writer.take();
}

std::vector<uint8_t>
handle_mkdir(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const mode_t mode = reader.u32();
  reader.expect_end();

  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  // Strip S_ISUID/S_ISGID: a client that asserts uid=0 could otherwise mkdir
  // a setgid directory, and every file subsequently created inside it inherits
  // the setgid bit (kernel default), widening the setuid-root binary-planting
  // surface. Same guard as handle_mknod and the open_confined O_CREAT path.
  const mode_t safe_mode = sanitize_setid_bits(mode);
  if(::mkdirat(parent.get(),name.c_str(),safe_mode) != 0)
    throw RpcError(errno,"mkdirat");

  return {};
}

std::vector<uint8_t>
handle_unlink_or_rmdir(ServerState *state,
                       BufferView payload,
                       const int flags)
{
  const std::string_view remote_path = decode_path(payload);
  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  if(::unlinkat(parent.get(),name.c_str(),flags) != 0)
    throw RpcError(errno,"unlinkat");

  return {};
}

std::vector<uint8_t>
handle_rename(ServerState *state,
              BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view from_remote_path = reader.string_view();
  const std::string_view to_remote_path = reader.string_view();
  // Protocol v11: trailing u32 renameat2 flags (0 = plain rename, the
  // pre-v11 semantics). The version bump rejects mixed-version peers at
  // the handshake, so every client that reaches here sends this field.
  const uint32_t flags = reader.u32();
  reader.expect_end();

  // Only NOREPLACE and EXCHANGE are supported. WHITEOUT (and anything
  // else) is rejected here rather than forwarded: overlayfs whiteout
  // semantics have no meaning for this filesystem, and an unknown bit
  // reaching the syscall would return EINVAL anyway. Combining
  // NOREPLACE with EXCHANGE is not a legal kernel combination.
  if((flags & ~(uint32_t)(RENAME_NOREPLACE | RENAME_EXCHANGE)) != 0 ||
     ((flags & RENAME_NOREPLACE) != 0 && (flags & RENAME_EXCHANGE) != 0))
    throw RpcError(EINVAL,"rename flags");

  thread_local std::string from_name;
  thread_local std::string to_name;
  thread_local std::string from_relative;
  thread_local std::string to_relative;
  normalize_remote_path_into(&from_relative,from_remote_path);
  normalize_remote_path_into(&to_relative,to_remote_path);
  const size_t from_slash = from_relative.rfind('/');
  const size_t to_slash = to_relative.rfind('/');
  const size_t from_parent_size = from_slash == std::string::npos ? 0 : from_slash;
  const size_t to_parent_size = to_slash == std::string::npos ? 0 : to_slash;
  const bool same_parent =
    from_parent_size == to_parent_size &&
    std::equal(from_relative.begin(),from_relative.begin() + from_parent_size,
               to_relative.begin());
  auto from_parent = state->open_parent_dir(from_remote_path,&from_name);
  UniqueFd to_parent;
  int to_parent_fd = from_parent.get();
  if(!same_parent)
    {
      to_parent = state->open_parent_dir(to_remote_path,&to_name);
      to_parent_fd = to_parent.get();
    }
  else
    {
      to_name = to_relative.substr(to_slash == std::string::npos ? 0 : to_slash + 1);
    }
  // Reuse a matching parent only for this RPC. A persistent dirfd cache
  // could follow an out-of-band rename beyond the export root and would
  // weaken openat2's per-request confinement.
  // Use the raw syscall instead of the glibc wrapper: renameat2()
  // needs _GNU_SOURCE, which this TU does not define.
  if(::syscall(SYS_renameat2,from_parent.get(),from_name.c_str(),
               to_parent_fd,to_name.c_str(),(unsigned int)flags) != 0)
    throw RpcError(errno,"renameat2");

  return {};
}

std::vector<uint8_t>
handle_truncate(ServerState *state,
                BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const off_t size = static_cast<off_t>(reader.i64());
  reader.expect_end();

  struct stat st{};
  bool st_ok = false;
  auto fd = state->open_confined(remote_path,O_WRONLY | O_CLOEXEC,0,&st,&st_ok);
  state->clear_fd_privilege_bits(fd.get(),st_ok ? st.st_mode : static_cast<mode_t>(~0U));
  if(::ftruncate(fd.get(),size) != 0)
    throw RpcError(errno,"ftruncate");

  return {};
}

static void
validate_read_only_open(const ServerState *state, const int flags)
{
  // P-15 (docs/posix.md): Open is on the read-only allowlist because reads
  // must work, but Open CARRIES mutation intent in its flags - O_TRUNC
  // mutates on open itself, and O_WRONLY/O_RDWR/O_CREAT/O_APPEND imply
  // mutations later. Reject those here (the opcode-level guard cannot see
  // the flags). O_RDONLY with none of the mutation flags is the only
  // accepted shape.
  if(state->read_only() &&
     (((flags & O_ACCMODE) != O_RDONLY) ||
      ((flags & (O_TRUNC | O_CREAT | O_APPEND)) != 0)))
    throw RpcError(EROFS,"server is read-only");
}

std::vector<uint8_t>
handle_open(ServerState *state,
            BufferView payload,
            const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const int flags = reader.i32();
  reader.expect_end();
  validate_read_only_open(state,flags);
  BufferWriter writer;
  writer.reserve(sizeof(uint64_t));
  writer.u64(state->open_handle(remote_path,flags,owner));
  return writer.take();
}

std::vector<uint8_t>
handle_open_read_fh(ServerState *state,
                    BufferView payload,
                    const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const int flags = reader.i32();
  reader.expect_end();
  if(((flags & O_ACCMODE) != O_RDONLY) ||
     ((flags & (O_DIRECT | O_TRUNC | O_APPEND | O_PATH)) != 0))
    throw RpcError(EINVAL,"invalid OpenReadFH flags");
  validate_read_only_open(state,flags);

  // Reuse the fstat already performed by Open. No path lookup is deferred:
  // this descriptor survives unlink exactly as an ordinary Open descriptor.
  struct stat st{};
  const uint64_t handle = state->open_handle(remote_path,flags,owner,&st);
  bool committed = false;
  SCOPE_EXIT {
    if(committed)
      return;
    try { state->release_handle(handle,owner); }
    catch(...) { /* Preserve the Open/read error, not a secondary close error. */ }
  };

  BufferWriter writer;
  writer.reserve(sizeof(uint64_t) + 2 * sizeof(uint32_t) + kOpenReadPrefetchSize);
  writer.u64(handle);
  if(!S_ISREG(st.st_mode))
    {
      writer.u32(0); // Prefetch unavailable; the first read behaves as before.
      writer.u32(0);
      committed = true;
      return writer.take();
    }

  auto initial = state->read_handle(handle,0,kOpenReadPrefetchSize,owner);
  const size_t initial_size = initial.size();
  const uint8_t *initial_data = initial.data();
  writer.u32(1);
  writer.u32(static_cast<uint32_t>(initial_size));
  if(initial_size != 0)
    writer.bytes(initial_data,initial_size);
  metric_observe("server.open.prefetch_bytes",initial_size);
  committed = true;
  return writer.take();
}

std::vector<uint8_t>
handle_create(ServerState *state,
              BufferView payload,
              const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const mode_t mode = reader.u32();
  const int flags = reader.i32();
  reader.expect_end();

  struct stat created_stat;
  const uint64_t handle = state->create_handle(remote_path,flags,mode,owner,&created_stat);
  BufferWriter writer;
  writer.reserve(sizeof(uint64_t) + kStatWireSize);
  writer.u64(handle);
  // Reuse the stat already collected during open/finalization. Protocol 15
  // clients use it for libfuse's mandatory create-entry attributes instead
  // of issuing a second FGetAttr against the same descriptor.
  serialize_stat(&writer,created_stat);
  return writer.take();
}

std::vector<uint8_t>
handle_write(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const int flags = reader.i32();
  const off_t offset = static_cast<off_t>(reader.i64());
  const uint32_t size = reader.u32();
  if(size > kMaxWriteSize)
    throw RpcError(EINVAL,"write size exceeds protocol limit");
  const uint8_t *data = reader.bytes_view(size);
  reader.expect_end();

  const int sanitized_flags = sanitize_existing_open_flags(flags);
  struct stat st{};
  bool st_ok = false;
  auto fd = state->open_confined(remote_path,
                                 static_cast<uint64_t>(sanitized_flags | O_NOFOLLOW | O_CLOEXEC),
                                 0,&st,&st_ok);
  state->clear_fd_privilege_bits(fd.get(),st_ok ? st.st_mode : static_cast<mode_t>(~0U));

  ssize_t rv;
  if((flags & O_APPEND) != 0)
    rv = ::write(fd.get(),data,size);
  else
    rv = ::pwrite(fd.get(),data,size,offset);

  const int saved_errno = errno;
  if(rv < 0)
    throw RpcError(saved_errno,"write");

  BufferWriter writer;
  writer.reserve(sizeof(uint32_t));
  writer.u32(static_cast<uint32_t>(rv));
  return writer.take();
}

// Reject the privileged xattr namespaces (xattr_namespace_restricted:
// security.capability, security.selinux, trusted.*) that plant capabilities
// or LSM labels and so enable local privilege escalation when the server
// runs as root. user.* (normal user attributes) and system.* (POSIX ACLs)
// remain reachable. The token is the connection gate; this caps what a
// connected client can plant even within the trusted-token model.
//
// Reject an xattr name that exceeds the kernel's XATTR_NAME_MAX (255) limit or
// sits in a privileged namespace (security.*/trusted.*). Enforcing early
// avoids the per-call thread_local allocation, the string_view copy, and a
// 16 MiB payload's worth of kernel-side rejection. `verb` is interpolated into
// the namespace-restriction message ("setting"/"reading"/"removing").
static inline void
_validate_xattr_name(const std::string &name, const char *verb)
{
  if(name.size() > XATTR_NAME_MAX)
    throw RpcError(ENAMETOOLONG,"xattr name exceeds XATTR_NAME_MAX");
  if(xattr_namespace_restricted(name))
    throw RpcError(EPERM,
                   std::string(verb) +
                     " privileged xattr namespace is not permitted");
}

std::vector<uint8_t>
handle_setxattr(ServerState *state,
                BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  thread_local std::string name;
  name.assign(reader.string_view());
  _validate_xattr_name(name,"setting");
  const uint32_t size = reader.u32();
  // XATTR_SIZE_MAX is the kernel's hard limit; reject early so a 16 MiB
  // payload can't waste kernel memory before being turned away.
  if(size > XATTR_SIZE_MAX)
    throw RpcError(E2BIG,"xattr value exceeds XATTR_SIZE_MAX");
  const uint8_t *value = reader.bytes_view(size);
  const int flags = reader.i32();
  reader.expect_end();

  thread_local std::string entry_name;
  auto parent = state->open_parent_dir(remote_path,&entry_name);
  const std::string local_path = proc_fd_entry_path(parent.get(),entry_name);
  if(::lsetxattr(local_path.c_str(),name.c_str(),value,size,flags) != 0)
    throw RpcError(errno,"lsetxattr");

  return {};
}

std::vector<uint8_t>
handle_getxattr(ServerState *state,
                BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  thread_local std::string name;
  name.assign(reader.string_view());
  // Match the set/remove gating so a planted security.*/trusted.* xattr
  // cannot be read back; the namespace restriction applies to all
  // access, not just mutation.
  _validate_xattr_name(name,"reading");
  reader.expect_end();

  thread_local std::string entry_name;
  auto parent = state->open_parent_dir(remote_path,&entry_name);
  const std::string local_path = proc_fd_entry_path(parent.get(),entry_name);
  const ssize_t size = ::lgetxattr(local_path.c_str(),name.c_str(),nullptr,0);
  if(size < 0)
    throw RpcError(errno,"lgetxattr");

  std::vector<uint8_t> value(static_cast<size_t>(size));
  if(size > 0)
    {
      const ssize_t rv = ::lgetxattr(local_path.c_str(),
                                     name.c_str(),
                                     value.data(),
                                     value.size());
      if(rv < 0)
        throw RpcError(errno,"lgetxattr");
      value.resize(static_cast<size_t>(rv));
    }

  return value;
}

std::vector<uint8_t>
handle_listxattr(ServerState *state,
                 BufferView payload)
{
  const std::string_view remote_path = decode_path(payload);
  thread_local std::string entry_name;
  auto parent = state->open_parent_dir(remote_path,&entry_name);
  const std::string local_path = proc_fd_entry_path(parent.get(),entry_name);
  const ssize_t size = ::llistxattr(local_path.c_str(),nullptr,0);
  if(size < 0)
    throw RpcError(errno,"llistxattr");

  std::vector<uint8_t> names(static_cast<size_t>(size));
  if(size > 0)
    {
      const ssize_t rv = ::llistxattr(local_path.c_str(),
                                      reinterpret_cast<char *>(names.data()),
                                      names.size());
      if(rv < 0)
        throw RpcError(errno,"llistxattr");
      names.resize(static_cast<size_t>(rv));
    }

  // Drop restricted namespaces from the listing. get/set/removexattr already
  // reject security.*/trusted.* via xattr_namespace_restricted; without the
  // same filter here a client could still enumerate those names (e.g.
  // security.capability, security.selinux, trusted.*) via llistxattr, leaking
  // which binaries carry file capabilities / LSM labels. The buffer is a
  // sequence of NUL-terminated names; compact the permitted ones into the
  // front of `names` in place with a write cursor, then resize — avoiding a
  // second allocation and a second copy of every kept record.
  size_t write_pos = 0;
  for(size_t pos = 0; pos < names.size();)
    {
      const char *entry = reinterpret_cast<const char *>(names.data() + pos);
      const size_t max_len = names.size() - pos;
      const size_t name_len = ::strnlen(entry,max_len);
      // Record spans the name plus its NUL terminator when present; a
      // well-formed llistxattr buffer always terminates each name, but clamp
      // defensively so a missing final NUL can't loop or over-read.
      const bool has_nul = (name_len < max_len);
      const size_t record_len = has_nul ? (name_len + 1) : name_len;
      if(!xattr_namespace_restricted(std::string_view(entry,name_len)))
        {
          // memmove (not memcpy): kept records may be sourced from ahead of
          // write_pos, but source and dest never overlap within a record, so
          // memcpy would also work; memmove documents the in-place intent.
          if(write_pos != pos)
            std::memmove(names.data() + write_pos,
                         names.data() + pos,
                         record_len);
          write_pos += record_len;
          // A malformed final entry lacking its NUL terminator would leave the
          // client parsing a non-NUL-terminated name; synthesize one. Write the
          // terminator AT write_pos, not at the buffer tail: when an earlier
          // restricted entry was dropped, write_pos < names.size(), and a tail
          // push_back would be chopped off by the resize(write_pos) below,
          // leaving the final name unterminated with a stale trailing byte. Use
          // the in-place slot when one exists (dropped entries left slack) and
          // only grow the buffer when compaction removed nothing. This can only
          // happen on the final entry, so the loop terminates here. Only
          // triggers on a kernel/fsl llistxattr contract violation.
          if(!has_nul)
            {
              if(write_pos < names.size())
                names[write_pos] = '\0';
              else
                names.push_back('\0');
              write_pos += 1;
              break;
            }
        }
      pos += record_len;
    }
  names.resize(write_pos);

  return names;
}

std::vector<uint8_t>
handle_removexattr(ServerState *state,
                   BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  thread_local std::string name;
  name.assign(reader.string_view());
  _validate_xattr_name(name,"removing");
  reader.expect_end();

  thread_local std::string entry_name;
  auto parent = state->open_parent_dir(remote_path,&entry_name);
  const std::string local_path = proc_fd_entry_path(parent.get(),entry_name);
  if(::lremovexattr(local_path.c_str(),name.c_str()) != 0)
    throw RpcError(errno,"lremovexattr");

  return {};
}

std::vector<uint8_t>
handle_release(ServerState *state,
               BufferView payload,
               const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  reader.expect_end();

  state->release_handle(handle,owner);
  return {};
}

std::vector<uint8_t>
handle_fsync(ServerState *state,
             BufferView payload,
             const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const bool datasync = (reader.i32() != 0);
  reader.expect_end();

  state->fsync_handle(handle,datasync,owner);
  return {};
}

std::vector<uint8_t>
handle_flock(ServerState *state,
             BufferView payload,
             const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int op = static_cast<int>(reader.i32());
  reader.expect_end();

  state->flock_handle(handle,op,owner);
  return {};
}

// POSIX record lock set/unset (F_SETLK semantics via F_OFD_SETLK).
// Payload: [handle:8][type:4][start:8][len:8][lock_owner:8][pid:4].
// Reply: empty (success) or EAGAIN on conflict.
std::vector<uint8_t>
handle_lock(ServerState *state,
            BufferView payload,
            const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int type = static_cast<int>(reader.i32());
  const int64_t start = reader.i64();
  const int64_t len = reader.i64();
  const uint64_t lock_owner = reader.u64();
  const uint32_t pid = reader.u32();
  reader.expect_end();

  state->posix_lock_set(handle,
                        owner,
                        lock_owner,
                        pid,
                        type,
                        static_cast<off_t>(start),
                        static_cast<off_t>(len));
  return {};
}

// F_GETLK probe. Payload includes the same lock_owner/pid fields as Lock.
// Reply: [type:4][pid:4][start:8][end:8] where type==F_UNLCK means "free" and
// otherwise the conflicting lock (start/end inclusive, end==~0 for EOF).
std::vector<uint8_t>
handle_get_lock(ServerState *state,
                BufferView payload,
                const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int type = static_cast<int>(reader.i32());
  const int64_t start = reader.i64();
  const int64_t len = reader.i64();
  const uint64_t lock_owner = reader.u64();
  const uint32_t pid = reader.u32();
  reader.expect_end();

  const auto probe = state->posix_lock_probe(handle,
                                             owner,
                                             lock_owner,
                                             pid,
                                             type,
                                             static_cast<off_t>(start),
                                             static_cast<off_t>(len));
  BufferWriter writer;
  writer.reserve(sizeof(int32_t) + sizeof(uint32_t) + 2 * sizeof(uint64_t));
  writer.i32(probe.type);
  writer.u32(probe.pid);
  writer.u64(probe.start);
  writer.u64(probe.end);
  return writer.take();
}

std::vector<uint8_t>
handle_fsyncdir(ServerState *state,
                  BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  reader.i32();  // datasync flag: accept and ignore, always fsync(2) fully
  reader.expect_end();

  auto fd = state->open_confined(remote_path,O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);

  const int rv = ::fsync(fd.get());
  const int saved_errno = errno;

  if(rv != 0)
    throw RpcError(saved_errno,"fsync directory");

  return {};
}

std::vector<uint8_t>
handle_fgetattr(ServerState *state,
                BufferView payload,
                const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  reader.expect_end();

  BufferWriter writer;
  serialize_stat(&writer,state->getattr_handle(handle,owner));
  return writer.take();
}

std::vector<uint8_t>
handle_ftruncate(ServerState *state,
                 BufferView payload,
                 const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const off_t size = static_cast<off_t>(reader.i64());
  reader.expect_end();

  state->truncate_handle(handle,size,owner);
  return {};
}

std::vector<uint8_t>
handle_fallocate(ServerState *state,
                 BufferView payload,
                 const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int mode = reader.i32();
  const off_t offset = static_cast<off_t>(reader.i64());
  const off_t length = static_cast<off_t>(reader.i64());
  reader.expect_end();

  state->fallocate_handle(handle,mode,offset,length,owner);
  return {};
}

std::vector<uint8_t>
handle_copy_file_range(ServerState *state,
                       BufferView payload,
                       const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t src_handle = reader.u64();
  const off_t src_offset = static_cast<off_t>(reader.i64());
  const uint64_t dst_handle = reader.u64();
  const off_t dst_offset = static_cast<off_t>(reader.i64());
  // copy_file_range clamps at source EOF regardless of length, so a huge
  // value is functionally equivalent to "copy to EOF". The kernel returns
  // EINVAL for length > SSIZE_MAX, so cap at the syscall's documented max
  // to fail fast instead of relying on the kernel to reject. Note that
  // UINT64_MAX is a common idiom meaning "all of source"; clamping it to
  // SSIZE_MAX would change behavior for files larger than 2^63 bytes, but
  // no such file can exist on the local FS the server exports — every
  // file's size is bounded by SSIZE_MAX in practice.
  const uint64_t raw_length = reader.u64();
  const size_t length = (raw_length > static_cast<uint64_t>(SSIZE_MAX))
                          ? static_cast<size_t>(SSIZE_MAX)
                          : static_cast<size_t>(raw_length);
  const unsigned int flags = reader.u32();
  reader.expect_end();

  BufferWriter writer;
  writer.reserve(sizeof(uint64_t));
  writer.u64(state->copy_file_range_handles(src_handle,
                                            src_offset,
                                            dst_handle,
                                            dst_offset,
                                            length,
                                            flags,
                                            owner));
  return writer.take();
}

std::vector<uint8_t>
handle_statx(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const int flags = static_cast<int>(reader.u32());
  const uint32_t mask = reader.u32();
  reader.expect_end();

  BufferWriter writer;
  serialize_statx(&writer,state->statx_path(remote_path,flags,mask));
  return writer.take();
}

std::vector<uint8_t>
handle_statx_fh(ServerState *state,
                BufferView payload,
                const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const int flags = static_cast<int>(reader.u32());
  const uint32_t mask = reader.u32();
  reader.expect_end();

  BufferWriter writer;
  serialize_statx(&writer,state->statx_handle(handle,flags,mask,owner));
  return writer.take();
}

ResponsePayload
handle_read_fh(ServerState *state,
               BufferView payload,
               const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const off_t offset = static_cast<off_t>(reader.i64());
  const uint32_t size = reader.u32();
  reader.expect_end();

  return state->read_handle(handle,offset,size,owner);
}

std::vector<uint8_t>
handle_write_fh(ServerState *state,
                BufferView payload,
                const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const off_t offset = static_cast<off_t>(reader.i64());
  const uint32_t size = reader.u32();
  const uint64_t append_tx_id = reader.u64();
  const uint64_t logical_size = reader.u64();
  const uint32_t tx_flags = reader.u32();
  if(size > kMaxWriteSize)
    throw RpcError(EINVAL,"write size exceeds protocol limit");
  const uint8_t *data = reader.bytes_view(size);
  reader.expect_end();

  const auto result = state->write_handle(handle,
                                          offset,
                                          data,
                                          size,
                                          owner,
                                          append_tx_id,
                                          logical_size,
                                          tx_flags);
  BufferWriter writer;
  writer.reserve(2 * sizeof(uint32_t));
  writer.u32(result.written);
  writer.u32(result.retry_before_write ? 1U : 0U);
  return writer.take();
}

std::vector<uint8_t>
handle_chmod(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const mode_t mode = reader.u32();

  reader.expect_end();

  // O_NOFOLLOW: a path whose final component is a symlink must NOT be
  // followed here — Linux has no lchmod (fchmodat with AT_SYMLINK_NOFOLLOW is
  // unsupported), so a symlink-final chmod must reject rather than silently
  // mutate the symlink's target. With O_PATH|O_NOFOLLOW, openat2 SUCCEEDS and
  // returns an O_PATH fd to the symlink itself (NOT ELOOP — ELOOP only happens
  // for O_NOFOLLOW without O_PATH); the subsequent ::chmod() on the proc
  // magic-link then fails with EOPNOTSUPP because Linux does not support
  // chmod on a symlink inode. So the op is safely rejected. For a non-symlink
  // leaf O_NOFOLLOW is a no-op and chmod proceeds normally. (The kernel's
  // path-based chmod syscall follows symlinks and resolves to the target
  // before invoking the FUSE callback, so this branch only matters for an
  // explicit lchmod attempt, which Linux does not support anyway — but
  // rejecting is more correct than mutating the wrong inode.)
  auto fd = state->open_confined(remote_path,O_PATH | O_NOFOLLOW | O_CLOEXEC);
  // Strip S_ISUID/S_ISGID: a client that asserts uid=0 (any token holder can)
  // could otherwise chmod a file setuid-root on the backing filesystem, and
  // the setuid binary persists for any local user — a local-privilege-
  // escalation that escapes the token-scoped trust model. The kernel only
  // strips these bits when a non-owner/non-CAP_FOWNER chmods, so a file owner
  // (or root) can set them. Strip explicitly, mirroring the mknod/create/mkdir
  // guards so chmod can't bypass them.
  BufferWriter writer;
  serialize_stat(&writer,state->chmod_confined_fd(fd.get(),mode));
  return writer.take();
}

std::vector<uint8_t>
handle_fchmod(ServerState *state,
              BufferView payload,
              const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const mode_t mode = reader.u32();

  reader.expect_end();

  BufferWriter writer;
  serialize_stat(&writer,state->chmod_handle(handle,mode,owner));
  return writer.take();
}

std::vector<uint8_t>
handle_chown(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const uint32_t uid_u32 = reader.u32();
  const uint32_t gid_u32 = reader.u32();

  reader.expect_end();

  const uid_t uid = (uid_u32 == kInvalidCredentialID) ? static_cast<uid_t>(-1)
                                                       : static_cast<uid_t>(uid_u32);
  const gid_t gid = (gid_u32 == kInvalidCredentialID) ? static_cast<gid_t>(-1)
                                                       : static_cast<gid_t>(gid_u32);

  // Operate on the leaf via its parent dir with AT_SYMLINK_NOFOLLOW so an
  // lchown (path-final-component is a symlink) chowns the LINK, not its
  // target — matching POSIX lchown semantics the FUSE client expects. For a
  // non-symlink leaf AT_SYMLINK_NOFOLLOW is a no-op (regular chown). The
  // prior open_confined(O_PATH)-then-chown(proc_fd_path) approach followed
  // the trailing symlink and mutated the wrong inode. open_parent_dir opens
  // the parent (confined beneath the export root) and yields the leaf name;
  // the leaf is a direct child name, so it cannot escape the parent.
  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  if(::fchownat(parent.get(),name.c_str(),uid,gid,AT_SYMLINK_NOFOLLOW) != 0)
    throw RpcError(errno,"fchownat");

  return {};
}

std::vector<uint8_t>
handle_fchown(ServerState *state,
              BufferView payload,
              const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const uint32_t uid_u32 = reader.u32();
  const uint32_t gid_u32 = reader.u32();

  reader.expect_end();

  const uid_t uid = (uid_u32 == kInvalidCredentialID) ? static_cast<uid_t>(-1)
                                                       : static_cast<uid_t>(uid_u32);
  const gid_t gid = (gid_u32 == kInvalidCredentialID) ? static_cast<gid_t>(-1)
                                                       : static_cast<gid_t>(gid_u32);

  state->chown_handle(handle,uid,gid,owner);
  return {};
}

std::vector<uint8_t>
handle_utimens(ServerState *state,
               BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const auto tv = decode_timespec_pair(&reader);

  reader.expect_end();

  // Operate on the leaf via its parent dir with AT_SYMLINK_NOFOLLOW so a
  // lutimens (path-final-component is a symlink) sets the LINK's timestamps,
  // not its target's — matching POSIX lutimens semantics. For a non-symlink
  // leaf AT_SYMLINK_NOFOLLOW is a no-op. The prior
  // open_confined(O_PATH)-then-utimensat(proc_fd_path) followed the trailing
  // symlink and mutated the wrong inode.
  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  if(::utimensat(parent.get(),name.c_str(),tv.data(),AT_SYMLINK_NOFOLLOW) != 0)
    throw RpcError(errno,"utimensat");

  return {};
}

std::vector<uint8_t>
handle_futimens(ServerState *state,
                BufferView payload,
                const ClientInstanceID &owner)
{
  BufferReader reader(payload);
  const uint64_t handle = reader.u64();
  const auto tv = decode_timespec_pair(&reader);

  reader.expect_end();

  state->utimens_handle(handle,tv,owner);
  return {};
}

// Serialize a path's attributes: the confined lstat of the path. Used by
// getattr and by the namespace-creating handlers (symlink/link/mknod) that
// return the new entry's attributes.
std::vector<uint8_t>
serialize_path_stat(ServerState *state, const std::string_view remote_path)
{
  const struct stat st = state->lstat_confined(remote_path);

  BufferWriter writer;
  serialize_stat(&writer,st);
  return writer.take();
}

std::vector<uint8_t>
handle_symlink(ServerState *state,
               BufferView payload)
{
  BufferReader reader(payload);
  thread_local std::string target;
  target.assign(reader.string_view());
  const std::string_view remote_path = reader.string_view();

  reader.expect_end();

  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  if(::symlinkat(target.c_str(),parent.get(),name.c_str()) != 0)
    throw RpcError(errno,"symlinkat");

  return serialize_path_stat(state,remote_path);
}

std::vector<uint8_t>
handle_link(ServerState *state,
            BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view from_remote_path = reader.string_view();
  const std::string_view to_remote_path = reader.string_view();

  reader.expect_end();

  thread_local std::string from_name;
  auto from_parent = state->open_parent_dir(from_remote_path,&from_name);
  thread_local std::string to_name;
  auto to_parent = state->open_parent_dir(to_remote_path,&to_name);
  if(::linkat(from_parent.get(),from_name.c_str(),to_parent.get(),to_name.c_str(),0) != 0)
    throw RpcError(errno,"linkat");

  return serialize_path_stat(state,to_remote_path);
}

std::vector<uint8_t>
handle_mknod(ServerState *state,
             BufferView payload)
{
  BufferReader reader(payload);
  const std::string_view remote_path = reader.string_view();
  const mode_t mode = reader.u32();
  const dev_t rdev = static_cast<dev_t>(reader.u64());

  reader.expect_end();

  // Restrict mknod to file types that don't grant raw-device access. Under a
  // root server with CAP_MKNOD, a block/char device node created inside the
  // export (e.g. rdev for /dev/sda) could then be Open+ReadFH/WriteFH'd for
  // direct I/O on the underlying device, escaping the export root despite
  // RESOLVE_BENEATH (which confines the path, not the device the special
  // file refers to). Strip the setuid/setgid bits too so a single mknod can't
  // plant a privileged binary; combined with the xattr-namespace guard this
  // closes the obvious local-escalation planting vectors.
  const mode_t type = mode & S_IFMT;
  if((type != S_IFREG) && (type != S_IFIFO) && (type != S_IFSOCK))
    throw RpcError(EPERM,"mknod restricted to regular files, FIFOs, and sockets");
  const mode_t safe_mode = sanitize_setid_bits(mode);

  thread_local std::string name;
  auto parent = state->open_parent_dir(remote_path,&name);
  if(::mknodat(parent.get(),name.c_str(),safe_mode,rdev) != 0)
    throw RpcError(errno,"mknodat");

  return serialize_path_stat(state,remote_path);
}

std::vector<uint8_t>
handle_syncfs(ServerState *state,
              BufferView payload)
{
  BufferReader reader(payload);
  reader.expect_end();

  state->sync_export();
  return {};
}

struct ResponseItem
{
  ResponseItem() noexcept = default;

  ResponseItem(const MessageHeader &_header, const int32_t _status, ResponsePayload &&_payload)
    : request_id(_header.request_id),
      opcode(_header.opcode),
      status(_status),
      payload(std::move(_payload))
  {}

  ResponseItem(ResponseItem &&) noexcept = default;
  ResponseItem &operator=(ResponseItem &&) noexcept = default;

  ResponseItem(const ResponseItem &) = delete;
  ResponseItem &operator=(const ResponseItem &) = delete;

  // Only request_id + opcode are read out of ResponseItem on the response
  // path (serve_responses → OutboundMessageView populates exactly these
  // two from the header plus item.status). The other 5 fields of
  // MessageHeader (magic, version, payload_size, credentials.uid/gid)
  // are useless on the way out: magic/version are reset per-wire by
  // send_messages, payload_size is recomputed from item.payload.size(),
  // and credentials are server→client direction, which is empty {}.
  // Storing the full struct burned 32 bytes per queued response; this
  // shrinks ResponseItem by ~22 bytes each (10 used + alignment vs. 32),
  // tightening the deque element footprint.
  uint64_t request_id;
  Opcode opcode;
  int32_t status;
  ResponsePayload payload;
  // Set immediately before enqueue; zero when metrics are disabled.
  uint64_t metrics_enqueue_ns = 0;
};

// Byte budget for a single session's queued responses, independent of the
// message-count cap. Each queued Read/ReadFH response can be multiple MiB
// (up to kMaxReadRequestSize) and other replies up to kMaxPayloadSize, so a
// pure count cap of N would admit up to N*16 MiB — multi-GB per session, times
// max_sessions. This caps the queued bytes so a slow/non-reading client cannot
// pin unbounded server memory. Sized well above the largest single response so
// one big reply always fits.
constexpr size_t kMaxQueuedResponseBytesPerSession = 64U * 1024U * 1024U;

struct ClientSession;


// One unit of scheduler work: a request plus the session it belongs to (the
// scheduler_queued carries the per-session admitted-minus-completed depth
// counter the admission loop reads).
struct WorkItem
{
  std::shared_ptr<ClientSession> session;
  MessageHeader header;
  PooledByteBuffer payload;
  // Set immediately before enqueue; zero when metrics are disabled.
  uint64_t metrics_enqueue_ns = 0;
};

// One mutex/deque/eventfd sleep-wake queue behind both the request workers
// (WorkQueue) and the per-session response senders (ResponseQueue). The two
// differ only in the element type, the optional per-queue byte budget
// (max_bytes == 0 disables it), and the eventfd wake mode (EFD_SEMAPHORE for
// the work queue, plain for the response queue — spec sec 9).
template<typename T,bool Budgeted>
class EventQueue
{
public:
  EventQueue(const size_t capacity, const size_t max_bytes, const int efd_flags)
    : _capacity(capacity),
      _max_bytes(max_bytes),
      _consumer_may_sleep(false)
  {
    _eventfd = ::eventfd(0,efd_flags);
    if(_eventfd < 0)
      throw_errno("eventfd");
  }

  ~EventQueue()
  {
    ::close(_eventfd);
  }

  EventQueue(const EventQueue&) = delete;
  EventQueue& operator=(const EventQueue&) = delete;

  bool try_enqueue(T &&item)
  {
    std::lock_guard<std::mutex> lock(_mutex);
    if(__builtin_expect(_queue.size() >= _capacity,0))
      return false;
    if constexpr(Budgeted)
      {
        // Byte-budget backpressure. Always admit when the queue is empty so
        // a lone item larger than the whole budget cannot deadlock the
        // consumer.
        const size_t item_bytes = item_bytes_of(item);
        if(__builtin_expect(!_queue.empty() && (_bytes + item_bytes) > _max_bytes,0))
          return false;
        _bytes += item_bytes;
      }
    _queue.push_back(std::move(item));
    _size.store(_queue.size(),std::memory_order_relaxed);
    return true;
  }

  size_t try_dequeue_batch(T *out, const size_t max_count)
  {
    std::lock_guard<std::mutex> lock(_mutex);
    size_t count = 0;
    while(count < max_count && !_queue.empty())
      {
        if constexpr(Budgeted)
          _bytes -= item_bytes_of(_queue.front());
        out[count] = std::move(_queue.front());
        _queue.pop_front();
        ++count;
      }
    if(count != 0)
      _size.store(_queue.size(),std::memory_order_relaxed);
    return count;
  }

  // Lock-free snapshot of the depth as of the last mutation. Every mutation
  // happens under _mutex, so this equals what a locked read would have seen
  // at some instant; callers already treat depth as immediately stale.
  size_t size() const noexcept
  {
    return _size.load(std::memory_order_relaxed);
  }

  size_t capacity() const noexcept
  {
    return _capacity;
  }

  void clear() noexcept
  {
    std::lock_guard<std::mutex> lock(_mutex);
    _queue.clear();
    _size.store(0,std::memory_order_relaxed);
  }

  // Lock-order rule: a direct-response worker takes this queue's mutex,
  // then makes one fail-fast CAS. The ordinary sender takes the sender claim
  // before taking the queue mutex. A failed CAS therefore never waits for
  // the sender while holding the queue mutex, and the empty check and claim
  // are atomic with respect to enqueues and other direct-response workers.
  bool try_claim_send(std::atomic<bool> &sender_active) noexcept
  {
    std::lock_guard<std::mutex> lock(_mutex);
    if(!_queue.empty() || _direct_response_tail_pending.load(std::memory_order_relaxed))
      return false;
    bool expected = false;
    return sender_active.compare_exchange_strong(expected,true,
                                                  std::memory_order_acquire,
                                                  std::memory_order_relaxed);
  }

  // Moving a partial frame's tail is constant-time. The queue mutex makes
  // its presence part of the same admission decision as queued responses.
  // Only a sender holding response_sender_active may write returned bytes.
  void store_direct_response_tail(std::vector<uint8_t> &&tail)
  {
    if(__builtin_expect(tail.empty(),0))
      throw std::logic_error("empty direct response tail");
    {
      std::lock_guard<std::mutex> lock(_mutex);
      if(__builtin_expect(_direct_response_tail_pending.load(std::memory_order_relaxed),0))
        throw std::logic_error("direct response tail already pending");
      _direct_response_tail = std::move(tail);
      _direct_response_tail_pending.store(true,std::memory_order_release);
    }
    // A partial response may leave the queue itself empty. Wake a parked
    // sender explicitly, otherwise the preserved tail would never be sent.
    notify_if_needed();
  }

  bool has_direct_response_tail() const noexcept
  {
    return _direct_response_tail_pending.load(std::memory_order_acquire);
  }

  std::vector<uint8_t> take_direct_response_tail() noexcept
  {
    std::lock_guard<std::mutex> lock(_mutex);
    std::vector<uint8_t> tail = std::move(_direct_response_tail);
    _direct_response_tail_pending.store(false,std::memory_order_release);
    return tail;
  }

  void prepare_to_sleep() noexcept
  {
    _consumer_may_sleep.store(true,std::memory_order_release);
  }

  void cancel_sleep() noexcept
  {
    _consumer_may_sleep.store(false,std::memory_order_release);
  }

  void sleep()
  {
    uint64_t count = 0;
    while(::read(_eventfd,&count,sizeof(count)) < 0 && errno == EINTR)
      ;
  }

  void notify_if_needed() noexcept
  {
    if(_consumer_may_sleep.load(std::memory_order_acquire))
      {
        const uint64_t value = 1;
        while(::write(_eventfd,&value,sizeof(value)) < 0 && errno == EINTR)
          ;
      }
  }

  // Pair a delayed wake handoff with an enqueue that previously sampled a
  // suppressed wake budget. The response-queue tail counts as pending work.
  void notify_if_pending() noexcept
  {
    {
      std::lock_guard<std::mutex> lock(_mutex);
      if(_queue.empty() &&
         !_direct_response_tail_pending.load(std::memory_order_relaxed))
        return;
    }
    notify_if_needed();
  }

  void notify_always() noexcept
  {
    const uint64_t value = 1;
    while(::write(_eventfd,&value,sizeof(value)) < 0 && errno == EINTR)
      ;
  }

private:
  // Byte accounting hooks: ResponseItem is budgeted by its payload size;
  // WorkItem has no budget (max_bytes == 0) and never touches this.
  static size_t item_bytes_of(const ResponseItem &item)
  {
    return item.payload.size();
  }

  static size_t item_bytes_of(const WorkItem &)
  {
    return 0;
  }

  size_t _capacity;
  size_t _max_bytes;
  size_t _bytes = 0;
  mutable std::mutex _mutex;
  std::deque<T> _queue;
  // Used only by ResponseQueue; an empty WorkQueue allocates no tail buffer.
  // This is the one initial direct-send continuation, never an extra thread.
  std::vector<uint8_t> _direct_response_tail;
  std::atomic<bool> _direct_response_tail_pending{false};
  alignas(64) std::atomic<size_t> _size{0};
  alignas(64) std::atomic<bool> _consumer_may_sleep;
  int _eventfd;
};

using ResponseQueue = EventQueue<ResponseItem,true>;

using WorkQueue = EventQueue<WorkItem,false>;

struct ClientSession
{
  ClientSession(const int _fd,
                std::shared_ptr<ServerState> _state,
                const ClientInstanceID &_client_instance_id,
                const size_t max_queued)
    : fd(_fd),
      state(std::move(_state)),
      client_instance_id(_client_instance_id),
      response_queue(max_queued + 1,kMaxQueuedResponseBytesPerSession,EFD_CLOEXEC)
  {}

  int fd;
  std::shared_ptr<ServerState> state;
  vbaurfs::ClientInstanceID client_instance_id;
  std::mutex workers_mutex;
  std::condition_variable workers_cv;
  std::atomic<size_t> active_workers{0};
  // Per-session admitted-minus-completed scheduler depth (admission-control
  // input; NOT the same completion boundary as active_workers).
  std::atomic<size_t> scheduler_queued{0};
  std::atomic<bool> closing{false};
  std::atomic<size_t> _workers_waiting{0};
  // Either the sender or one direct-response worker owns the session's fd
  // for a complete frame write. Never true while the sender is in sleep().
  std::atomic<bool> response_sender_active{false};
  ResponseQueue response_queue;
};

void close_client_session(const std::shared_ptr<ClientSession> &session, bool shutdown_socket);
void serve_responses(const std::shared_ptr<ClientSession> &session);

class ResponseSendingClaim
{
public:
  explicit ResponseSendingClaim(std::atomic<bool> &active) noexcept
    : _active(active)
  {}

  ~ResponseSendingClaim() noexcept
  {
    release();
  }

  ResponseSendingClaim(const ResponseSendingClaim &) = delete;
  ResponseSendingClaim &operator=(const ResponseSendingClaim &) = delete;

  bool try_acquire() noexcept
  {
    if(_owns)
      return true;
    bool expected = false;
    _owns = _active.compare_exchange_strong(expected,true,
                                            std::memory_order_acquire,
                                            std::memory_order_relaxed);
    return _owns;
  }

  bool try_acquire_empty(ResponseQueue &queue) noexcept
  {
    if(_owns)
      return true;
    _owns = queue.try_claim_send(_active);
    return _owns;
  }

  void release() noexcept
  {
    if(!_owns)
      return;
    _active.store(false,std::memory_order_release);
    _owns = false;
  }

private:
  std::atomic<bool> &_active;
  bool _owns = false;
};

// Send an uncontended small response without an eventfd wakeup.
// The caller still holds the request's active_workers count, including on
// every failure/close path. This preserves serve_client's drain-before-close
// lifetime guarantee for both the fd and the response payload.
bool
try_direct_response(const std::shared_ptr<ClientSession> &session,
                    const ResponseItem &response,
                    const bool metrics)
{
  constexpr size_t kMaxDirectPayloadBytes = 64 * 1024;
  // Large replies keep the existing batched writev path. The nonblocking
  // frame overload preserves status and borrows the pooled payload directly.
  if(response.payload.size() > kMaxDirectPayloadBytes)
    return false;

  ResponseSendingClaim claim(session->response_sender_active);
  if(!claim.try_acquire_empty(session->response_queue))
    return false;

  const uint64_t send_start_ns = metrics ? metric_now_ns() : 0;
  const std::vector<uint8_t> empty_prefix;
  std::vector<uint8_t> unsent;
  TrySendResult result = TrySendResult::WouldBlock;
  try
    {
      result = try_send_message(session->fd,response.request_id,response.opcode,
                                response.status,empty_prefix,
                                response.payload.data(),response.payload.size(),
                                RequestCredentials{},&unsent);
      if(result == TrySendResult::Partial)
        {
          // The existing client direct-send path uses this same rule: move
          // the remaining tail to the dedicated sender, before any new frame.
          // Only the initial sendmsg is nonblocking; the normal sender keeps
          // its existing socket-timeout behavior when draining the tail.
          session->response_queue.store_direct_response_tail(std::move(unsent));
        }
    }
  catch(const std::exception &)
    {
      if(metrics)
        {
          try
            {
              metric_count(metric_name_for_opcode("server.response.",
                                                  response.opcode,
                                                  ".direct_send_errors"));
            }
          catch(...)
            {
              // Metrics must never turn a transport error into a worker exit.
            }
        }
      close_client_session(session,true);
      return true;
    }

  if(metrics)
    {
      try
        {
          if(result == TrySendResult::WouldBlock)
            {
              metric_count(metric_name_for_opcode("server.response.",
                                                  response.opcode,
                                                  ".direct_would_block"));
            }
          else
            {
              if(result == TrySendResult::Partial)
                metric_count(metric_name_for_opcode("server.response.",
                                                    response.opcode,
                                                    ".direct_partial_frames"));
              metric_count(metric_name_for_opcode("server.response.",
                                                  response.opcode,".direct_frames"));
              metric_observe("server.response.direct_send_ns",
                             metric_now_ns() - send_start_ns);
            }
        }
      catch(...)
        {
          // Metric allocation failure must not kill the request worker or
          // tear down an otherwise healthy session.
        }
    }
  if(result == TrySendResult::WouldBlock)
    {
      // No wire bytes were written, so the caller can enqueue the same
      // response unchanged and retain the existing bounded backpressure.
      return false;
    }
  return true;
}

class ClientSenderThread
{
public:
  explicit ClientSenderThread(std::shared_ptr<ClientSession> session)
    : _session(std::move(session)),
      _thread(serve_responses,_session)
  {}

  ~ClientSenderThread() noexcept
  {
    close_and_join_noexcept(false);
  }

  ClientSenderThread(const ClientSenderThread &) = delete;
  ClientSenderThread &operator=(const ClientSenderThread &) = delete;

  void close_and_join(const bool shutdown_socket)
  {
    if(!_thread.joinable())
      return;
    close_client_session(_session,shutdown_socket);
    _thread.join();
  }

private:
  void close_and_join_noexcept(const bool shutdown_socket) noexcept
  {
    try
      {
        close_and_join(shutdown_socket);
      }
    catch(...)
      {
        if(_thread.joinable())
          _thread.detach();
      }
  }

  std::shared_ptr<ClientSession> _session;
  std::thread _thread;
};

ResponseItem dispatch_request(ClientSession *session, const MessageHeader &header, BufferView payload);
size_t max_queued_responses_per_session() noexcept;

// NOTE: the request class is used for ADMISSION CONTROL, not priority dequeue.
// All admitted requests go into a single FIFO work queue that workers drain in
// order. The class only gates admission: Bulk work is capped at a fraction of
// queue depth (_max_bulk_queue_depth) so a bulk burst always leaves queue space
// for latency/normal work, and per-session depth caps stop one client dominating
// memory. There is deliberately no strict priority scheduler — the single queue
// keeps the design simple; capacity reservation is what protects tail latency.
RequestQueueClass
classify_request(const Opcode opcode) noexcept
{
  return _server_opcode_info(opcode).queue_class;
}

class RequestExecutorShard
{
public:
  RequestExecutorShard(const size_t worker_count,
                       const size_t max_queue_depth,
                       const size_t max_bulk_queue_depth,
                       const size_t max_session_queue_depth)
    : _max_bulk_queue_depth(max_bulk_queue_depth),
      _max_session_queue_depth(max_session_queue_depth),
      _work_queue(max_queue_depth,0,EFD_CLOEXEC | EFD_SEMAPHORE)
  {
    _workers.reserve(worker_count);
    for(size_t i = 0; i < worker_count; ++i)
      _workers.emplace_back(&RequestExecutorShard::worker_loop,this);
  }

  ~RequestExecutorShard()
  {
    _stopping.store(true,std::memory_order_release);
    // Wake all sleeping workers until none remain blocked.
    while(_waiting_workers.load(std::memory_order_acquire) > 0)
      {
        _work_queue.notify_always();
        std::this_thread::yield();
      }
    for(auto &worker : _workers)
      {
        if(worker.joinable())
          worker.join();
      }
    _work_queue.clear();
  }

  void submit_batch(const std::shared_ptr<ClientSession> &session,
                    std::vector<std::pair<MessageHeader,PooledByteBuffer>> &items,
                    size_t *enqueued_out = nullptr)
  {
    if(enqueued_out != nullptr)
      *enqueued_out = 0;
    if(items.empty())
      return;

    const bool metrics = metrics_enabled();

    uint64_t wait_start_ns = 0;
    if(metrics)
      wait_start_ns = metric_now_ns();

    // Pre-classify and check admission for the entire batch atomically
    // (relative to this session's counters).
    size_t bulk_count = 0;
    for(const auto &item : items)
      {
        if(classify_request(item.first.opcode) == RequestQueueClass::Bulk)
          ++bulk_count;
      }

    int spins = 0;
    bool admitted = false;
    while(!admitted)
      {
        if(_stopping.load(std::memory_order_acquire))
          throw std::runtime_error("request executor stopping");

        admitted =
          (_work_queue.size() + items.size() <= _work_queue.capacity()) &&
          (session->scheduler_queued.load(std::memory_order_relaxed) + items.size() <= _max_session_queue_depth) &&
          (_bulk_queued.load(std::memory_order_relaxed) + bulk_count <= _max_bulk_queue_depth);
        if(!admitted)
          {
            if(++spins < 64)
              cpu_relax();
            else
              std::this_thread::yield();
          }
      }

    session->scheduler_queued.fetch_add(items.size(),std::memory_order_relaxed);
    if(bulk_count > 0)
      _bulk_queued.fetch_add(bulk_count,std::memory_order_relaxed);

    size_t enqueued_count = 0;
    size_t enqueued_bulk_count = 0;

    // CT-048: scope guard over the post-increment span. On ANY exit other
    // than disarm (a throw from WorkItem construction, classes indexing,
    // try_enqueue itself, or the _stopping branch), the not-yet-enqueued
    // remainder is rolled back so the session's queued count and the
    // shard's bulk count never stay inflated. The _stopping branch below
    // disarms the guard after its own explicit rollback (a second pass of
    // the guard would subtract zero, but the disarm makes that explicit).
    struct EnqueueRollbackGuard
    {
      RequestExecutorShard *self;
      ClientSession *sq;
      size_t batch_size;
      size_t bulk_total;
      size_t &enqueued_count;
      size_t &enqueued_bulk_count;
      bool armed = true;

      ~EnqueueRollbackGuard()
      {
        if(!armed)
          return;
        const size_t not_enqueued =
          batch_rollback_not_admitted(batch_size,enqueued_count);
        const size_t not_enqueued_bulk =
          batch_rollback_not_admitted(bulk_total,enqueued_bulk_count);
        if(not_enqueued > 0)
          sq->scheduler_queued.fetch_sub(not_enqueued,std::memory_order_acq_rel);
        if(not_enqueued_bulk > 0)
          self->_bulk_queued.fetch_sub(not_enqueued_bulk,std::memory_order_acq_rel);
      }
    } rollback_guard{this,session.get(),items.size(),bulk_count,
                     enqueued_count,enqueued_bulk_count};

    for(size_t i = 0; i < items.size(); ++i)
      {
        WorkItem item{session,items[i].first,std::move(items[i].second)};
        if(metrics)
          item.metrics_enqueue_ns = metric_now_ns();
        while(!_work_queue.try_enqueue(std::move(item)))
          {
            if(_stopping.load(std::memory_order_acquire))
              throw std::runtime_error("request executor stopping");
            if(++spins < 64)
              cpu_relax();
            else
              std::this_thread::yield();
          }
        ++enqueued_count;
        if(classify_request(items[i].first.opcode) == RequestQueueClass::Bulk)
          ++enqueued_bulk_count;
        if(enqueued_out != nullptr)
          *enqueued_out = enqueued_count;
      }

    rollback_guard.armed = false;

    // A coalesced burst should not execute serially while other workers in
    // this shard are parked. Bound wakeups by both admitted requests and
    // waiting workers: QD1 keeps the single-wake behavior, and busy workers
    // receive no extra eventfd traffic.
    const size_t waiting_workers =
      _waiting_workers.load(std::memory_order_relaxed);
    const size_t reserved_workers =
      _inline_reserved.load(std::memory_order_acquire);
    const size_t wake_workers = std::min(
      items.size(),waiting_workers - std::min(waiting_workers,reserved_workers));
    for(size_t i = 0; i < wake_workers; ++i)
      _work_queue.notify_if_needed();
    if(metrics)
      metric_observe("server.scheduler.wake_workers",wake_workers);

    if(metrics)
      {
        metric_count("server.scheduler.batch_enqueued",items.size());
        metric_observe("server.scheduler.total_depth",_work_queue.size());
        metric_observe("server.scheduler.session_depth",
                       session->scheduler_queued.load(std::memory_order_relaxed));
        metric_observe("server.scheduler.bulk_depth",
                       _bulk_queued.load(std::memory_order_relaxed));
        if(spins > 0)
          metric_observe("server.scheduler.enqueue_wait_ns",metric_now_ns() - wait_start_ns);
      }
  }

  using TaggedResponses =
    std::vector<std::pair<std::shared_ptr<ClientSession>,ResponseItem>>;
  using SessionWorkerCounts = std::vector<std::pair<ClientSession *,size_t>>;

  // Per-client storage for the serial small-write fast path. Reserving every
  // vector once keeps a completed inline request from allocating scheduler
  // scratch on each RPC.
  struct InlineScratch
  {
    InlineScratch()
    {
      batch.reserve(1);
      tagged.reserve(1);
      session_batch.reserve(1);
      session_counts.reserve(1);
    }

    std::vector<WorkItem> batch;
    TaggedResponses tagged;
    std::vector<ResponseItem> session_batch;
    SessionWorkerCounts session_counts;
  };

  // Execute one small WriteFH on the receive thread only when there is no
  // same-session work and this shard is completely idle. A rejected attempt
  // returns before moving the payload or changing either scheduler counter.
  bool try_inline_single_write(const std::shared_ptr<ClientSession> &session,
                               std::vector<std::pair<MessageHeader,PooledByteBuffer>> &items,
                               InlineScratch &scratch,
                               const uint64_t read_complete_ns,
                               size_t *handled_out)
  {
    *handled_out = 0;
    constexpr size_t kMaxInlineFrameBytes = 128U * 1024U;

    if((items.size() != 1) ||
       (items[0].first.opcode != Opcode::WriteFH) ||
       (items[0].second.size() >
        (kMaxInlineFrameBytes - kWireMessageHeaderSize)) ||
       __builtin_expect(_stopping.load(std::memory_order_acquire),0) ||
       (session->active_workers.load(std::memory_order_acquire) != 1) ||
       (session->scheduler_queued.load(std::memory_order_acquire) != 0) ||
       (_work_queue.size() != 0) ||
       (_waiting_workers.load(std::memory_order_acquire) != _workers.size()))
      return false;
    // A v18 sync write runs fsync; never block the receive thread on it.
    // tx_flags sits right after handle:u64, offset:i64, size:u32,
    // append_tx_id:u64 and logical_size:u64.
    constexpr size_t kTxFlagsOffset = 8 + 8 + 4 + 8 + 8;
    if((items[0].second.size() < kTxFlagsOffset + 4) ||
       ((read_be32(items[0].second.data() + kTxFlagsOffset) & kWriteSync) != 0))
      return false;

    // At most one receive thread executes inline work in this shard. Reserve
    // before revalidating the queue, so a concurrent normal submission sees
    // the reservation in its wake budget before this thread starts work.
    size_t no_reservation = 0;

    if(!_inline_reserved.compare_exchange_strong(no_reservation,1,
                                                std::memory_order_acq_rel,
                                                std::memory_order_acquire))
      return false;

    struct InlineReservationGuard
    {
      RequestExecutorShard *self;
      bool armed = true;

      ~InlineReservationGuard() noexcept
      {
        release();
      }

      void release() noexcept
      {
        if(armed)
          {
            armed = false;
            self->_inline_reserved.fetch_sub(1,std::memory_order_release);
            // Producers that sampled the old reservation may have sent no
            // wakeup. Clear first, then pair this locked pending check with
            // their enqueue: either they wake now, or this handoff does.
            self->_work_queue.notify_if_pending();
          }
      }
    } reservation_guard{this};

    if((_work_queue.size() != 0) ||
       (_waiting_workers.load(std::memory_order_acquire) != _workers.size()))
      return false;

    const bool metrics = metrics_enabled();

    // The receive loop has already charged one active worker. Tell its
    // exception rollback that this request is owned by the inline path, then
    // use an independent guard so active_workers is finished even if dispatch
    // or response publication throws. No scheduler slot was charged here.
    *handled_out = 1;
    struct InlineActiveGuard
    {
      RequestExecutorShard *self;
      ClientSession *session;
      bool metrics;

      ~InlineActiveGuard() noexcept
      {
        finish();
      }

      void finish() noexcept
      {
        if(!armed)
          return;
        // Disarm first: finish_session_worker performs the atomic decrement
        // before any fallible metrics or condition-variable operations.
        armed = false;
        try
          {
            self->finish_session_worker(session,1,metrics);
          }
        catch(...)
          {
            // The decrement precedes every fallible operation in the helper.
          }
      }

      bool armed = true;
    } active_guard{this,session.get(),metrics};

    {
      scratch.batch.clear();
      scratch.tagged.clear();
      scratch.session_batch.clear();
      scratch.session_counts.clear();
      scratch.batch.emplace_back(WorkItem{session,items[0].first,
                                          std::move(items[0].second)});

      size_t bulk_count = 0;
      dispatch_batch_requests(scratch.batch,scratch.tagged,
                              scratch.session_counts,bulk_count,metrics);
      // Deliberately no release_scheduler_slots(): neither scheduler_queued
      // nor _bulk_queued was incremented for this request.
      enqueue_tagged_responses(scratch.tagged,scratch.session_batch,metrics);
    }

    // Finish the active count before recording completion. The guard also
    // remains the sole completion owner on every exceptional exit.
    active_guard.finish();
    if(metrics)
      {
        metric_count("server.frontend.inline_requests");
        const uint64_t completed_ns = metric_now_ns();
        if((read_complete_ns != 0) && (completed_ns >= read_complete_ns))
          metric_observe("server.frontend.read_to_inline_complete_ns",
                         completed_ns - read_complete_ns);
      }
    return true;
  }

private:

  static void record_session_worker(SessionWorkerCounts &session_counts,
                                    ClientSession *session)
  {
    for(auto &sc : session_counts)
      {
        if(sc.first == session)
          {
            ++sc.second;
            return;
          }
      }
    session_counts.emplace_back(session,1);
  }

  void dispatch_batch_requests(std::vector<WorkItem> &batch,
                               TaggedResponses &tagged,
                               SessionWorkerCounts &session_counts,
                               size_t &bulk_count_out,
                               const bool metrics)
  {
    for(auto &item : batch)
      {
        const uint64_t start_ns = metrics ? metric_now_ns() : 0;
        try
          {
            auto response = dispatch_request(item.session.get(),
                                             item.header,
                                             BufferView(item.payload.data(),item.payload.size()));
            tagged.emplace_back(item.session,std::move(response));
          }
        catch(const RpcError &error)
          {
            tagged.emplace_back(
              item.session,
              ResponseItem{item.header,error.errnum(),ResponsePayload{}});
          }
        catch(const std::exception &)
          {
            close_client_session(item.session,true);
          }

        record_session_worker(session_counts,item.session.get());
        if(classify_request(item.header.opcode) == RequestQueueClass::Bulk)
          ++bulk_count_out;

        if(metrics)
          {
            try
              {
                metric_observe(metric_name_for_opcode("server.request.",item.header.opcode,".worker_ns"),
                               metric_now_ns() - start_ns);
              }
            catch(...)
              {
                // Metric allocation failure must not kill the worker thread.
              }
          }
      }
  }

  // dispatch_batch_requests already walked the batch once, counting each
  // item per session (session_counts) and the Bulk-class total; apply the
  // queue decrements from those counts instead of walking the batch again.
  void release_scheduler_slots(const SessionWorkerCounts &session_counts,
                               const size_t bulk_count)
  {
    for(auto &sc : session_counts)
      {
        sc.first->scheduler_queued.fetch_sub(sc.second,std::memory_order_acq_rel);
      }
    if(bulk_count > 0)
      _bulk_queued.fetch_sub(bulk_count,std::memory_order_acq_rel);
  }

  void enqueue_tagged_responses(TaggedResponses &tagged,
                                std::vector<ResponseItem> &session_batch,
                                const bool metrics)
  {
    while(!tagged.empty())
      {
        std::shared_ptr<ClientSession> session = tagged.back().first;
        session_batch.clear();
        session_batch.reserve(tagged.size());

        for(size_t i = 0; i < tagged.size();)
          {
            if(tagged[i].first.get() == session.get())
              {
                session_batch.push_back(std::move(tagged[i].second));
                tagged[i] = std::move(tagged.back());
                tagged.pop_back();
              }
            else
              {
                ++i;
              }
          }

        // session_batch is never empty here: session comes from the last
        // tagged entry, so the dedupe loop always finds at least that item.

        size_t enqueued_count = 0;
        for(auto &resp : session_batch)
          {
            if(try_direct_response(session,resp,metrics))
              continue;
            if(metrics)
              resp.metrics_enqueue_ns = metric_now_ns();
            int spins = 0;
            // A worker must never wait on one session forever: if the
            // session's sender is blocked in writev (a client that stopped
            // reading but keeps the TCP connection alive), try_enqueue
            // cannot succeed and only `closing` would break this loop —
            // but `closing` is set solely by close_client_session, which a
            // silent client never triggers. So a healthy worker that cannot
            // enqueue within the deadline tears the stalled session down
            // itself (close_client_session sets closing, releases every
            // spinner on this session, and shuts the socket, failing the
            // stalled transport the same way the other stall paths do) and
            // drops the response. 10s is far above a healthy round trip and
            // far below the make check / operator horizon. Healthier
            // sessions drain normally and never hit this path.
            const auto enqueue_deadline =
              std::chrono::steady_clock::now() + std::chrono::seconds(10);
            bool deadline_hit = false;
            while(!session->response_queue.try_enqueue(std::move(resp)))
              {
                if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
                  break;
                if(__builtin_expect(std::chrono::steady_clock::now() >=
                                      enqueue_deadline,0))
                  {
                    deadline_hit = true;
                    break;
                  }
                if(++spins < 64)
                  {
                    cpu_relax();
                  }
                else
                  {
                    std::this_thread::yield();
                    spins = 0;
                  }
              }
            if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
              break;
            if(__builtin_expect(deadline_hit,0))
              {
                metric_count("server.response.enqueue_deadline_drop");
                close_client_session(session,true);
                break;
              }
            ++enqueued_count;
          }

        if(enqueued_count != 0)
          session->response_queue.notify_if_needed();

        if(metrics)
          {
            const size_t queue_depth_after = session->response_queue.size();
            metric_count("server.response.enqueued",enqueued_count);
            metric_observe("server.response.queue_depth",queue_depth_after);
          }
      }
  }

  void finish_session_worker(ClientSession *session,
                             const size_t count,
                             const bool metrics)
  {
    const size_t active_after_decrement =
      session->active_workers.fetch_sub(count,std::memory_order_acq_rel) - count;
    if(metrics)
      metric_observe("server.session.active_workers",active_after_decrement);
    if(active_after_decrement == 0 &&
       (session->_workers_waiting.load(std::memory_order_acquire) > 0))
      {
        std::lock_guard<std::mutex> lock(session->workers_mutex);
        (void)lock;
        session->workers_cv.notify_one();
      }
  }

  void finish_session_workers(const SessionWorkerCounts &session_counts,
                              const bool metrics)
  {
    // Bulk-decrement active_workers once each request's response has either
    // been directly sent (including a saved tail), queued, or intentionally
    // dropped because the session is closing. serve_client waits on this
    // counter before closing the sender; publishing completion earlier could
    // let the sender exit while a worker still has a response to write.
    for(auto &sc : session_counts)
      finish_session_worker(sc.first,sc.second,metrics);
  }

  void serve_request_batch(std::vector<WorkItem> &batch,
                           TaggedResponses &tagged,
                           std::vector<ResponseItem> &session_batch)
  {
    const bool metrics = metrics_enabled();
    tagged.clear();
    tagged.reserve(batch.size());

    // Count how many items belong to each session so we can decrement
    // scheduler queues and active_workers in bulk (one atomic op per session
    // per batch) instead of one fetch_sub per request.
    SessionWorkerCounts session_counts;
    session_counts.reserve(batch.size());
    size_t bulk_count = 0;

    dispatch_batch_requests(batch,tagged,session_counts,bulk_count,metrics);
    release_scheduler_slots(session_counts,bulk_count);
    enqueue_tagged_responses(tagged,session_batch,metrics);
    finish_session_workers(session_counts,metrics);
  }

  void worker_loop()
  {
    constexpr size_t kWorkerBatchSize = 32;
    std::vector<WorkItem> batch;
    batch.reserve(kWorkerBatchSize);
    std::vector<std::pair<std::shared_ptr<ClientSession>,ResponseItem>> tagged;
    tagged.reserve(kWorkerBatchSize);
    std::vector<ResponseItem> session_batch;
    session_batch.reserve(kWorkerBatchSize);
    WorkItem temp_items[kWorkerBatchSize];

    for(;;)
      {
        batch.clear();

        size_t dequeued = _work_queue.try_dequeue_batch(temp_items,kWorkerBatchSize);
        if(dequeued == 0)
          {
            if(_stopping.load(std::memory_order_acquire))
              return;

            // Brief spin before parking. Poll the lock-free depth hint so an
            // idle worker does not hammer the queue mutex the producer needs.
            int spins = 0;
            while(spins < 256)
              {
                if(_stopping.load(std::memory_order_acquire))
                  return;
                if(_work_queue.size() != 0)
                  {
                    dequeued = _work_queue.try_dequeue_batch(temp_items,kWorkerBatchSize);
                    if(dequeued != 0)
                      break;
                  }
                cpu_relax();
                ++spins;
              }

            if(dequeued == 0)
              {
                ++_waiting_workers;
                _work_queue.prepare_to_sleep();
                // Double-check after setting the sleep flag.
                dequeued = _work_queue.try_dequeue_batch(temp_items,kWorkerBatchSize);
                if(dequeued == 0)
                  {
                    if(_stopping.load(std::memory_order_acquire))
                      {
                        _work_queue.cancel_sleep();
                        --_waiting_workers;
                        return;
                      }
                    _work_queue.sleep();
                    --_waiting_workers;
                    continue;
                  }
                _work_queue.cancel_sleep();
                --_waiting_workers;
              }
          }

        if(metrics_enabled() && (dequeued != 0))
          {
            // One dequeue completes the whole worker batch. Each item's
            // interval starts at its own enqueue, not at another item's.
            const uint64_t dequeued_ns = metric_now_ns();
            for(size_t i = 0; i < dequeued; ++i)
              {
                const uint64_t enqueued_ns = temp_items[i].metrics_enqueue_ns;
                if((enqueued_ns != 0) && (dequeued_ns >= enqueued_ns))
                  metric_observe("server.work.enqueue_to_dequeue_ns",
                                 dequeued_ns - enqueued_ns);
              }
          }

        for(size_t i = 0; i < dequeued; ++i)
          batch.push_back(std::move(temp_items[i]));

        serve_request_batch(batch,tagged,session_batch);
      }
  }

  std::vector<std::thread> _workers;
  size_t _max_bulk_queue_depth;
  size_t _max_session_queue_depth;
  WorkQueue _work_queue;
  std::atomic<size_t> _bulk_queued{0};
  std::atomic<bool> _stopping{false};
  std::atomic<size_t> _waiting_workers{0};
  // One inline receive-thread reservation; deducted from the wake budget.
  // Unlike _waiting_workers, this never tracks physically sleeping threads.
  std::atomic<size_t> _inline_reserved{0};
};

class RequestExecutor
{
public:
  RequestExecutor(const size_t worker_count, const size_t max_queue_depth)
  {
    constexpr size_t kMinShards = 4;
    const size_t shard_count = std::max(kMinShards, worker_count / 8);
    const size_t per_shard_workers = std::max<size_t>(1, worker_count / shard_count);
    const size_t per_shard_queue = std::max<size_t>(1, max_queue_depth / shard_count);
    const size_t per_shard_bulk = std::max<size_t>(1, (max_queue_depth * 3) / 4 / shard_count);
    const size_t session_depth = std::max<size_t>(8, max_queue_depth / 8);
    _max_submit_batch_messages = std::max<size_t>(
      1,
      std::min(std::min(per_shard_queue,per_shard_bulk),session_depth));

    _shards.reserve(shard_count);
    for(size_t i = 0; i < shard_count; ++i)
      _shards.emplace_back(std::make_unique<RequestExecutorShard>(
                             per_shard_workers,
                             per_shard_queue,
                             per_shard_bulk,
                             session_depth));
  }

  void submit_batch(const std::shared_ptr<ClientSession> &session,
                    std::vector<std::pair<MessageHeader,PooledByteBuffer>> &items,
                    size_t *enqueued_out = nullptr)
  {
    const size_t idx = std::hash<ClientSession*>{}(session.get()) % _shards.size();
    _shards[idx]->submit_batch(session,items,enqueued_out);
  }

  bool try_inline_single_write(const std::shared_ptr<ClientSession> &session,
                               std::vector<std::pair<MessageHeader,PooledByteBuffer>> &items,
                               RequestExecutorShard::InlineScratch &scratch,
                               const uint64_t read_complete_ns,
                               size_t *handled_out)
  {
    const size_t idx = std::hash<ClientSession*>{}(session.get()) % _shards.size();
    return _shards[idx]->try_inline_single_write(session,items,scratch,
                                                  read_complete_ns,handled_out);
  }

  size_t max_batch_messages() const noexcept
  {
    return _max_submit_batch_messages;
  }

private:
  std::vector<std::unique_ptr<RequestExecutorShard>> _shards;
  size_t _max_submit_batch_messages = 1;
};

size_t g_max_queued_responses_per_session{kDefaultMaxQueuedResponsesPerSession};
size_t g_max_send_batch_messages{kDefaultMaxSendBatchMessages};
size_t g_max_send_batch_payload_bytes{kDefaultMaxSendBatchPayloadBytes};

void
set_server_response_tuning(const size_t max_queued_responses_per_session,
                           const size_t max_send_batch_messages,
                           const size_t max_send_batch_payload_bytes)
{
  if(max_queued_responses_per_session == 0)
    throw std::invalid_argument("max queued responses per session must be greater than zero");
  if(max_send_batch_messages == 0)
    throw std::invalid_argument("max send batch messages must be greater than zero");
  if(max_send_batch_payload_bytes == 0)
    throw std::invalid_argument("max send batch payload bytes must be greater than zero");

  g_max_queued_responses_per_session = max_queued_responses_per_session;
  g_max_send_batch_messages = max_send_batch_messages;
  g_max_send_batch_payload_bytes = max_send_batch_payload_bytes;
}

size_t
max_queued_responses_per_session() noexcept
{
  return g_max_queued_responses_per_session;
}

size_t
max_send_batch_messages() noexcept
{
  return g_max_send_batch_messages;
}

size_t
max_send_batch_payload_bytes() noexcept
{
  return g_max_send_batch_payload_bytes;
}

bool
invalidates_path_read_cache(const Opcode opcode) noexcept
{
  return _server_opcode_info(opcode).invalidates_path_read_cache;
}

ResponseItem
dispatch_request(ClientSession *session,
                 const MessageHeader &header,
                 BufferView payload)
{
  ServerState *state = session->state.get();
  const ClientInstanceID &owner = session->client_instance_id;
  ResponsePayload response;
  int32_t status = 0;
  const bool metrics = metrics_enabled();
  const uint64_t start_ns = metrics ? metric_now_ns() : 0;

  try
    {
      // P-15 (docs/posix.md): a read-only server rejects every mutating
      // opcode before any handler runs. FSync/SyncFs are allowed (they
      // mutate nothing). Flock/Lock/GetLock are rejected: an advisory
      // lock on a read-only export is meaningless at best (the resource
      // cannot change) and a DoS channel at worst.
      if(state->read_only() && !_server_opcode_info(header.opcode).read_only_ok)
        throw RpcError(EROFS,"server is read-only");
      switch(header.opcode)
        {
        case Opcode::Hello:
          response = handle_hello();
          break;
        case Opcode::BenchmarkSink:
          response = handle_benchmark_sink(payload);
          break;
        case Opcode::BenchmarkSource:
          response = handle_benchmark_source(payload);
          break;
        case Opcode::GetAttr:
          response = handle_getattr(state,payload);
          break;
        case Opcode::ReadDir:
          response = handle_readdir(state,payload);
          break;
        case Opcode::ReadDirPlus:
          response = handle_readdir_plus(state,payload);
          break;
        case Opcode::ReadDirFH:
          response = handle_readdir_fh(state,payload,owner);
          break;
        case Opcode::ReadDirPlusFH:
          response = handle_readdir_plus_fh(state,payload,owner);
          break;
        case Opcode::Read:
          response = handle_read(state,payload);
          break;
        case Opcode::ReadLink:
          response = handle_readlink(state,payload);
          break;
        case Opcode::StatFs:
          response = handle_statfs(state,payload);
          break;
        case Opcode::Mkdir:
          response = handle_mkdir(state,payload);
          break;
        case Opcode::Unlink:
          response = handle_unlink_or_rmdir(state,payload,0);
          break;
        case Opcode::Rmdir:
          response = handle_unlink_or_rmdir(state,payload,AT_REMOVEDIR);
          break;
        case Opcode::Rename:
          response = handle_rename(state,payload);
          break;
        case Opcode::Truncate:
          response = handle_truncate(state,payload);
          break;
        case Opcode::Open:
          response = handle_open(state,payload,owner);
          break;
        case Opcode::OpenReadFH:
          response = handle_open_read_fh(state,payload,owner);
          break;
        case Opcode::Create:
          response = handle_create(state,payload,owner);
          break;
        case Opcode::Write:
          response = handle_write(state,payload);
          break;
        case Opcode::SetXattr:
          response = handle_setxattr(state,payload);
          break;
        case Opcode::GetXattr:
          response = handle_getxattr(state,payload);
          break;
        case Opcode::ListXattr:
          response = handle_listxattr(state,payload);
          break;
        case Opcode::RemoveXattr:
          response = handle_removexattr(state,payload);
          break;
        case Opcode::Release:
          response = handle_release(state,payload,owner);
          break;
        case Opcode::FSync:
          response = handle_fsync(state,payload,owner);
          break;
        case Opcode::FSyncDir:
          response = handle_fsyncdir(state,payload);
          break;
        case Opcode::FGetAttr:
          response = handle_fgetattr(state,payload,owner);
          break;
        case Opcode::FTruncate:
          response = handle_ftruncate(state,payload,owner);
          break;
        case Opcode::FAllocate:
          response = handle_fallocate(state,payload,owner);
          break;
        case Opcode::CopyFileRange:
          response = handle_copy_file_range(state,payload,owner);
          break;
        case Opcode::ReadFH:
          response = handle_read_fh(state,payload,owner);
          break;
        case Opcode::WriteFH:
          response = handle_write_fh(state,payload,owner);
          break;
        case Opcode::StatX:
          response = handle_statx(state,payload);
          break;
        case Opcode::StatXFH:
          response = handle_statx_fh(state,payload,owner);
          break;
        case Opcode::Chmod:
          response = handle_chmod(state,payload);
          break;
        case Opcode::FChmod:
          response = handle_fchmod(state,payload,owner);
          break;
        case Opcode::Chown:
          response = handle_chown(state,payload);
          break;
        case Opcode::FChown:
          response = handle_fchown(state,payload,owner);
          break;
        case Opcode::Utimens:
          response = handle_utimens(state,payload);
          break;
        case Opcode::FUTimens:
          response = handle_futimens(state,payload,owner);
          break;
        case Opcode::Symlink:
          response = handle_symlink(state,payload);
          break;
        case Opcode::Link:
          response = handle_link(state,payload);
          break;
        case Opcode::Mknod:
          response = handle_mknod(state,payload);
          break;
        case Opcode::SyncFs:
          response = handle_syncfs(state,payload);
          break;
        case Opcode::Flock:
          response = handle_flock(state,payload,owner);
          break;
        case Opcode::Lock:
          response = handle_lock(state,payload,owner);
          break;
        case Opcode::GetLock:
          response = handle_get_lock(state,payload,owner);
          break;
        default:
          status = ENOSYS;
          break;
        }
      if((status == 0) && invalidates_path_read_cache(header.opcode))
        state->invalidate_path_read_cache();
    }
  catch(const RpcError &error)
    {
      status = error.errnum();
      response.clear();
    }
  catch(const std::invalid_argument &)
    {
      status = EINVAL;
      response.clear();
    }
  // Catch-all so a malformed wire frame can never escape the handler and
  // unwind off the worker thread into std::terminate (a single bad frame
  // would otherwise crash the whole multi-tenant server). BufferReader
  // throws plain std::runtime_error ("short protocol read" / trailing
  // bytes) on a truncated/overlong payload; map any such decode failure to
  // an EIO error reply. The connection and every other tenant stay up; the
  // per-opcode ".errors" metric below records it.
  catch(...)
    {
      status = EIO;
      response.clear();
    }

  if(metrics)
    {
      try
        {
          metric_count(metric_name_for_opcode("server.dispatch.",header.opcode,".requests"));
          metric_observe(metric_name_for_opcode("server.dispatch.",header.opcode,".latency_ns"),
                         metric_now_ns() - start_ns);
          metric_observe(metric_name_for_opcode("server.dispatch.",header.opcode,".response_bytes"),
                         response.size());
          if(status != 0)
            metric_count(metric_name_for_opcode("server.dispatch.",header.opcode,".errors"));
        }
      catch(...)
        {
          // Metric allocation failure must not tear down a healthy session.
        }
    }

  return ResponseItem(header,status,std::move(response));
}

void
close_client_session(const std::shared_ptr<ClientSession> &session,
                     const bool shutdown_socket)
{
  // Single writer; release-store synchronizes with acquire-loads on the
  // dispatch fast path. The double-check guards against repeat
  // close_client_session invocations (signal + worker exception paths can
  // both fire) — we only flip once and then wake the consumer eventfd so
  // serve_responses observes closing and exits its sleep.
  bool already_closing = session->closing.exchange(true,std::memory_order_acq_rel);
  if(already_closing)
    return;

  session->response_queue.notify_always();
  if(shutdown_socket)
    ::shutdown(session->fd,SHUT_RDWR);
}

void
serve_responses(const std::shared_ptr<ClientSession> &session)
{
  try
    {
      std::vector<ResponseItem> batch;
      std::vector<OutboundMessageView> views;
      const size_t configured_max_batch_messages = max_send_batch_messages();
      const size_t configured_max_batch_payload_bytes = max_send_batch_payload_bytes();
      const bool metrics = metrics_enabled();
      batch.reserve(configured_max_batch_messages);
      views.reserve(configured_max_batch_messages);
      ResponseSendingClaim sender_claim(session->response_sender_active);

      for(;;)
        {
          batch.clear();
          views.clear();
          size_t batch_payload_bytes = 0;

          // Dequeue the first item, parking on the eventfd only when the
          // queue is truly empty.  Once we have at least one item we greedily
          // batch more without blocking; try_dequeue_batch takes the queue
          // mutex once for each small drain.
          ResponseItem item;
          for(;;)
            {
              if(!sender_claim.try_acquire())
                {
                  if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
                    return;
                  // A direct sender performs one nonblocking sendmsg. Yield
                  // until that frame finishes rather than adding a second
                  // condition variable to the session-lifetime machinery.
                  std::this_thread::yield();
                  continue;
                }
              if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
                return;
              if(session->response_queue.has_direct_response_tail())
                {
                  const std::vector<uint8_t> tail =
                    session->response_queue.take_direct_response_tail();
                  if(!tail.empty())
                    {
                      const uint64_t tail_start_ns = metrics ? metric_now_ns() : 0;
                      send_bytes(session->fd,tail);
                      if(metrics)
                        {
                          metric_count("server.response.direct_tail_frames");
                          metric_observe("server.response.direct_tail_ns",
                                         metric_now_ns() - tail_start_ns);
                        }
                    }
                }
              if(session->response_queue.try_dequeue_batch(&item,1) != 0)
                break;
              if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
                return;
              session->response_queue.prepare_to_sleep();
              // Keep ownership through this second dequeue. A worker must
              // not send claim-free alongside an item retained locally here.
              if(session->response_queue.try_dequeue_batch(&item,1) == 1)
                {
                  session->response_queue.cancel_sleep();
                  break;
                }
              if(__builtin_expect(session->closing.load(std::memory_order_acquire),0))
                return;
              // The sleep flag is release-stored before ownership is
              // released. Any subsequent enqueue observes it and writes the
              // eventfd; the second dequeue handles pre-release enqueues.
              sender_claim.release();
              session->response_queue.sleep();
              session->response_queue.cancel_sleep();
            }

          if(metrics && (item.metrics_enqueue_ns != 0))
            {
              const uint64_t dequeued_ns = metric_now_ns();
              if(dequeued_ns >= item.metrics_enqueue_ns)
                metric_observe("server.response.enqueue_to_dequeue_ns",
                               dequeued_ns - item.metrics_enqueue_ns);
            }
          batch_payload_bytes += item.payload.size();
          batch.push_back(std::move(item));

          // batch is non-empty here, so the byte cap alone governs how many
          // more small responses coalesce into this writev.
          while((batch.size() < configured_max_batch_messages) &&
                (batch_payload_bytes < configured_max_batch_payload_bytes))
            {
              if(session->response_queue.try_dequeue_batch(&item,1) == 0)
                break;
              if(metrics && (item.metrics_enqueue_ns != 0))
                {
                  const uint64_t dequeued_ns = metric_now_ns();
                  if(dequeued_ns >= item.metrics_enqueue_ns)
                    metric_observe("server.response.enqueue_to_dequeue_ns",
                                   dequeued_ns - item.metrics_enqueue_ns);
                }
              batch_payload_bytes += item.payload.size();
              batch.push_back(std::move(item));
            }

          for(size_t i = 0; i < batch.size(); ++i)
            {
              const auto &batch_item = batch[i];
              if(__builtin_expect(i + 1 < batch.size(),1))
                __builtin_prefetch(&batch[i + 1],0,1);
              views.emplace_back(OutboundMessageView{batch_item.request_id,
                                                     batch_item.opcode,
                                                     batch_item.status,
                                                     batch_item.payload.data(),
                                                     batch_item.payload.size(),
                                                     RequestCredentials{}});
            }

          const size_t batch_message_count = batch.size();
          metric_count("server.response.batches");
          metric_observe("server.response.batch_messages",batch_message_count);
          metric_observe("server.response.batch_payload_bytes",batch_payload_bytes);
          const uint64_t send_start_ns = metrics_enabled() ? metric_now_ns() : 0;
          send_messages(session->fd,views);
          if(send_start_ns != 0)
            metric_observe("server.response.send_ns",metric_now_ns() - send_start_ns);
          // Hold the claim throughout the local batch and its writev call.
          // Only after that write returns can a direct writer see a stream
          // with no locally retained outgoing frame.
          sender_claim.release();
        }
    }
  catch(const std::exception &)
    {
      close_client_session(session,true);
    }
}

void
serve_client(const int client_fd,
             const ClientInstanceID &client_instance_id,
             const std::shared_ptr<ServerState> &state,
             const std::shared_ptr<RequestExecutor> &executor,
             ClientOwnerRegistration owner_registration)
{
  (void)owner_registration;
  const auto session = std::make_shared<ClientSession>(client_fd,
                                                       state,
                                                       client_instance_id,
                                                       max_queued_responses_per_session());
  BufferedSocketReader socket_reader(client_fd);
  const size_t max_receive_batch_messages = executor->max_batch_messages();
  RequestExecutorShard::InlineScratch inline_scratch;
  ClientSenderThread sender(session);

  try
    {
      for(;;)
        {
          // Default-initialised: recv_message_header() (called from
          // recv_message_uninitialized) writes every field of recv_header
          // (magic, version, opcode, request_id, status, payload_size,
          // credentials.{uid,gid}) on the success path before any caller
          // reads them; on `read_fully` failure it returns false and we
          // break out of the loop without touching `recv_header`. So the
          // value-init memset that `= {}` would impose is dead work on
          // every received request. Mirrors the client-side optimization
          // in connection_pool.cpp::receiver_loop.
          MessageHeader recv_header;
          PooledByteBuffer recv_payload;

          if(!_recv_message_uninitialized(socket_reader,&recv_header,&recv_payload))
            break;
          const uint64_t read_complete_ns =
            metrics_enabled() ? metric_now_ns() : 0;

          std::vector<std::pair<MessageHeader,PooledByteBuffer>> batch;
          batch.reserve(std::min<size_t>(8,max_receive_batch_messages));
          batch.emplace_back(std::move(recv_header),std::move(recv_payload));

          // Greedily read additional complete messages that are already
          // buffered in socket_reader without issuing recv(). This amortises
          // the queue_mutex_ acquisition across multiple requests when the
          // client pipelines or when the kernel TCP buffer holds more than
          // one message.
          while(batch.size() < max_receive_batch_messages &&
                _try_recv_message_uninitialized(socket_reader,&recv_header,&recv_payload))
            batch.emplace_back(std::move(recv_header),std::move(recv_payload));

          // Lock-free increment: workers_mutex no longer protects this
          // counter. serve_request_batch or the inline completion guard does
          // the matching fetch_sub and notification on the hit-zero path;
          // the receive loop here just bumps the count. The metric histogram
          // has its own atomic, so we observe the post-increment value directly.
          const size_t batch_size = batch.size();
          const size_t active_after_increment =
            session->active_workers.fetch_add(batch_size,std::memory_order_acq_rel)
            + batch_size;
          metric_observe("server.session.active_workers",active_after_increment);

          // CT-006 / PR-026: submit_batch can throw mid-enqueue (bad_alloc
          // from try_enqueue push_back after part of the batch was admitted).
          // Subtracting the full batch_size here double-counts the
          // already-admitted items (their finish paths decrement too), so
          // active_workers never returns to 0 and serve_client's drain wait
          // deadlocks. submit_batch updates *enqueued_out after each admitted
          // item and before any throw, so enqueued_count holds the admitted
          // count even on the throwing path; only the not-admitted remainder
          // rolls back here. An accepted inline request sets enqueued to one
          // and its guard owns completion, including exceptional exits. Both
          // paths are entered at most once, so no retry can re-enqueue a
          // moved-from item.
          size_t enqueued = 0;
          try
            {
              const bool inline_completed =
                executor->try_inline_single_write(session,batch,inline_scratch,
                                                  read_complete_ns,&enqueued);
              if(!inline_completed)
                {
                  executor->submit_batch(session,batch,&enqueued);
                  const uint64_t submitted_ns =
                    (read_complete_ns != 0) ? metric_now_ns() : 0;
                  if((submitted_ns != 0) && (submitted_ns >= read_complete_ns))
                    metric_observe("server.frontend.read_to_submit_ns",
                                   submitted_ns - read_complete_ns);
                }
            }
          catch(...)
            {
              // enqueued reflects the admitted count at throw time.
              // CT-046: arithmetic lives in the pure helper
              // batch_rollback_not_admitted (common.hpp) so a unit test
              // can pin the remainder contract.
              const size_t not_admitted =
                batch_rollback_not_admitted(batch_size,enqueued);
              const size_t after_decrement =
                session->active_workers.fetch_sub(not_admitted,std::memory_order_acq_rel)
                - not_admitted;
              if(after_decrement == 0)
                {
                  // Coordinate with the cv.wait predicate at session
                  // shutdown: take + drop workers_mutex so the waiter's
                  // predicate evaluation can't race past the fetch_sub
                  // and miss the wake. Same pattern as ~HandleLease.
                  std::lock_guard<std::mutex> lock(session->workers_mutex);
                  (void)lock;
                  session->workers_cv.notify_one();
                }
              throw;
            }
        }
    }
  catch(const std::exception &error)
    {
      std::fprintf(stderr,"client session ended: %s\n",error.what());
    }
  catch(...)
    {
      std::fprintf(stderr,"client session ended: unknown exception\n");
    }


  {
    std::unique_lock<std::mutex> lock(session->workers_mutex);
    ++session->_workers_waiting;
    session->workers_cv.wait(lock,[&session] {
      return session->active_workers.load(std::memory_order_acquire) == 0;
    });
    --session->_workers_waiting;
  }

  // shutdown_socket=false here is intentional. serve_client's receive loop
  // exited because the client closed its write side (SHUT_WR — done sending
  // requests) or the socket errored; in the SHUT_WR case the client may
  // STILL be reading responses, and close_and_join(false) lets the sender
  // drain its remaining queued responses to that reader before parking and
  // (once closing is set) exiting. Passing true would ::shutdown(SHUT_RDWR)
  // the fd and EPIPE those final responses — a regression for the legitimate
  // "client writes all requests, half-closes, then reads all responses"
  // pattern. The misbehaving-client case (SHUT_WR then stops reading) where
  // the sender's writev would block is covered on the graceful-shutdown path
  // by the main thread's ::shutdown(fd,SHUT_RDWR) over all live fds; a
  // single stuck-on-a-slow-export-syscall worker is a known limitation
  // documented there.
  sender.close_and_join(false);

}
}

static volatile sig_atomic_t g_shutdown_requested = 0;

int
main(int argc, char **argv)
{
  vbaurfs::ServerConfig config;
  // Default to loopback only, but still require the shared-secret token unless
  // --insecure-no-auth is explicitly set: TCP loopback is not an auth boundary,
  // and any direct protocol client with the token can issue RPCs against
  // exported files. Power users who know what they're doing can
  // override with
  // --listen 0.0.0.0:9900 (or VBAURFS_SERVER_LISTEN=0.0.0.0:9900).
  std::string listen_endpoint{"127.0.0.1:9900"};
  bool dump_config = false;
  CLI::App app;
  vbaurfs::configure_cli(&app,&config,&listen_endpoint);
  app.add_flag("--dump-config",
               dump_config,
               "Print the resolved server config as INI and exit")
    ->configurable(false);

  // --version must bypass required-option validation (app.parse would throw
  // "export is required" first), so scan argv before parsing.
  for(int i = 1; i < argc; ++i)
    {
      if(std::strcmp(argv[i],"--version") == 0)
        {
          std::printf("vbaurfs-server %s\n",VBAURFS_VERSION);
          return 0;
        }
    }

  try
    {
      app.parse(argc,argv);
    }
  catch(const CLI::ParseError &error)
    {
      return app.exit(error);
    }

  try
    {
      if(vbaurfs::maybe_dump_config(app,dump_config))
        return 0;

      if(!config.auth_token_file.empty())
        {
          if(!config.auth_token.empty())
            throw std::invalid_argument("--auth-token and --auth-token-file are mutually exclusive");
          config.auth_token = vbaurfs::read_auth_token_file(config.auth_token_file);
        }

      config.endpoint = vbaurfs::parse_endpoint(listen_endpoint);
      vbaurfs::validate_server_config(config);
      vbaurfs::set_tcp_socket_buffer_sizes(config.tcp_send_buffer_size,
                                           config.tcp_recv_buffer_size);

      // Dump metrics on graceful exit (SIGINT/SIGTERM) so benchmarks can
      // collect server-side counters.
      std::atexit([] { vbaurfs::metric_dump(); });
      struct sigaction sa{};
      sa.sa_handler = [](int) { g_shutdown_requested = 1; };
      sigemptyset(&sa.sa_mask);
      sa.sa_flags = 0;
      ::sigaction(SIGTERM,&sa,nullptr);
      ::sigaction(SIGINT,&sa,nullptr);

      ::signal(SIGPIPE,SIG_IGN);

      // The FUSE kernel already applies the mounting client's umask to the
      // create mode before packing it into the request (the client does not
      // negotiate FUSE_CAP_DONT_MASK). openat2/mkdirat/mknodat would then
      // apply this server process's umask a second time, silently making
      // every created file/dir more restrictive than requested (e.g. umask
      // 0 + mode 0666 -> 0644 under a 0022 server umask). Clear our umask so
      // the syscall creates with exactly the client-masked mode. Must run
      // before worker threads spawn — umask is inherited per-thread at
      // creation and is process-wide thereafter.
      ::umask(0);

      config.export_root = vbaurfs::canonical_export_root(config.export_root);

      // stat fully populates st on success; we throw before reading on
      // failure. This is one-shot startup code, so the win is symmetry
      // with the per-RPC sites above rather than throughput.
      struct stat st;
      if(::stat(config.export_root.c_str(),&st) != 0)
        throw std::system_error(errno,std::generic_category(),"stat export root");
      if(!S_ISDIR(st.st_mode))
        throw std::invalid_argument("export root must be a directory");

      auto state = std::make_shared<vbaurfs::ServerState>(config.export_root,
                                                          config.read_only);
      auto executor = std::make_shared<vbaurfs::RequestExecutor>(config.worker_count,
                                                                 config.worker_count * 64);
      const int listen_fd = vbaurfs::listen_tcp(config.endpoint.host,
                                                config.endpoint.port,
                                                128);

      std::cout << "vbaurfs-server exporting " << state->export_root()
                << " on " << config.endpoint.host << ':' << config.endpoint.port
                << " with " << config.worker_count << " workers";
      if(config.auth_token.empty())
        {
          if(config.insecure_no_auth)
            std::cout << " [INSECURE: no auth, no encryption]";
        }
      else
        {
          std::cout << " [auth token required]";
        }
      std::cout << std::endl;

      const std::string server_auth_token = config.auth_token;

      auto tracker = std::make_shared<ThreadTracker>();
      auto live_client_mutex = std::make_shared<std::mutex>();
      auto live_client_fds = std::make_shared<std::unordered_set<int>>();
      auto pending_handshakes = std::make_shared<std::atomic<size_t>>(0);
      const size_t max_pending_handshakes = config.max_pending_handshakes;
      const size_t max_sessions = config.max_sessions;
      for(;;)
        {
          tracker->reap();
          if(g_shutdown_requested)
            break;

          pollfd pfd{listen_fd,POLLIN,0};
          const int poll_rv = ::poll(&pfd,1,200);
          if(poll_rv < 0)
            {
              if(errno == EINTR)
                continue;
              throw std::system_error(errno,std::generic_category(),"poll listen socket");
            }
          if(poll_rv == 0)
            continue;

          const int client_fd = ::accept4(listen_fd,nullptr,nullptr,SOCK_CLOEXEC);
          if(client_fd < 0)
            {
              if(errno == EINTR)
                continue;
              // Transient resource exhaustion (process fd table full, kernel
              // out of memory, aborted/protocol-dropped connection) must not
              // crash the whole server: sleep briefly and keep serving the
              // existing clients instead of throwing out of the accept loop
              // and exiting. A burst of connections (or a leak elsewhere) no
              // longer takes the daemon down permanently.
              if(errno == EMFILE || errno == ENFILE || errno == ENOMEM ||
                 errno == ECONNABORTED || errno == EPROTO || errno == EPERM)
                {
                  std::this_thread::sleep_for(std::chrono::milliseconds(10));
                  continue;
                }
              throw std::system_error(errno,std::generic_category(),"accept4");
            }

          // Bound concurrent authenticated sessions. Pending (unauthenticated)
          // handshakes are already bounded by max_pending_handshakes above;
          // this caps the post-auth population so a connection burst can't
          // grow memory and fds without limit. live_client_fds holds exactly
          // the authenticated session fds (inserted after handshake, erased on
          // close), so its size is the live session count.
          {
            std::lock_guard<std::mutex> lock(*live_client_mutex);
            if(live_client_fds->size() >= max_sessions)
              {
                ::close(client_fd);
                continue;
              }
          }

          vbaurfs::tune_tcp_socket(client_fd);

          if(!vbaurfs::try_acquire_pending_handshake(pending_handshakes,
                                                     max_pending_handshakes))
            {
              ::close(client_fd);
              continue;
            }

          std::thread client_thread;
          try
            {
              client_thread = std::thread([client_fd,
                                           state,
                                           executor,
                                           tracker,
                                           live_client_mutex,
                                           live_client_fds,
                                           pending_handshakes,
                                           server_auth_token,
                                           max_sessions]() mutable {
            struct ThreadCompletion
            {
              std::shared_ptr<ThreadTracker> tracker;

              ~ThreadCompletion() noexcept
              {
                try
                  {
                    tracker->mark_done(std::this_thread::get_id());
                  }
                catch(...)
                  {}
              }
            };

            struct AcceptedClientFd
            {
              int fd;
              std::shared_ptr<std::mutex> live_mutex;
              std::shared_ptr<std::unordered_set<int>> live_fds;
              bool live_registered = false;

              ~AcceptedClientFd() noexcept
              {
                close();
              }

              void mark_live() noexcept
              {
                live_registered = true;
              }

              void close() noexcept
              {
                if(fd < 0)
                  return;
                if(live_registered)
                  {
                    try
                      {
                        std::lock_guard<std::mutex> lock(*live_mutex);
                        live_fds->erase(fd);
                      }
                    catch(...)
                      {}
                    live_registered = false;
                  }
                ::close(fd);
                fd = -1;
              }
            };

            ThreadCompletion thread_completion{tracker};
            vbaurfs::PendingHandshakeSlot pending_slot(pending_handshakes);
            AcceptedClientFd accepted_client{client_fd,
                                            live_client_mutex,
                                            live_client_fds};
            vbaurfs::ClientInstanceID client_instance_id;
            try
              {
                struct timeval tv = {5, 0};
                ::setsockopt(client_fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof(tv));
                client_instance_id =
                  vbaurfs::_read_client_handshake(client_fd,
                                                  server_auth_token,
                                                  std::chrono::seconds(5));

                // Handshake timeout is only for unauthenticated sockets; normal
                // shutdown wakes established sessions with shutdown(SHUT_RDWR).
                // Post-handshake reads block indefinitely — a literal read
                // timeout would fire on the client's warm idle keepalive
                // connections (min_connections, held forever by design). Dead
                // peers (crash/network drop) are instead reaped by TCP
                // keepalive enabled in tune_tcp_socket(): the blocked recv()
                // returns an error once keepalive fails, tearing down the
                // session and freeing this thread.
                tv = {0, 0};
                ::setsockopt(client_fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof(tv));
              }
            catch(...)
              {
                return;
              }
            pending_slot.release();

            try
              {
                auto owner_registration =
                  vbaurfs::ClientOwnerRegistration(state,client_instance_id);

                {
                  std::lock_guard<std::mutex> lock(*live_client_mutex);
                  if(g_shutdown_requested)
                    {
                      return;
                    }
                  // CT-049: re-check the session cap here - the accept-time
                  // check ran before this connection's (and any competing
                  // connection's) handshake, so N connections admitted in
                  // the same window would all insert and exceed the cap.
                  // Return without an explicit close: AcceptedClientFd's
                  // destructor owns the fd and closes it exactly once (the
                  // pending-handshake slot was released earlier by
                  // pending_slot.release()).
                  if(live_client_fds->size() >= max_sessions)
                    {
                      return;
                    }
                  live_client_fds->insert(client_fd);
                }
                accepted_client.mark_live();

                vbaurfs::serve_client(client_fd,
                                      client_instance_id,
                                      state,
                                      executor,
                                      std::move(owner_registration));
              }
            catch(...)
              {}
          });
            }
          catch(...)
            {
              pending_handshakes->fetch_sub(1,std::memory_order_acq_rel);
              ::close(client_fd);
              continue;
            }
          try
            {
              tracker->add(std::move(client_thread));
            }
          catch(...)
            {
              continue;
            }
        }

      ::close(listen_fd);
      {
        std::lock_guard<std::mutex> lock(*live_client_mutex);
        // Shutting down every live client fd unblocks both the receiver
        // (recv returns EOF) and the sender (writev returns EPIPE) of each
        // session, so the serve_client threads can drain and exit. This
        // handles a client that is alive but not reading (which would
        // otherwise leave the sender blocked in writev indefinitely).
        //
        // KNOWN LIMITATION: this does NOT interrupt a worker that is blocked
        // on a slow EXPORT syscall — either a pread/fsync/fallocate on the
        // backing file behind an open handle, or a SyncFs request parked in
        // sync_export()'s group-commit condition-variable wait (that cv is
        // unrelated to the client socket, so ::shutdown cannot wake it; the
        // same applies while the worker itself is executing syncfs on the
        // whole backing filesystem). ::shutdown on the client socket only
        // affects the client socket; the export fd is a separate descriptor
        // the worker is stuck in the kernel on. serve_client waits for
        // active_workers==0 before joining the sender, so a single stuck
        // worker pins its serve_client thread, which pins join_all below, and
        // the server will not exit until that syscall returns. This only
        // manifests when the export root is on a slow/unresponsive filesystem
        // (e.g. a hard-mounted network backing store); a local export returns
        // promptly. A proper fix would need to interrupt blocked export-fd
        // syscalls (thread-directed signals or closing the in-flight handle
        // fds), both of which are invasive; until then, kill -9 the server if
        // it hangs on shutdown against a stuck export.
        for(const int fd : *live_client_fds)
          ::shutdown(fd,SHUT_RDWR);
      }
      tracker->join_all();
    }
  catch(const std::exception &error)
    {
      std::fprintf(stderr,"vbaurfs-server: %s\n",error.what());
      return 1;
    }
}
