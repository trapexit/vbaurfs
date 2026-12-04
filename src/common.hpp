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

#pragma once

#include <algorithm>
#include <array>
#include <cassert>
#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <endian.h>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statvfs.h>

#include "raw_buffer.hpp"

namespace vbaurfs
{
constexpr uint32_t kProtocolMagic = 0x56424155U;
// Bumped to 9 for the handshake ACK (server now replies to the client
// handshake so auth/version rejections surface as a clean startup error
// instead of an opaque later transport break).
// Bumped to 11 for the rename2 flags field on the Rename payload
// (docs/posix.md P-11): an old client would omit the trailing flags
// u32 and desynchronize the server's payload reader, so the version
// must reject mixed pairs at the handshake. v12 adds owner/PID fields to
// Lock/GetLock and append transaction fields to WriteFH. (v10 introduced
// the Lock/GetLock opcodes; v11 added rename2 flags.) v13 adds the optional
// regular-file OpenReadFH opcode; peers remain version-pinned rather than
// risking an unknown-opcode connection failure during an open fallback.
// v14 returns post-change struct stat data from successful Chmod/FChmod RPCs,
// allowing the FUSE setattr path to consume its mandatory attribute refresh
// without a second GetAttr/FGetAttr round trip.
// v15 returns the fstat data already collected during Create, allowing the
// client to construct libfuse's create entry without a second FGetAttr.
// v16 adds kWriteCachePositional so delayed kernel writeback on a guessed
// O_APPEND handle is never silently converted into a legacy EOF append.
// v17 appends the backend st_dev to every stat record so the client can key
// hardlinked names of one backing inode to one kernel inode.
// v18 adds kWriteSync: a positioned WriteFH that also runs fsync/fdatasync
// on success, so an fsync with one buffered chunk left costs one RPC.
constexpr uint16_t kProtocolVersion = 18;
constexpr uint32_t kOpenReadPrefetchSize = 4096U;
constexpr uint32_t kHandshakeMagic = 0x56424148U;
constexpr size_t kHandshakeFixedSize = 28;
// Server -> client handshake acknowledgement: [magic:4][version:2][status:2].
constexpr size_t kHandshakeAckSize = 8;
constexpr uint16_t kHandshakeAckOk = 0;
constexpr uint16_t kHandshakeAckVersionMismatch = 1;
constexpr uint16_t kHandshakeAckAuthFailed = 2;
constexpr size_t kWireMessageHeaderSize = 32;
constexpr uint32_t kInvalidCredentialID = UINT32_MAX;
constexpr size_t kMaxPayloadSize = 16U * 1024U * 1024U;
constexpr uint32_t kMaxReadRequestSize = 8U * 1024U * 1024U;

// CT-037: the read/write split loops' chunk arithmetic as a pure
// helper so it is unit-pinned without driving an 8 MiB request through
// FUSE (the mount's max_read negotiation caps kernel requests below
// this). Both loops compute the next chunk exactly as this function.
constexpr uint32_t read_write_chunk_size(const uint64_t remaining,
                                         const uint32_t cap) noexcept
{
  return static_cast<uint32_t>(remaining >= cap ? cap : remaining);
}
constexpr uint32_t kMaxWriteSize = 8U * 1024U * 1024U;
constexpr uint32_t kWriteAppendBegin = 1U;
constexpr uint32_t kWriteAppendEnd = 2U;
constexpr uint32_t kWriteAppendAbort = 4U;
// v16: WriteFH is a positional delayed-writeback operation, not an append
// transaction. Valid only by itself with append_tx_id=logical_size=0.
constexpr uint32_t kWriteCachePositional = 8U;
// v18: after a complete positioned write, the server runs fsync (or
// fdatasync with kWriteSyncData) before replying. Valid only on a txless
// positioned write without kWriteCachePositional; a sync failure fails the
// RPC after the bytes were written (wrote is not reported).
constexpr uint32_t kWriteSync = 16U;
constexpr uint32_t kWriteSyncData = 32U;

// CT-002 / PR-005: the shipped --fuse-max-pages default (512, see client.cpp)
// is tuned for 4 KiB-page kernels. Pure clamp: returns the largest page count
// that satisfies pages * page_size <= kMaxWriteSize, or `kFuseMaxPagesPages`
// input when it already fits. Defined here (header-only, pure) so both the
// client config assembly and the unit tests link it directly.
inline uint32_t
default_fuse_max_pages(const uint32_t requested_pages, const long page_size)
{
  if(page_size <= 0)
    return requested_pages;
  const uint64_t max_allowed =
    static_cast<uint64_t>(kMaxWriteSize) / static_cast<uint64_t>(page_size);
  if(static_cast<uint64_t>(requested_pages) <= max_allowed)
    return requested_pages;
  return static_cast<uint32_t>(max_allowed);
}
constexpr int kDefaultTcpSocketBufferSize = 4 * 1024 * 1024;

// Privileged xattr namespaces the server refuses on get/set/remove (EPERM)
// and filters from listxattr: security.* (file capabilities, LSM labels)
// and trusted.*. Shared so the client can answer a getxattr the server
// would reject without a round trip.
inline bool xattr_namespace_restricted(const std::string_view name) noexcept
{
  return (name.compare(0,9,"security.") == 0) ||
         (name.compare(0,8,"trusted.") == 0);
}

inline uint16_t read_be16(const uint8_t *data)
{
  uint16_t value;
  std::memcpy(&value,data,sizeof(value));
  return be16toh(value);
}

inline uint32_t read_be32(const uint8_t *data)
{
  uint32_t value;
  std::memcpy(&value,data,sizeof(value));
  return be32toh(value);
}

inline uint64_t read_be64(const uint8_t *data)
{
  uint64_t value;
  std::memcpy(&value,data,sizeof(value));
  return be64toh(value);
}

inline void store_be16(uint8_t *out, const uint16_t value)
{
  const uint16_t encoded = htobe16(value);
  std::memcpy(out,&encoded,sizeof(encoded));
}

inline void store_be32(uint8_t *out, const uint32_t value)
{
  const uint32_t encoded = htobe32(value);
  std::memcpy(out,&encoded,sizeof(encoded));
}

inline void store_be64(uint8_t *out, const uint64_t value)
{
  const uint64_t encoded = htobe64(value);
  std::memcpy(out,&encoded,sizeof(encoded));
}

// Wire sizes for fixed-layout serializers. Pre-reserving avoids the
// growth-by-doubling realloc cascade in BufferWriter's underlying vector.
constexpr size_t kStatWireSize    = 96;
constexpr size_t kStatxWireSize   = 126;
constexpr size_t kStatvfsWireSize = 72;

struct RequestCredentials
{
  uint32_t uid = kInvalidCredentialID;
  uint32_t gid = kInvalidCredentialID;

