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

#include <endian.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <cstring>
#include <cstdlib>
#include <system_error>

namespace vbaurfs
{
namespace
{
constexpr size_t kStackSendMessages = 32;
constexpr size_t kStackSendIovecs = kStackSendMessages * 2;
#ifdef IOV_MAX
constexpr size_t kMaxIovecsPerWrite = IOV_MAX;
#else
constexpr size_t kMaxIovecsPerWrite = 1024;
#endif

std::atomic<int> g_tcp_send_buffer_size{kDefaultTcpSocketBufferSize};
std::atomic<int> g_tcp_recv_buffer_size{kDefaultTcpSocketBufferSize};

void
tune_socket_buffer(const int fd, const int optname, const int size)
{
  if(size <= 0)
    return;
  (void)::setsockopt(fd,SOL_SOCKET,optname,&size,sizeof(size));
}

void
tune_tcp_socket_buffers(const int fd)
{
  tune_socket_buffer(fd,
                     SO_SNDBUF,
                     g_tcp_send_buffer_size.load(std::memory_order_relaxed));
  tune_socket_buffer(fd,
                     SO_RCVBUF,
                     g_tcp_recv_buffer_size.load(std::memory_order_relaxed));
}

class ScopedFd
{
public:
  explicit ScopedFd(const int fd) noexcept
    : _fd(fd)
  {}

  ~ScopedFd()
  {
    if(_fd >= 0)
      ::close(_fd);
  }

  ScopedFd(const ScopedFd &) = delete;
  ScopedFd &operator=(const ScopedFd &) = delete;

  int get() const noexcept { return _fd; }

private:
  int _fd;
};

void
_writev_fully(const int fd, iovec *iovecs, const size_t count)
{
  size_t offset = 0;

  while(offset < count)
    {
      const size_t active_count = std::min(count - offset,kMaxIovecsPerWrite);
      const ssize_t rv = ::writev(fd,
                                  iovecs + static_cast<std::ptrdiff_t>(offset),
                                  static_cast<int>(active_count));

      if(__builtin_expect(rv == 0,0))
        return;
      if(rv < 0)
        {
          if(__builtin_expect(errno == EINTR,0))
            continue;
          // A fixed steady-state SO_SNDTIMEO surfaces as EAGAIN/EWOULDBLOCK.
          // rv<0 means the server consumed nothing of THIS call, but bytes
          // from earlier loop iterations (and any short-write boundary
          // below) are already on the wire, so the sender can never know
          // how much of the message the server will read once it unstalls:
          // the wire framing position is unrecoverable and the connection
          // must be failed. Every caller of send_message/send_messages is
          // inside sender/worker loops that already map exceptions to
          // fail_transport / close_client_session.
          if(__builtin_expect(((errno == EAGAIN) || (errno == EWOULDBLOCK)),0))
            throw SocketStallError(SocketTimeoutContext::Send);
          throw_errno("writev");
        }

      size_t consumed = static_cast<size_t>(rv);
      while((offset < count) && (consumed >= iovecs[offset].iov_len))
        {
          consumed -= iovecs[offset].iov_len;
          ++offset;
        }
      if((offset < count) && (consumed > 0))
        {
          iovecs[offset].iov_base = static_cast<uint8_t *>(iovecs[offset].iov_base) + consumed;
          iovecs[offset].iov_len -= consumed;
        }
    }

}

void
_encode_message_header(uint8_t *header,
                      const uint64_t request_id,
                      const Opcode opcode,
                      const int32_t status,
                      const uint32_t payload_size,
                      const RequestCredentials &credentials)
{
  store_be32(header + 0,kProtocolMagic);
  store_be16(header + 4,kProtocolVersion);
  store_be16(header + 6,static_cast<uint16_t>(opcode));
  store_be64(header + 8,request_id);
  store_be32(header + 16,static_cast<uint32_t>(status));
  store_be32(header + 20,payload_size);
  store_be32(header + 24,credentials.uid);
  store_be32(header + 28,credentials.gid);
}

inline
void
_validate_and_encode_message(const OutboundMessageView &message,
                             uint8_t *header)
{
  if(message.payload_size > kMaxPayloadSize)
    throw std::runtime_error("payload exceeds protocol limit");
  if((message.payload_size > 0) && (message.payload_data == nullptr))
    throw std::runtime_error("payload missing data");

  _encode_message_header(header,
                        message.request_id,
                        message.opcode,
                        message.status,
                        static_cast<uint32_t>(message.payload_size),
                        message.credentials);
}
}

// Steady-state socket stall bound (ms), set once at startup from client
// config. 0 disables: socket ops block without a timeout (historical
// default). When armed, the value is applied as a fixed SO_RCVTIMEO /
// SO_SNDTIMEO once per connection (right after the handshake) — never
// re-armed per syscall, so the hot send/recv path pays no setsockopt cost.
std::atomic<uint64_t> g_io_timeout_ms{0};

void
set_io_timeout_ms(const uint64_t timeout_ms) noexcept
{
  g_io_timeout_ms.store(timeout_ms,std::memory_order_relaxed);
}

void
arm_steady_state_socket_timeouts(const int fd)
{
  const uint64_t timeout_ms = g_io_timeout_ms.load(std::memory_order_relaxed);
  if(timeout_ms == 0)
    return;
  // Cap below INT_MAX ms so the struct timeval seconds field cannot
  // overflow time_t arithmetic on any supported platform.
  const uint64_t clamped_ms = std::min<uint64_t>(timeout_ms,
                                                 0x7FFFFFFFULL);
  struct timeval tv{
    static_cast<time_t>(clamped_ms / 1000ULL),
    static_cast<suseconds_t>((clamped_ms % 1000ULL) * 1000ULL)};
  if(::setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof(tv)) != 0)
    throw_errno("setsockopt SO_RCVTIMEO steady state");
  if(::setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&tv,sizeof(tv)) != 0)
    throw_errno("setsockopt SO_SNDTIMEO steady state");
}