  bool valid() const noexcept
  {
    return (uid != kInvalidCredentialID) && (gid != kInvalidCredentialID);
  }
};

struct ClientInstanceID
{
  uint64_t high = 0;
  uint64_t low = 0;

  bool valid() const noexcept
  {
    return (high != 0) || (low != 0);
  }

  bool operator==(const ClientInstanceID &other) const noexcept
  {
    return (high == other.high) && (low == other.low);
  }
};

enum class Opcode : uint16_t
{
  Hello = 1,
  GetAttr = 2,
  ReadDir = 3,
  Read = 4,
  ReadLink = 5,
  StatFs = 6,
  Mkdir = 7,
  Unlink = 8,
  Rmdir = 9,
  Rename = 10,
  Truncate = 11,
  Open = 12,
  Create = 13,
  Write = 14,
  SetXattr = 15,
  GetXattr = 16,
  ListXattr = 17,
  RemoveXattr = 18,
  Release = 19,
  FGetAttr = 20,
  FTruncate = 21,
  ReadFH = 22,
  WriteFH = 23,
  Chmod = 24,
  FChmod = 25,
  Chown = 26,
  FChown = 27,
  Utimens = 28,
  FUTimens = 29,
  Symlink = 30,
  Link = 31,
  Mknod = 32,
  FSync = 33,
  FSyncDir = 34,
  FAllocate = 35,
  SyncFs = 36,
  CopyFileRange = 37,
  StatX = 38,
  StatXFH = 39,
  ReadDirFH = 40,
  ReadDirPlus = 41,
  ReadDirPlusFH = 42,
  Flock = 43,
  BenchmarkSink = 44,
  BenchmarkSource = 45,
  // POSIX record locks (docs/posix.md P-2). Lock performs F_SETLK-style
  // set/unset against independent owner open file descriptions; GetLock
  // performs F_GETLK (returns the conflicting lock, if any).
  Lock = 46,
  GetLock = 47,
  // Ordinary read-only Open plus a bounded offset-zero prefetch. The server
  // returns a real retained file handle, never a later path-based read.
  OpenReadFH = 48,
  _Count,               // sentinel for compile-time bounds checks
};

const char *opcode_name(Opcode opcode) noexcept;

// FUSE forwards the kernel's internal FMODE_EXEC bit. It is not the
// distinct user-facing O_EXEC flag and is not a valid openat2 flag.
constexpr int kKernelInternalExecFlag = 0x20;

int sanitize_open_flags(int flags);
int sanitize_existing_open_flags(int flags);

struct MessageHeader
{
  uint32_t magic;
  uint16_t version;
  Opcode opcode;
  uint64_t request_id;
  int32_t status;
  uint32_t payload_size;
  RequestCredentials credentials;
};

class EncodedMessageHeaderView
{
public:
  explicit EncodedMessageHeaderView(const std::array<uint8_t,kWireMessageHeaderSize> &data) noexcept
    : _data(data.data())
  {}