[[noreturn]]
void
throw_errno(const std::string &message)
{
  throw std::system_error(errno,std::generic_category(),message);
}

std::string
read_auth_token_file(const std::string &path)
{
  if(path.empty())
    throw std::invalid_argument("auth token file path must not be empty");

  // O_NOFOLLOW rejects a symlinked token file: if the path is in an
  // attacker-writable directory, a symlink swap could otherwise make a root
  // server read attacker-chosen bytes as the token (which the attacker knows),
  // bypassing auth. The fstat S_ISREG check below runs on the resolved target
  // and does not defend against the link itself.
  ScopedFd fd(::open(path.c_str(),O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
  if(fd.get() < 0)
    throw std::system_error(errno,std::generic_category(),"open auth token file");

  struct stat st;
  if(::fstat(fd.get(),&st) != 0)
    throw std::system_error(errno,std::generic_category(),"stat auth token file");
  if(!S_ISREG(st.st_mode))
    throw std::invalid_argument("auth token file must be a regular file");
  if((st.st_mode & (S_IRWXG | S_IRWXO)) != 0)
    throw std::invalid_argument("auth token file must not be accessible by group or other (chmod 600)");

  constexpr size_t kMaxAuthTokenFileSize = 64U * 1024U;
  if(st.st_size > static_cast<off_t>(kMaxAuthTokenFileSize))
    throw std::invalid_argument("auth token file is too large");

  std::string token;
  if(st.st_size > 0)
    token.reserve(static_cast<size_t>(st.st_size));
  for(;;)
    {
      char buf[4096];
      const ssize_t n = ::read(fd.get(),buf,sizeof(buf));
      if(n > 0)
        {
          if(token.size() + static_cast<size_t>(n) > kMaxAuthTokenFileSize)
            throw std::invalid_argument("auth token file is too large");
          token.append(buf,static_cast<size_t>(n));
          continue;
        }
      if(n == 0)
        break;
      if(errno == EINTR)
        continue;
      throw std::system_error(errno,std::generic_category(),"read auth token file");
    }

  while(!token.empty() &&
        (token.back() == '\n' ||
         token.back() == '\r' ||
         token.back() == ' ' ||
         token.back() == '\t'))
    token.pop_back();
  if(token.empty())
    throw std::invalid_argument("auth token file is empty");

  return token;
}

std::string
redact_config_auth_token(std::string config)
{
  constexpr std::string_view key{"auth-token="};
  size_t line_start = 0;
  while(line_start < config.size())
    {
      const size_t line_end = config.find('\n',line_start);
      const size_t content_end =
        (line_end == std::string::npos) ? config.size() : line_end;
      size_t key_start = line_start;
      while((key_start < content_end) &&
            ((config[key_start] == ' ') || (config[key_start] == '\t')))
        ++key_start;
      if(config.compare(key_start,key.size(),key.data(),key.size()) == 0)
        {
          const size_t value_start = key_start + key.size();
          const std::string_view value(config.data() + value_start,
                                       content_end - value_start);
          if(!(value.empty() || value == "\"\""))
            {
              size_t value_end = content_end;
              if(value.size() >= 3)
                {
                  std::string_view delimiter;
                  if(value.substr(0,3) == "'''")
                    delimiter = "'''";
                  else if(value.substr(0,3) == "\"\"\"")
                    delimiter = "\"\"\"";

                  if(!delimiter.empty())
                    {
                      const size_t closing =
                        config.find(delimiter.data(),
                                    value_start + delimiter.size(),
                                    delimiter.size());
                      value_end = (closing == std::string::npos)
                        ? content_end
                        : closing + delimiter.size();
                    }
                }
              config.replace(value_start,value_end - value_start,"\"\"");
            }
        }
      const size_t next_line = config.find('\n',line_start);
      if(next_line == std::string::npos)
        break;
      line_start = next_line + 1;
    }
  return config;
}

const char *
opcode_name(const Opcode opcode) noexcept
{
  static constexpr std::array<const char *,static_cast<size_t>(Opcode::_Count)> kNames = {{
    "Unknown",
    "Hello",
    "GetAttr",
    "ReadDir",
    "Read",
    "ReadLink",
    "StatFs",
    "Mkdir",
    "Unlink",
    "Rmdir",
    "Rename",
    "Truncate",
    "Open",
    "Create",
    "Write",
    "SetXattr",
    "GetXattr",
    "ListXattr",
    "RemoveXattr",
    "Release",
    "FGetAttr",
    "FTruncate",
    "ReadFH",
    "WriteFH",
    "Chmod",
    "FChmod",
    "Chown",
    "FChown",
    "Utimens",
    "FUTimens",
    "Symlink",
    "Link",
    "Mknod",
    "FSync",
    "FSyncDir",
    "FAllocate",
    "SyncFs",
    "CopyFileRange",
    "StatX",
    "StatXFH",
    "ReadDirFH",
    "ReadDirPlus",
    "ReadDirPlusFH",
    "Flock",
    "BenchmarkSink",
    "BenchmarkSource",
    "Lock",
    "GetLock",
    "OpenReadFH",
  }};
  const size_t index = static_cast<size_t>(opcode);
  if(index < kNames.size())
    return kNames[index];
  return "Unknown";
}

bool
read_fully(const int fd, void *data, const size_t size)
{
  auto *ptr = reinterpret_cast<uint8_t *>(data);
  size_t off = 0;

  while(off < size)
    {
      const ssize_t rv = ::recv(fd,ptr + off,size - off,MSG_WAITALL);

      if(__builtin_expect(rv == 0,0))
        return false;
      if(rv < 0)
        {
          if(__builtin_expect(errno == EINTR,0))
            continue;
          // A fixed steady-state SO_RCVTIMEO surfaces as EAGAIN/EWOULDBLOCK.
          // With MSG_WAITALL, rv<0 means zero bytes of this call landed, but
          // bytes consumed by EARLIER loop iterations are still counted in
          // `off` — reader_loop decides retry-vs-fail from its own context
          // (buffer state + in-flight count), so throw in every case.
          if(__builtin_expect(((errno == EAGAIN) || (errno == EWOULDBLOCK)),0))
            throw SocketStallError(SocketTimeoutContext::Idle);
          throw_errno("recv");
        }

      off += static_cast<size_t>(rv);
    }

  return true;
}

void
send_message(const int fd,
             const uint64_t request_id,
             const Opcode opcode,
             const int32_t status,
             const std::vector<uint8_t> &payload_prefix,
             const uint8_t *payload_suffix_data,
             const size_t payload_suffix_size,
             const RequestCredentials &credentials)
{
  if(payload_prefix.size() > kMaxPayloadSize ||
     payload_suffix_size > (kMaxPayloadSize - payload_prefix.size()))
    throw std::runtime_error("payload exceeds protocol limit");
  if((payload_suffix_size > 0) && (payload_suffix_data == nullptr))
    throw std::runtime_error("payload missing data");
  const size_t payload_size = payload_prefix.size() + payload_suffix_size;

  // header is fully overwritten by _encode_message_header below (writes all
  // 32 wire bytes), and we never read past iov_count for iovecs (slots are
  // explicit-assigned). The `= {}` value-init that used to live here was
  // pure overhead on the bulk-write hot path (used for write_fh + suffix
  // payloads in the connection pool). Same pattern as send_messages.
  std::array<uint8_t,kWireMessageHeaderSize> header;
  _encode_message_header(header.data(),
                        request_id,
                        opcode,
                        status,
                        static_cast<uint32_t>(payload_size),
                        credentials);

  std::array<iovec,3> iovecs = {{
    {header.data(),header.size()},
  }};
  // Resolve iov_count once with a single pair of predicates. The original
  // form evaluated payload_prefix.empty() twice (once to set iov_count=2,
  // once to gate the slot-1 assignment). For the dominant WriteFH caller in
  // connection_pool.cpp the prefix is a writer.take() vector (>= 20 bytes)
  // and suffix is user-supplied bulk data, so this lands at the 3-iovec
  // happy path with no collapse.
  size_t iov_count = 1;
  if(!payload_prefix.empty())
    iovecs[iov_count++] = iovec{const_cast<uint8_t *>(payload_prefix.data()),
                                payload_prefix.size()};
  if(payload_suffix_size > 0)
    iovecs[iov_count++] = iovec{const_cast<uint8_t *>(payload_suffix_data),
                                payload_suffix_size};
  _writev_fully(fd,iovecs.data(),iov_count);
}

TrySendResult
try_send_message(const int fd,
                 const uint64_t request_id,
                 const Opcode opcode,
                 const int32_t status,
                 const std::vector<uint8_t> &payload_prefix,
                 const uint8_t *payload_suffix_data,
                 const size_t payload_suffix_size,
                 const RequestCredentials &credentials,
                 std::vector<uint8_t> *unsent)
{
  if(payload_prefix.size() > kMaxPayloadSize ||
     payload_suffix_size > (kMaxPayloadSize - payload_prefix.size()))
    throw std::runtime_error("payload exceeds protocol limit");
  if((payload_suffix_size > 0) && (payload_suffix_data == nullptr))
    throw std::runtime_error("payload missing data");
  const size_t payload_size = payload_prefix.size() + payload_suffix_size;

  std::array<uint8_t,kWireMessageHeaderSize> header;
  _encode_message_header(header.data(),
                        request_id,
                        opcode,
                        status,
                        static_cast<uint32_t>(payload_size),
                        credentials);
  std::array<iovec,3> iovecs = {{
    {header.data(),header.size()},
  }};
  size_t iov_count = 1;
  if(!payload_prefix.empty())
    iovecs[iov_count++] = iovec{const_cast<uint8_t *>(payload_prefix.data()),
                                payload_prefix.size()};
  if(payload_suffix_size > 0)
    iovecs[iov_count++] = iovec{const_cast<uint8_t *>(payload_suffix_data),
                                payload_suffix_size};

  msghdr message{};
  message.msg_iov = iovecs.data();
  message.msg_iovlen = iov_count;
  ssize_t rv;
  do
    rv = ::sendmsg(fd,&message,MSG_DONTWAIT | MSG_NOSIGNAL);
  while((rv < 0) && (errno == EINTR));
  if(rv < 0)
    {
      if((errno == EAGAIN) || (errno == EWOULDBLOCK))
        return TrySendResult::WouldBlock;
      throw_errno("sendmsg");
    }

  const size_t frame_size = header.size() + payload_size;
  size_t written = static_cast<size_t>(rv);
  if(written == frame_size)
    return TrySendResult::Sent;

  // Tail storage is required by the API. Refuse invalid callers explicitly;
  // returning Partial without a continuation would permit a malformed frame.
  if(unsent == nullptr)
    throw std::invalid_argument("try_send_message requires tail storage");
  unsent->clear();
  unsent->reserve(frame_size - written);
  if(written < header.size())
    {
      unsent->insert(unsent->end(),header.begin() + static_cast<std::ptrdiff_t>(written),header.end());
      written = 0;
    }
  else
    {
      written -= header.size();
    }
  if(written < payload_prefix.size())
    {
      unsent->insert(unsent->end(),
                     payload_prefix.begin() + static_cast<std::ptrdiff_t>(written),
                     payload_prefix.end());
      written = 0;
    }
  else
    {
      written -= payload_prefix.size();
    }
  if(payload_suffix_size > 0)
    {
      unsent->insert(unsent->end(),
                     payload_suffix_data + written,
                     payload_suffix_data + payload_suffix_size);
    }
  return TrySendResult::Partial;
}

TrySendResult
try_send_message(const int fd,
                 const uint64_t request_id,
                 const Opcode opcode,
                 const std::vector<uint8_t> &payload,
                 const RequestCredentials &credentials,
                 std::vector<uint8_t> *unsent)
{
  return try_send_message(fd,request_id,opcode,0,payload,nullptr,0,
                          credentials,unsent);
}

void
send_bytes(const int fd, const std::vector<uint8_t> &bytes)
{
  iovec iov{const_cast<uint8_t *>(bytes.data()),bytes.size()};
  _writev_fully(fd,&iov,1);
}

void
send_messages(const int fd, const std::vector<OutboundMessageView> &messages)
{
  const size_t message_count = messages.size();
  if(message_count <= kStackSendMessages)
    {
      // Both arrays are intentionally default-initialised: every slot we
      // touch is fully overwritten before the writev (_encode_message_header
      // writes all 32 header bytes, iovec assignments set both fields), and
      // we never read past iov_count, so the ~2 KiB of value-init memset
      // that `= {}` would impose is pure overhead on the send hot path.
      std::array<std::array<uint8_t,kWireMessageHeaderSize>,kStackSendMessages> headers;
      std::array<iovec,kStackSendIovecs> iovecs;
      size_t iov_count = 0;

      // Range-for matches the heap branch below; index tracked manually since
      // headers[] needs a parallel slot. Avoids re-reading messages.size() on
      // each iteration even when the compiler can't fold through the const ref.
      size_t index = 0;
      for(const auto &message : messages)
        {
          _validate_and_encode_message(message,headers[index].data());
          iovecs[iov_count++] = iovec{headers[index].data(),headers[index].size()};
          if(message.payload_size > 0)
            {
              iovecs[iov_count++] = iovec{const_cast<uint8_t *>(message.payload_data),
                                          message.payload_size};
            }
          ++index;
        }

      if(iov_count > 0)
        _writev_fully(fd,iovecs.data(),iov_count);
      return;
    }

  std::vector<std::array<uint8_t,kWireMessageHeaderSize>> headers;
  std::vector<iovec> iovecs;

  headers.reserve(message_count);
  iovecs.reserve(message_count * 2);
  for(const auto &message : messages)
    {
      // emplace_back default-constructs the std::array in place, leaving the
      // 32 wire bytes uninitialised — _encode_message_header overwrites every
      // byte before we read them via iovecs. push_back({}) would value-init
      // (zero) the 32 bytes first, which is dead work. Same correctness
      // reasoning as the stack-array path above.
      headers.emplace_back();
      _validate_and_encode_message(message,headers.back().data());
      iovecs.emplace_back(iovec{headers.back().data(),headers.back().size()});
      if(message.payload_size > 0)
        {
          iovecs.emplace_back(iovec{const_cast<uint8_t *>(message.payload_data),
                                    message.payload_size});
        }
    }

  _writev_fully(fd,iovecs.data(),iovecs.size());
}

void
decode_message_header(const EncodedMessageHeaderView raw_view, MessageHeader *header)
{
  const uint8_t *raw = raw_view.data();
  const uint32_t magic = read_be32(raw + 0);
  if(magic != kProtocolMagic)
    throw std::runtime_error("bad protocol magic");
  const uint16_t version = read_be16(raw + 4);
  if(version != kProtocolVersion)
    throw std::runtime_error("unsupported protocol version");
  const uint32_t payload_size = read_be32(raw + 20);
  if(payload_size > kMaxPayloadSize)
    throw std::runtime_error("payload exceeds protocol limit");
  const uint16_t opcode_raw = read_be16(raw + 6);
  if(opcode_raw >= static_cast<uint16_t>(Opcode::_Count))
    throw std::runtime_error("invalid opcode");

  header->magic = magic;
  header->version = version;
  header->opcode = static_cast<Opcode>(opcode_raw);
  header->request_id = read_be64(raw + 8);
  header->status = static_cast<int32_t>(read_be32(raw + 16));
  header->payload_size = payload_size;
  header->credentials.uid = read_be32(raw + 24);
  header->credentials.gid = read_be32(raw + 28);
}

bool
recv_message_header(BufferedSocketReader &reader, MessageHeader *header)
{
  std::array<uint8_t,kWireMessageHeaderSize> raw;

  if(!reader.read_exactly(raw.data(),raw.size()))
    return false;

  decode_message_header(EncodedMessageHeaderView(raw),header);
  return true;
}

bool
set_fd_blocking(const int fd) noexcept
{
  const int flags = ::fcntl(fd,F_GETFL,0);
  if(flags < 0)
    return false;
  return ::fcntl(fd,F_SETFL,flags & ~O_NONBLOCK) >= 0;
}

int
connect_tcp(const std::string &host, const uint16_t port)
{
  addrinfo hints = {};
  addrinfo *results = nullptr;
  const std::string port_str = std::to_string(port);

  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_protocol = IPPROTO_TCP;

  const int rv = ::getaddrinfo(host.c_str(),port_str.c_str(),&hints,&results);
  if(rv != 0)
    throw std::runtime_error(::gai_strerror(rv));

  int fd = -1;
  // Bound the connect: a non-routable or firewall-DROPPED endpoint would
  // otherwise block ::connect() for the full kernel TCP timeout (~2 minutes),
  // and since a connect in flight holds a _connecting slot counted toward the
  // pool's _max_connections cap, a single black-holed connect under the
  // small-cap path stalls every acquirer parked in _cv.wait. Use a non-blocking
  // connect + poll with a deadline so a stuck connect fails promptly.
  constexpr int kConnectTimeoutMs = 10000;
  // Remember the most useful failure errno across candidates; the close loop
  // below clobbers errno, and throw_errno("connect") at the end would otherwise
  // report the last close's error instead of the real connect failure.
  int last_errno = ECONNREFUSED;
  for(addrinfo *it = results; it != nullptr; it = it->ai_next)
    {
      fd = ::socket(it->ai_family,it->ai_socktype | SOCK_CLOEXEC | SOCK_NONBLOCK,it->ai_protocol);
      if(fd < 0)
        {
          last_errno = errno;
          continue;
        }

      tune_tcp_socket_buffers(fd);

      const int connect_rv = ::connect(fd,it->ai_addr,it->ai_addrlen);
      if(connect_rv == 0)
        {
          // Restore blocking mode: the rest of the I/O path (reader recv,
          // sender writev) assumes a blocking socket. If the restore fails,
          // reject this candidate rather than hand out a non-blocking fd that
          // would surface spurious EAGAIN to recv/writev.
          if(set_fd_blocking(fd))
            break;
          last_errno = errno;
        }
      else if(errno == EINPROGRESS)
        {
          // Poll for writability, retrying on EINTR against a monotonic
          // deadline: a benign signal (SIGCHLD/SIGPROF/shutdown) delivered to
          // the connecting thread must not abort a healthy in-flight connect,
          // matching the EINTR-looping every other blocking syscall here does.
          const uint64_t deadline_ns =
            metric_now_ns() + (static_cast<uint64_t>(kConnectTimeoutMs) * 1000000ULL);
          int poll_rv = 0;
          for(;;)
            {
              const uint64_t now_ns = metric_now_ns();
              const int remaining_ms =
                (now_ns < deadline_ns)
                  ? static_cast<int>((deadline_ns - now_ns) / 1000000ULL)
                  : 0;
              pollfd pfd{fd,POLLOUT,0};
              poll_rv = ::poll(&pfd,1,remaining_ms);
              if(poll_rv < 0 && errno == EINTR)
                continue;
              break;
            }
          int so_error = 0;
          socklen_t so_len = sizeof(so_error);
          const int so_rv = ::getsockopt(fd,SOL_SOCKET,SO_ERROR,&so_error,&so_len);
          if(poll_rv > 0 && so_rv == 0 && so_error == 0)
            {
              // Connected; restore blocking mode (see above).
              if(set_fd_blocking(fd))
                break;
              last_errno = errno;
            }
          else
            {
              // Record the real connect outcome (poll timeout -> ETIMEDOUT,
              // else the SO_ERROR from the kernel) before close clobbers errno.
              if(poll_rv < 0)
                last_errno = errno;  // hard poll error (EBADF/ENOMEM/...): report it, not a fake timeout
              else if(poll_rv == 0)
                last_errno = ETIMEDOUT;
              else if(so_rv == 0 && so_error != 0)
                last_errno = so_error;
              else
                last_errno = ECONNREFUSED;
            }
        }
      else
        {
          last_errno = errno;
        }
      ::close(fd);
      fd = -1;
    }

  ::freeaddrinfo(results);

  if(fd < 0)
    {
      errno = last_errno;
      throw_errno("connect");
    }

  tune_tcp_socket(fd);

  return fd;
}

void
set_tcp_socket_buffer_sizes(const int send_buffer_size, const int recv_buffer_size)
{
  if(send_buffer_size < 0)
    throw std::invalid_argument("TCP send buffer size must be >= 0");
  if(recv_buffer_size < 0)
    throw std::invalid_argument("TCP receive buffer size must be >= 0");

  g_tcp_send_buffer_size.store(send_buffer_size,std::memory_order_relaxed);
  g_tcp_recv_buffer_size.store(recv_buffer_size,std::memory_order_relaxed);
}

// Set one integer socket option, ignoring failure the way the surrounding
// setsockopt calls do (these are advisory tunings, not correctness gates).
static void
tune_tcp_socket_int(const int fd, const int level, const int optname,
                    const int value)
{
  (void)::setsockopt(fd,level,optname,&value,sizeof(value));
}

void
tune_tcp_socket(const int fd)
{
  const int one = 1;

  (void)::setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&one,sizeof(one));
#ifdef TCP_QUICKACK
  (void)::setsockopt(fd,IPPROTO_TCP,TCP_QUICKACK,&one,sizeof(one));
#endif
#ifdef TCP_NOTSENT_LOWAT
  {
    const int notsent_lowat = 262144;
    (void)::setsockopt(fd,IPPROTO_TCP,TCP_NOTSENT_LOWAT,&notsent_lowat,sizeof(notsent_lowat));
  }
#endif
  // Enable TCP keepalive so a dead peer (crashed process, network drop) is
  // detected even on an idle connection blocked in recv(). TCP only learns a
  // peer is gone when it tries to SEND and gets no ACK; an idle connection
  // has no reason to send, so without keepalive a dead-but-idle client would
  // hold a server serve_client thread + session indefinitely (and, on the
  // client side, a dead server would hold a pool slot's reader thread).
  //
  // A literal read timeout (SO_RCVTIMEO) is the wrong tool here: the client
  // keeps min_connections (default 2) warm and idle forever by design, so any
  // finite read deadline would fire on those legitimate keepalives and cause
  // reconnect churn. SO_KEEPALIVE distinguishes idle-ALIVE (ACKs the probes,
  // connection kept) from dead (stops ACKing, recv() errors, session torn
  // down). It is pure TCP-layer; the multiplexed protocol never sees probes.
  //
  // Defaults detect a dead peer in ~KEEPIDLE + KEEPCNT*KEEPINTVL = 60+30 = 90s.
  (void)::setsockopt(fd,SOL_SOCKET,SO_KEEPALIVE,&one,sizeof(one));
#ifdef TCP_KEEPIDLE
  tune_tcp_socket_int(fd,IPPROTO_TCP,TCP_KEEPIDLE,60);
#endif
#ifdef TCP_KEEPINTVL
  tune_tcp_socket_int(fd,IPPROTO_TCP,TCP_KEEPINTVL,10);
#endif
#ifdef TCP_KEEPCNT
  tune_tcp_socket_int(fd,IPPROTO_TCP,TCP_KEEPCNT,3);
#endif
  tune_tcp_socket_buffers(fd);
}

int
listen_tcp(const std::string &host, const uint16_t port, const int backlog)
{
  addrinfo hints = {};
  addrinfo *results = nullptr;
  const std::string port_str = std::to_string(port);

  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_protocol = IPPROTO_TCP;
  hints.ai_flags = AI_PASSIVE;

  const char *node = host.empty() ? nullptr : host.c_str();
  const int rv = ::getaddrinfo(node,port_str.c_str(),&hints,&results);
  if(rv != 0)
    throw std::runtime_error(::gai_strerror(rv));

  int fd = -1;
  for(addrinfo *it = results; it != nullptr; it = it->ai_next)
    {
      fd = ::socket(it->ai_family,it->ai_socktype | SOCK_CLOEXEC,it->ai_protocol);
      if(fd < 0)
        continue;

      const int one = 1;
      ::setsockopt(fd,SOL_SOCKET,SO_REUSEADDR,&one,sizeof(one));
      tune_tcp_socket_buffers(fd);

      if(::bind(fd,it->ai_addr,it->ai_addrlen) == 0)
        {
          if(::listen(fd,backlog) == 0)
            break;
        }

      ::close(fd);
      fd = -1;
    }

  ::freeaddrinfo(results);

  if(fd < 0)
    throw_errno("listen");

  return fd;
}

Endpoint
parse_endpoint(const std::string &value)
{
  const size_t colon = value.rfind(':');
  if((colon == std::string::npos) || (colon == 0) || (colon == (value.size() - 1)))
    throw std::invalid_argument("endpoint must look like HOST:PORT");

  const std::string host = value.substr(0,colon);
  const std::string port_str = value.substr(colon + 1);
  int port = 0;

  for(const char ch : port_str)
    {
      if((ch < '0') || (ch > '9'))
        throw std::invalid_argument("invalid port number");

      const int digit = ch - '0';
      if(port > (65535 - digit) / 10)
        throw std::invalid_argument("invalid port number");

      port = (port * 10) + digit;
    }

  return Endpoint{host,static_cast<uint16_t>(port)};
}

std::string
canonical_export_root(const std::string &path)
{
  char *resolved = ::realpath(path.c_str(),nullptr);

  if(resolved == nullptr)
    throw_errno("realpath");

  std::string out(resolved);
  std::free(resolved);
  return out;
}

void
normalize_remote_path_into(std::string *out, const std::string_view remote_path)
{
  if(remote_path.find('\0') != std::string_view::npos)
    throw std::invalid_argument("path contains NUL");

  out->clear();
  out->reserve(remote_path.size());

  size_t start = 0;
  while(start <= remote_path.size())
    {
      const size_t slash = remote_path.find('/',start);
      const size_t end =
        (slash == std::string_view::npos) ? remote_path.size() : slash;
      const size_t len = end - start;

      if((len == 2) && (remote_path[start] == '.') &&
         (remote_path[start + 1] == '.'))
        throw std::invalid_argument("path traversal is not allowed");

      if((len != 0) && !((len == 1) && (remote_path[start] == '.')))
        {
          if(!out->empty())
            out->push_back('/');
          out->append(remote_path.data() + start,len);
        }

      if(slash == std::string_view::npos)
        break;

      start = slash + 1;
    }

  if(out->empty())
    out->assign(".");
}

void
resolve_export_path_into(std::string *out,
                         const std::string &export_root,
                         const std::string_view remote_path)
{
  thread_local std::string relative_path;
  normalize_remote_path_into(&relative_path,remote_path);
  if(relative_path == ".")
    out->assign(export_root);
  else
    {
      out->clear();
      out->reserve(export_root.size() + 1 + relative_path.size());
      out->append(export_root);
      out->push_back('/');
      out->append(relative_path);
    }
}

int
sanitize_open_flags(const int flags)
{
  // Only allow bits that correspond to conventional file-access modes and
  // behaviour flags. Reject O_PATH, O_TMPFILE, and anything unexpected.
  //
  // Linux kernels (observed on 5.14/RHEL9) set an undocumented internal bit
  // (0x8000) in file->f_flags.  FUSE passes this bit through to userspace in
  // fuse_open_in.flags, and fcntl(F_GETFL) also reports it.  The bit is
  // harmless: open() accepts it, and it does not change file behaviour.
  // Without it in the mask, every FUSE open/readdir/etc. fails with EINVAL.
  constexpr int kKernelInternalFlag = 0x8000;

  // Linux also forwards the internal FMODE_EXEC bit when open_exec() opens
  // a program. Rejecting it prevents execve() even though ordinary reads and
  // kernel-buffered mmap work. The backend strips it before openat2.
  constexpr int kAllowedMask =
    O_RDONLY | O_WRONLY | O_RDWR |
    O_CREAT | O_TRUNC | O_APPEND | O_EXCL |
    O_NONBLOCK | O_NDELAY |
    O_SYNC | O_DSYNC |
    O_DIRECT |
    O_NOCTTY |
    O_LARGEFILE |
    O_DIRECTORY |
    O_CLOEXEC |
    O_NOFOLLOW |
    // P-6 (docs/posix.md): O_NOATIME is a Linux extension used by
    // backup/indexing tools; the atime-ownership check applies
    // client-side via default_permissions, so the server can accept it
    // verbatim. O_PATH/O_TMPFILE stay rejected (see the ledger).
    O_NOATIME |
    kKernelInternalFlag | kKernelInternalExecFlag;

  if((flags & ~kAllowedMask) != 0)
    throw RpcError(EINVAL,"invalid open flags");

  // Access-mode bits (low two) must be valid: exactly one of RDONLY/WRONLY/RDWR.
  const int access_mode = flags & O_ACCMODE;
  if(access_mode != O_RDONLY && access_mode != O_WRONLY && access_mode != O_RDWR)
    throw RpcError(EINVAL,"invalid open access mode");

  return flags;
}

int
sanitize_existing_open_flags(const int flags)
{
  const int sanitized = sanitize_open_flags(flags);
  if((sanitized & (O_CREAT | O_EXCL)) != 0)
    throw RpcError(EINVAL,"creation flags require create");
  return sanitized;
}

}