  static EncodedMessageHeaderView
  from_buffer(const uint8_t *data, const size_t size)
  {
    if((data == nullptr) || (size != kWireMessageHeaderSize))
      throw std::invalid_argument("encoded message header must be 32 bytes");
    return EncodedMessageHeaderView(data);
  }

  const uint8_t *data() const noexcept { return _data; }

private:
  explicit EncodedMessageHeaderView(const uint8_t *data) noexcept
    : _data(data)
  {}

  const uint8_t *_data;
};

struct OutboundMessageView
{
  uint64_t request_id;
  Opcode opcode;
  int32_t status;
  const uint8_t *payload_data;
  size_t payload_size;
  RequestCredentials credentials;
};

class BufferView
{
public:
  BufferView() = default;
  BufferView(const uint8_t *data, const size_t size) noexcept
    : _data(data),
      _size(size)
  {}
  explicit
BufferView(const std::vector<uint8_t> &data) noexcept
    : BufferView(data.data(),data.size())
  {}
  explicit
BufferView(const RawByteBuffer &data) noexcept
    : BufferView(data.data(),data.size())
  {}

  const uint8_t *data() const noexcept { return _data; }
  size_t size() const noexcept { return _size; }

private:
  const uint8_t *_data = nullptr;
  size_t _size = 0;
};

struct Endpoint
{
  std::string host;
  uint16_t port;
};

struct StatxTimestamp
{
  int64_t tv_sec;
  uint32_t tv_nsec;
};

struct StatxData
{
  uint32_t mask;
  uint32_t blksize;
  uint64_t attributes;
  uint32_t nlink;
  uint32_t uid;
  uint32_t gid;
  uint16_t mode;
  uint64_t ino;
  uint64_t size;
  uint64_t blocks;
  uint64_t attributes_mask;
  StatxTimestamp atime;
  StatxTimestamp btime;
  StatxTimestamp ctime;
  StatxTimestamp mtime;
  uint32_t rdev_major;
  uint32_t rdev_minor;
  uint32_t dev_major;
  uint32_t dev_minor;
};

class BufferWriter
{
public:
  // Trivial accessors stay inline so serializers avoid cross-TU calls.
  // Fixed-size writes use resize+memcpy; bulk bytes use insert to avoid
  // value-initialising large appended ranges before copying over them.
  void reserve(const size_t size)
  {
    _data.reserve(size);
  }
  size_t size() const noexcept
  {
    return _data.size();
  }
  void overwrite_u32(const size_t offset, const uint32_t value)
  {
    if(__builtin_expect(offset > _data.size() || (_data.size() - offset) < sizeof(uint32_t),0))
      throw std::runtime_error("protocol overwrite out of range");
    const uint32_t encoded = htobe32(value);
    std::memcpy(_data.data() + offset,&encoded,sizeof(encoded));
  }
  void u16(const uint16_t value)
  {
    const uint16_t encoded = htobe16(value);
    append_fixed(&encoded,sizeof(encoded));
  }
  void u32(const uint32_t value)
  {
    const uint32_t encoded = htobe32(value);
    append_fixed(&encoded,sizeof(encoded));
  }
  void i32(const int32_t value)
  {
    u32(static_cast<uint32_t>(value));
  }
  void u64(const uint64_t value)
  {
    const uint64_t encoded = htobe64(value);
    append_fixed(&encoded,sizeof(encoded));
  }
  void i64(const int64_t value)
  {
    u64(static_cast<uint64_t>(value));
  }
  // vector::resize value-initialises new uint8_t elements before memcpy would
  // overwrite them. insert copies the range directly into new storage and
  // grows geometrically; an exact reserve() first would defeat that and make
  // repeated appends past capacity reallocate on every call.
  void bytes(const void *data, const size_t size)
  {
    if(size == 0)
      return;
    const auto *src = static_cast<const uint8_t *>(data);
    _data.insert(_data.end(), src, src + size);
  }
  void string(const char *data, const size_t size)
  {
    if(size > std::numeric_limits<uint32_t>::max())
      throw std::runtime_error("string too large for protocol");
    u32(static_cast<uint32_t>(size));
    bytes(data,size);
  }

  // Returning the vector by move is a tiny hot wrapper; keep it inline.
  std::vector<uint8_t> take()
  {
    return std::move(_data);
  }

private:
  // Small fixed-width fields are clearer as resize+memcpy; bulk ranges go
  // through bytes() above.
  void append_fixed(const void *src, const size_t n)
  {
    const size_t off = _data.size();
    if(__builtin_expect(n > _data.max_size() || off > _data.max_size() - n,0))
      throw std::runtime_error("protocol append overflow");
    _data.resize(off + n);
    std::memcpy(_data.data() + off, src, n);
  }

  std::vector<uint8_t> _data;
};

class BufferReader
{
public:
  explicit
BufferReader(const std::vector<uint8_t> &data)
    : BufferReader(BufferView(data))
  {}
  explicit
BufferReader(const RawByteBuffer &data)
    : BufferReader(BufferView(data))
  {}
  explicit
BufferReader(const BufferView data)
    : _data(data.data()),
      _size(data.size()),
      _offset(0)
  {}

  // Fixed-size readers are defined inline so callers in client.cpp / server.cpp
  // skip the cross-TU function-call overhead. deserialize_stat alone reads 14
  // fields per RPC response; out-of-line dispatch was measurable on metadata-
  // heavy workloads. The error-path branch is left unannotated (cold) so the
  // happy path remains a few inline instructions.
  uint16_t u16()
  {
    if(__builtin_expect((_offset + sizeof(uint16_t)) > _size,0))
      throw std::runtime_error("short protocol read");
    uint16_t value;
    std::memcpy(&value,_data + _offset,sizeof(value));
    _offset += sizeof(uint16_t);
    return be16toh(value);
  }
  uint32_t u32()
  {
    if(__builtin_expect((_offset + sizeof(uint32_t)) > _size,0))
      throw std::runtime_error("short protocol read");
    uint32_t value;
    std::memcpy(&value,_data + _offset,sizeof(value));
    _offset += sizeof(uint32_t);
    return be32toh(value);
  }
  int32_t i32()
  {
    return static_cast<int32_t>(u32());
  }
  uint64_t u64()
  {
    if(__builtin_expect((_offset + sizeof(uint64_t)) > _size,0))
      throw std::runtime_error("short protocol read");
    uint64_t value;
    std::memcpy(&value,_data + _offset,sizeof(value));
    _offset += sizeof(uint64_t);
    return be64toh(value);
  }
  int64_t i64()
  {
    return static_cast<int64_t>(u64());
  }
  // Inline so per-entry readdir parsing skips the cross-TU jump (one
  // bytes_view per dir entry name). Unsigned-overflow-safe range check
  // mirrors the out-of-line predecessor.
  const uint8_t *bytes_view(const size_t size)
  {
    if(__builtin_expect((_offset > _size) || (size > (_size - _offset)),0))
      throw std::runtime_error("short protocol read");
    const uint8_t *ptr = (size == 0) ? nullptr : (_data + _offset);
    _offset += size;
    return ptr;
  }
  // Inline so the server's per-RPC path-decode (one string_view per
  // dispatch, 25+ call sites in server.cpp) skips the cross-TU jump.
  // Bodies are just u32() + bytes_view() + a 16-byte string_view ctor —
  // both u32 and bytes_view are themselves inline. string() is kept
  // symmetric for callers that need an owning copy.
  std::string string()
  {
    const std::string_view view(string_view());
    return std::string(view);
  }
  // Length-prefixed string read that returns a non-owning view into the
  // underlying payload buffer. Cheaper than string() for transient reads
  // like decode_path where the result is consumed before the payload is
  // freed. Caller must not retain the view past the BufferReader's owner.
  std::string_view string_view()
  {
    const uint32_t size = u32();
    const uint8_t *ptr = bytes_view(size);
    if(size == 0)
      return {};
    return std::string_view(reinterpret_cast<const char *>(ptr),size);
  }
  // Inline: every RPC parse path ends with expect_end(), so the cross-TU
  // call dominated trivial response decoders (e.g. unlink/rmdir/mkdir).
  void expect_end() const
  {
    if(__builtin_expect(_offset != _size,0))
      throw std::runtime_error("unexpected trailing protocol bytes");
  }

private:
  const uint8_t *_data;
  size_t _size;
  size_t _offset;
};

class RpcError : public std::runtime_error
{
public:
  // Inline because every -errno return path constructs an RpcError —
  // 80+ throw sites across server.cpp / client.cpp / connection_pool.cpp,
  // including cold paths (cache-miss negative cache hits in client) and
  // syscall failure unwinds (server). Body is just the runtime_error
  // delegation plus a single int store; out-of-line dispatch was a
  // function-call per throw for nothing.
  RpcError(const int errnum, const std::string &message)
    : std::runtime_error(message),
      _errnum(errnum)
  {}

  // Inline because every FUSE callback ends with a catch(const RpcError &)
  // that calls error.errnum() to translate to a -errno return — 50+ call
  // sites across client.cpp. Body is one int load; cross-TU dispatch was a
  // function-call per error return.
  int errnum() const noexcept { return _errnum; }

  // CT-004 / PR-009: the peer-authored wire status is decoded unchecked and
  // becomes this errnum, so it can be any int32. Shared mapping for every
  // consumer that turns an RpcError into a kernel-facing errno (fuse_guard):
  // statuses in the errno domain [1,4095] pass through negated; anything else
  // (garbage, 0, negative, out of range - including INT32_MIN, whose negation
  // is signed-overflow UB) collapses to -EIO.
  static int fuse_status_from_errnum(const int errnum)
  {
    return (errnum >= 1 && errnum <= 4095) ? -errnum : -EIO;
  }

private:
  int _errnum;
};

bool read_fully(int fd, void *data, size_t size);
[[noreturn]] void throw_errno(const std::string &message);

inline void cpu_relax() noexcept
{
#if defined(__x86_64__) || defined(__i386__)
  __builtin_ia32_pause();
#elif defined(__aarch64__) || defined(__arm__)
  asm volatile("yield" ::: "memory");
#else
  std::this_thread::yield();
#endif
}

// Where a steady-state SO_RCVTIMEO/SO_SNDTIMEO expiry fired. Idle header
// waits retry (a healthy pooled connection must survive long silences);
// a partial message or a blocked send poisons the wire framing/sender
// state and must fail the connection.
enum class SocketTimeoutContext
{
  Idle,
  Partial,
  Send
};

// Thrown when a steady-state socket timeout (fixed SO_RCVTIMEO/SO_SNDTIMEO
// from --io-timeout-ms) fires. Carries the classification the caller needs
// to decide retry-vs-fail: an Idle stall (no bytes of the current message
// consumed) is retryable by the reader loop; Partial/Send stalls poison
// the wire framing and must fail the connection.
class SocketStallError : public std::exception
{
public:
  explicit
SocketStallError(const SocketTimeoutContext context) noexcept
    : _context(context)
  {}

  SocketTimeoutContext context() const noexcept { return _context; }

  const char *what() const noexcept override
  {
    return "socket timeout (io-timeout-ms)";
  }

private:
  SocketTimeoutContext _context;
};

class BufferedSocketReader
{
public:
  explicit
BufferedSocketReader(const int fd, const size_t capacity = 65536)
    : _fd(fd),
      _buf(capacity),
      _pos(0),
      _end(0)
  {}

  // Read exactly n bytes into dst.
  // Returns false on orderly EOF; throws on transport error. A steady-state
  // socket timeout (--io-timeout-ms) surfaces as SocketStallError. The
  // classification is authoritative here: bytes already memcpy'd into the
  // caller's buffer are no longer visible via peek(), so only this method
  // can detect a torn message. Idle means no byte of THIS read was consumed
  // (safe to retry at a message boundary); Partial means bytes were
  // delivered and the framing is torn — callers must fail the connection.
  bool read_exactly(void *dst, const size_t n)
  {
    auto *d = reinterpret_cast<uint8_t *>(dst);
    size_t remaining = n;

    while(remaining > 0)
      {
        if(_pos < _end)
          {
            const size_t avail = _end - _pos;
            const size_t copy = std::min(remaining, avail);
            std::memcpy(d, _buf.data() + _pos, copy);
            _pos += copy;
            d += copy;
            remaining -= copy;
            if(remaining == 0)
              return true;
          }

        const size_t delivered = n - remaining;
        try
          {
            // Buffer exhausted: for large reads bypass to avoid extra copy.
            if(remaining >= _buf.size())
              return read_fully(_fd, d, remaining);

            if(!refill())
              return false;
          }
        catch(SocketStallError &error)
          {
            // Bytes already handed to the caller upgrade an Idle stall to
            // Partial: the message is torn mid-flight regardless of where
            // this particular syscall stopped.
            if(delivered > 0)
              throw SocketStallError(SocketTimeoutContext::Partial);
            throw;
          }
      }

    return true;
  }

  // Non-blocking peek at up to n buffered bytes. Returns nullptr if fewer than
  // n bytes are available (no recv() is issued). The pointer is valid only
  // until the next mutating operation on this reader.
  const uint8_t *peek(size_t n) const
  {
    if(_end - _pos < n)
      return nullptr;
    return _buf.data() + _pos;
  }

  // Consume n bytes from the buffer. The contract is that at least n bytes
  // were previously peek()ed/read_exactly()ed; clamp to the available bytes so
  // a contract violation can never push _pos past _end (which would make the
  // next peek() compute a wrapping _end - _pos and return an out-of-bounds
  // pointer). All current callers honor the contract, so the clamp is a
  // defensive no-op on the hot path.
  void consume(size_t n)
  {
    const size_t available = _end - _pos;
    _pos += (n <= available) ? n : available;
  }

private:
  bool refill()
  {
    for(;;)
      {
        const ssize_t rv = ::recv(_fd, _buf.data(), _buf.size(), 0);
        if(rv > 0)
          {
            _pos = 0;
            _end = static_cast<size_t>(rv);
            return true;
          }
        if(rv == 0)
          return false;
        if(errno == EINTR)
          continue;
        // A fixed steady-state SO_RCVTIMEO surfaces as EAGAIN. Throw in
        // every case: the buffer is always empty at this call site
        // (read_exactly drains before refilling), so the caller cannot
        // distinguish idle from mid-message here — reader_loop owns the
        // retry-vs-fail decision using the buffer state and in-flight
        // count.
        if((errno == EAGAIN) || (errno == EWOULDBLOCK))
          throw SocketStallError(SocketTimeoutContext::Idle);
        throw_errno("recv");
      }
  }

  int _fd;
  std::vector<uint8_t> _buf;
  size_t _pos;
  size_t _end;
};

void send_message(int fd,
                  uint64_t request_id,
                  Opcode opcode,
                  int32_t status,
                  const std::vector<uint8_t> &payload_prefix,
                  const uint8_t *payload_suffix_data,
                  size_t payload_suffix_size,
                  const RequestCredentials &credentials = {});
// Send one request frame (status 0, no payload suffix) without ever blocking
// for socket-buffer space. WouldBlock: nothing was written (buffer full).
// Partial: a prefix of the frame is on the wire and *unsent holds the
// remaining bytes, which must be written next, before any other frame.
// Throws like send_message on socket errors.
enum class TrySendResult { Sent, Partial, WouldBlock };
TrySendResult try_send_message(int fd,
                               uint64_t request_id,
                               Opcode opcode,
                               const std::vector<uint8_t> &payload,
                               const RequestCredentials &credentials,
                               std::vector<uint8_t> *unsent);
// General frame form: preserve status and borrow a payload suffix without
// copying it into a temporary vector. Prefix and suffix pointers must remain
// valid for the call; *unsent owns the remaining bytes if Partial is returned.
TrySendResult try_send_message(int fd,
                               uint64_t request_id,
                               Opcode opcode,
                               int32_t status,
                               const std::vector<uint8_t> &payload_prefix,
                               const uint8_t *payload_suffix_data,
                               size_t payload_suffix_size,
                               const RequestCredentials &credentials,
                               std::vector<uint8_t> *unsent);
// Blocking write of raw bytes (a frame tail left by try_send_message).
void send_bytes(int fd, const std::vector<uint8_t> &bytes);
void send_messages(int fd, const std::vector<OutboundMessageView> &messages);
void decode_message_header(EncodedMessageHeaderView raw, MessageHeader *header);
bool recv_message_header(BufferedSocketReader &reader, MessageHeader *header);

// Steady-state socket stall bound (--io-timeout-ms / VBAURFS_CLIENT_IO_TIMEOUT_MS).
// 0 disables (unbounded blocking, historical default). Applied once per
// connection as fixed SO_RCVTIMEO/SO_SNDTIMEO — no per-syscall setsockopt.
void set_io_timeout_ms(uint64_t timeout_ms) noexcept;

// Arm the steady-state timeouts on fd (no-op when disabled). Called once
// per connection after the handshake, before reader/sender threads start.
void arm_steady_state_socket_timeouts(int fd);

int connect_tcp(const std::string &host, uint16_t port);
int listen_tcp(const std::string &host, uint16_t port, int backlog);
void set_tcp_socket_buffer_sizes(int send_buffer_size, int recv_buffer_size);
void tune_tcp_socket(int fd);
// Clear O_NONBLOCK on fd (restore blocking mode). Returns false if the
// underlying fcntl(F_GETFL/F_SETFL) failed, so a caller that requires a
// blocking fd can treat that as an error rather than silently proceeding
// with a non-blocking descriptor.
bool set_fd_blocking(int fd) noexcept;

Endpoint parse_endpoint(const std::string &value);
std::string canonical_export_root(const std::string &path);
std::string read_auth_token_file(const std::string &path);
std::string redact_config_auth_token(std::string config);
// Normalize a FUSE remote path into a relative path safe for openat-style
// export-root access. Empty, "/", and paths containing only slashes/dots map
// to ".". NUL bytes and ".." path components are rejected.
void normalize_remote_path_into(std::string *out, std::string_view remote_path);
// Append-into-out variant: clears `*out` and writes the resolved path into
// it, reusing the caller's allocated storage. Useful for hot per-RPC paths
// where the caller can keep a thread-local std::string and avoid one heap
// allocation per call.
void resolve_export_path_into(std::string *out,
                              const std::string &export_root,
                              std::string_view remote_path);

// Encodes st into exactly kStatWireSize bytes at out.
inline void encode_stat(uint8_t *out, const struct stat &st)
{
  size_t o = 0;
  auto pu32 = [&](uint32_t v) { store_be32(out+o,v); o+=4; };
  auto pu64 = [&](uint64_t v) { store_be64(out+o,v); o+=8; };
  auto pi64 = [&](int64_t v)  { pu64(static_cast<uint64_t>(v)); };
  pu64(st.st_ino); pu64(st.st_size); pu32(st.st_mode); pu32(st.st_nlink);
  pu32(st.st_uid); pu32(st.st_gid); pi64(st.st_atim.tv_sec); pi64(st.st_mtim.tv_sec);
  pi64(st.st_ctim.tv_sec); pu32(st.st_atim.tv_nsec); pu32(st.st_mtim.tv_nsec);
  pu32(st.st_ctim.tv_nsec); pu64(st.st_blocks); pu32(st.st_blksize);
  pu64(static_cast<uint64_t>(st.st_rdev));
  pu64(static_cast<uint64_t>(st.st_dev));
  assert(o == kStatWireSize);
}

inline void serialize_stat(BufferWriter *writer, const struct stat &st)
{
  alignas(8) uint8_t buf[kStatWireSize];
  encode_stat(buf,st);
  writer->bytes(buf,sizeof(buf));
}

inline struct stat deserialize_stat(BufferReader *reader)
{
  struct stat st = {};
  const uint8_t *p = reader->bytes_view(kStatWireSize);
  auto ru32 = [&]() { uint32_t v; std::memcpy(&v, p, 4); p += 4; return be32toh(v); };
  auto ru64 = [&]() { uint64_t v; std::memcpy(&v, p, 8); p += 8; return be64toh(v); };
  auto ri64 = [&]() { return static_cast<int64_t>(ru64()); };
  st.st_ino = ru64();
  st.st_size = ru64();
  st.st_mode = ru32();
  st.st_nlink = ru32();
  st.st_uid = ru32();
  st.st_gid = ru32();
  st.st_atim.tv_sec = ri64();
  st.st_mtim.tv_sec = ri64();
  st.st_ctim.tv_sec = ri64();
  st.st_atim.tv_nsec = ru32();
  st.st_mtim.tv_nsec = ru32();
  st.st_ctim.tv_nsec = ru32();
  st.st_blocks = ru64();
  st.st_blksize = ru32();
  st.st_rdev = static_cast<dev_t>(ru64());
  st.st_dev = static_cast<dev_t>(ru64());
  return st;
}

inline void serialize_statvfs(BufferWriter *writer, const struct statvfs &st)
{
  alignas(8) uint8_t buf[kStatvfsWireSize];
  size_t o = 0;
  auto pu64 = [&](uint64_t v) { uint64_t e = htobe64(v); std::memcpy(buf + o, &e, 8); o += 8; };
  pu64(st.f_bsize); pu64(st.f_frsize); pu64(st.f_blocks); pu64(st.f_bfree);
  pu64(st.f_bavail); pu64(st.f_files); pu64(st.f_ffree); pu64(st.f_favail);
  pu64(st.f_namemax);
  assert(o == kStatvfsWireSize);
  writer->bytes(buf, o);
}

inline struct statvfs deserialize_statvfs(BufferReader *reader)
{
  struct statvfs st = {};
  const uint8_t *p = reader->bytes_view(kStatvfsWireSize);
  auto ru64 = [&]() { uint64_t v; std::memcpy(&v, p, 8); p += 8; return be64toh(v); };
  st.f_bsize = ru64(); st.f_frsize = ru64(); st.f_blocks = ru64(); st.f_bfree = ru64();
  st.f_bavail = ru64(); st.f_files = ru64(); st.f_ffree = ru64(); st.f_favail = ru64();
  st.f_namemax = ru64();
  return st;
}

inline void serialize_statx(BufferWriter *writer, const StatxData &st)
{
  alignas(8) uint8_t buf[kStatxWireSize];
  size_t o = 0;
  auto pu16 = [&](uint16_t v) { uint16_t e = htobe16(v); std::memcpy(buf + o, &e, 2); o += 2; };
  auto pu32 = [&](uint32_t v) { uint32_t e = htobe32(v); std::memcpy(buf + o, &e, 4); o += 4; };
  auto pu64 = [&](uint64_t v) { uint64_t e = htobe64(v); std::memcpy(buf + o, &e, 8); o += 8; };
  auto pi64 = [&](int64_t v) { pu64(static_cast<uint64_t>(v)); };
  pu32(st.mask);
  pu32(st.blksize);
  pu64(st.attributes);
  pu32(st.nlink);
  pu32(st.uid);
  pu32(st.gid);
  pu16(st.mode);
  pu64(st.ino);
  pu64(st.size);
  pu64(st.blocks);
  pu64(st.attributes_mask);
  pi64(st.atime.tv_sec); pu32(st.atime.tv_nsec);
  pi64(st.btime.tv_sec); pu32(st.btime.tv_nsec);
  pi64(st.ctime.tv_sec); pu32(st.ctime.tv_nsec);
  pi64(st.mtime.tv_sec); pu32(st.mtime.tv_nsec);
  pu32(st.rdev_major);
  pu32(st.rdev_minor);
  pu32(st.dev_major);
  pu32(st.dev_minor);
  assert(o == kStatxWireSize);
  writer->bytes(buf, o);
}

inline StatxData deserialize_statx(BufferReader *reader)
{
  StatxData st = {};
  const uint8_t *p = reader->bytes_view(kStatxWireSize);
  auto ru16 = [&]() { uint16_t v; std::memcpy(&v, p, 2); p += 2; return be16toh(v); };
  auto ru32 = [&]() { uint32_t v; std::memcpy(&v, p, 4); p += 4; return be32toh(v); };
  auto ru64 = [&]() { uint64_t v; std::memcpy(&v, p, 8); p += 8; return be64toh(v); };
  auto ri64 = [&]() { return static_cast<int64_t>(ru64()); };
  st.mask = ru32();
  st.blksize = ru32();
  st.attributes = ru64();
  st.nlink = ru32();
  st.uid = ru32();
  st.gid = ru32();
  st.mode = ru16();
  st.ino = ru64();
  st.size = ru64();
  st.blocks = ru64();
  st.attributes_mask = ru64();
  st.atime.tv_sec = ri64(); st.atime.tv_nsec = ru32();
  st.btime.tv_sec = ri64(); st.btime.tv_nsec = ru32();
  st.ctime.tv_sec = ri64(); st.ctime.tv_nsec = ru32();
  st.mtime.tv_sec = ri64(); st.mtime.tv_nsec = ru32();
  st.rdev_major = ru32();
  st.rdev_minor = ru32();
  st.dev_major = ru32();
  st.dev_minor = ru32();
  return st;
}

// CT-046 / PR-026: the serve_client batch-throwing rollback arithmetic,
// extracted pure so a unit test can pin the not-admitted remainder
// contract without the executor/session graph. batch_size is the batch's
// item count; enqueued is the count actually admitted at throw time
// (submit_batch updates *enqueued_out after each admitted item). The
// pre-CT-006 bug subtracted the FULL batch_size here, double-counting
// already-admitted items (their finish paths decrement too), which pinned
// active_workers above 0 and deadlocked the drain wait.
inline size_t
batch_rollback_not_admitted(const size_t batch_size,const size_t enqueued) noexcept
{
  return batch_size - std::min(enqueued,batch_size);
}
}
