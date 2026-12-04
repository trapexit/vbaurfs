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

#include "connection_pool.hpp"
#include "metrics.hpp"

#include <sys/socket.h>
#include <sys/random.h>
#include <sys/time.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <limits>
#include <system_error>
#include <stdexcept>

namespace vbaurfs
{

namespace
{
// Steady-state per-request deadline, shared by every connection and set once
// at startup from client config. 0 disables it (wait indefinitely, the
// historical default and still the shipped default).
std::atomic<uint64_t> g_request_deadline_ms{0};

uint64_t
request_deadline_ms() noexcept
{
  return g_request_deadline_ms.load(std::memory_order_relaxed);
}
}

void
set_request_deadline_ms(const uint64_t deadline_ms) noexcept
{
  g_request_deadline_ms.store(deadline_ms,std::memory_order_relaxed);
}

namespace
{
constexpr uint64_t kNsPerSecond = 1000ULL * 1000ULL * 1000ULL;
constexpr size_t kThreadLocalConnectionMaxLoad = 4;
constexpr size_t kMaxDirectPayloadSuffixSize = 64U * 1024U;
constexpr int kRequestCompletionSpinCount = 128;

uint64_t
_timeout_seconds_to_ns(const uint64_t seconds)
{
  if(seconds > (std::numeric_limits<uint64_t>::max() / kNsPerSecond))
    throw std::invalid_argument("idle connection timeout is too large");
  return seconds * kNsPerSecond;
}

thread_local std::weak_ptr<ClientConnection> g_tl_connection;
thread_local ConnectionPool *g_tl_pool = nullptr;

void
_saturating_sub(std::atomic<size_t> *value, const size_t amount) noexcept
{
  size_t current = value->load(std::memory_order_relaxed);
  for(;;)
    {
      const size_t next = (current > amount) ? (current - amount) : 0;
      if(value->compare_exchange_weak(current,
                                      next,
                                      std::memory_order_relaxed,
                                      std::memory_order_relaxed))
        return;
    }
}

// Compact the live connections to the front of `slots` and move every slot for
// which should_evict() returns true into *dead, then shrink `slots`. The caller
// drops *dead *after* releasing the pool mutex so the ~ClientConnection
// reader+sender joins don't block other acquire()s. should_evict runs once per
// slot in order and may carry side effects (the idle path counts evictions).
template<typename Predicate>
void
compact_slots(std::vector<std::shared_ptr<ClientConnection>> &slots,
              std::vector<std::shared_ptr<ClientConnection>> *dead,
              Predicate should_evict)
{
  size_t write = 0;
  for(size_t read = 0; read < slots.size(); ++read)
    {
      if(should_evict(slots[read]))
        dead->push_back(std::move(slots[read]));
      else
        {
          if(write != read)
            slots[write] = std::move(slots[read]);
          ++write;
        }
    }
  slots.resize(write);
}

// Assign a pending request's error_message without letting a std::string
// allocation failure escape: on OOM the message is cleared (the errnum still
// carries the failure) rather than propagating out of the reader loop / drain.
// `producer` runs inside the try so a message computed via an allocating call
// (e.g. std::generic_category().message) is covered by the catch too.
template<typename Producer>
void
assign_message_nothrow(std::string *out, Producer &&producer) noexcept
{
  try
    {
      *out = std::forward<Producer>(producer)();
    }
  catch(...)
    {
      out->clear();
    }
}

void
assign_error_message_nothrow(std::string *out, const std::string_view message) noexcept
{
  assign_message_nothrow(out,[&] { return std::string(message); });
}

void
assign_errno_message_nothrow(std::string *out, const int errnum) noexcept
{
  assign_message_nothrow(out,[errnum] { return std::generic_category().message(errnum); });
}

// Emit the per-request transport-error metrics (latency + error count) for a
// request completed with a transport error, swallowing any allocation failure:
// a transient metric OOM must not tear down a healthy connection or abort a
// drain after the waiter was already notified. No-op when metrics are off for
// this request (metrics_start_ns == 0).
void
emit_transport_error_metrics(const Opcode opcode, const uint64_t metrics_start_ns) noexcept
{
  if(metrics_start_ns == 0)
    return;
  try
    {
      metric_observe(metric_name_for_opcode("transport.request.",opcode,".latency_ns"),
                     metric_now_ns() - metrics_start_ns);
      metric_count(metric_name_for_opcode("transport.request.",opcode,".transport_errors"));
    }
  catch(...)
    {
    }
}

// Write exactly size bytes, bounded by an ABSOLUTE monotonic deadline (ns).
// SO_SNDTIMEO alone cannot provide this: it applies per write() syscall, so
// a peer that dribbles back partial writes (accepting one byte just under
// every timeout window) would otherwise receive a fresh full budget per
// call and stretch the send across many multiples of the intended bound.
// Instead recompute the remaining budget from the deadline before every
// write and re-arm SO_SNDTIMEO with it, mirroring the recv loop below.
void
_write_fully(const int fd, const void *data, const size_t size,
             const uint64_t deadline_ns, const char *what = "write client handshake")
{
  const auto *bytes = static_cast<const uint8_t *>(data);
  size_t sent = 0;
  while(sent < size)
    {
      const uint64_t now_ns = metric_now_ns();
      if(now_ns >= deadline_ns)
        {
          errno = ETIMEDOUT;
          throw_errno(what);
        }
      const uint64_t remaining_ns = deadline_ns - now_ns;
      struct timeval send_timeout{0,0};
      send_timeout.tv_sec = static_cast<time_t>(remaining_ns / 1000000000ULL);
      send_timeout.tv_usec =
        static_cast<suseconds_t>((remaining_ns % 1000000000ULL) / 1000ULL);
      // SO_SNDTIMEO of {0,0} disables the timeout (blocks forever), so floor
      // a sub-microsecond remainder at 1us rather than disarming the wait;
      // exactly mirrors the recv loop below.
      if((send_timeout.tv_sec == 0) && (send_timeout.tv_usec == 0))
        send_timeout.tv_usec = 1;
      if(::setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&send_timeout,sizeof(send_timeout)) != 0)
        throw_errno("setsockopt SO_SNDTIMEO handshake write");

      const ssize_t n = ::write(fd, bytes + sent, size - sent);
      if(n > 0) { sent += static_cast<size_t>(n); }
      else if(n < 0 && errno == EINTR) { continue; }
      else if(n < 0 && errno == EAGAIN)
        {
          // The single write exceeded its recomputed remaining budget; the
          // loop's deadline check (or a later partial) turns this into a
          // clean timeout error on the next iteration.
          continue;
        }
      else
        {
          throw_errno(what);
        }
    }
}

ClientInstanceID
_generate_client_instance_id()
{
  ClientInstanceID id;
  for(;;)
    {
      const ssize_t n = ::getrandom(&id,sizeof(id),0);
      if(n == static_cast<ssize_t>(sizeof(id)) && id.valid())
        return id;
      if(n < 0 && errno == EINTR)
        continue;
      if(n < 0)
        throw_errno("getrandom client instance id");
      throw std::runtime_error("short getrandom client instance id");
    }
}

void
_send_client_handshake(const int fd,
                       const std::string &token,
                       const ClientInstanceID &client_instance_id)
{
  if(token.size() > std::numeric_limits<uint32_t>::max())
    throw std::invalid_argument("auth token is too large");
  if(!client_instance_id.valid())
    throw std::invalid_argument("invalid client instance id");

  // Bound the handshake writes against the same absolute deadline as the ack
  // wait below: a broken or malicious server that accepts the TCP connection
  // but never reads (zero advertised window) must not stall the foreground
  // mount indefinitely at write() before we ever reach the ack wait.
  constexpr uint64_t kHandshakeAckTimeoutNs = 10ULL * 1000ULL * 1000ULL * 1000ULL;
  const uint64_t deadline_ns = metric_now_ns() + kHandshakeAckTimeoutNs;

  std::array<uint8_t,kHandshakeFixedSize> header;
  store_be32(header.data() + 0,kHandshakeMagic);
  store_be16(header.data() + 4,kProtocolVersion);
  store_be16(header.data() + 6,0);
  store_be64(header.data() + 8,client_instance_id.high);
  store_be64(header.data() + 16,client_instance_id.low);
  store_be32(header.data() + 24,static_cast<uint32_t>(token.size()));

  // Both writes are bounded by the absolute deadline; _write_fully recomputes
  // the per-write budget from the remaining time before every syscall and
  // re-arms SO_SNDTIMEO, so a dribbling peer cannot stretch the send beyond
  // the deadline.
  _write_fully(fd,header.data(),header.size(),deadline_ns);
  _write_fully(fd,token.data(),token.size(),deadline_ns);
  // _write_fully re-arms SO_SNDTIMEO per write with the remaining budget;
  // clear it so the handshake ack wait (below) can apply its own recv
  // deadline. The steady-state socket timeouts — fixed SO_RCVTIMEO/
  // SO_SNDTIMEO from --io-timeout-ms, or unbounded blocking when disabled —
  // are armed after this function returns (open_connection →
  // arm_steady_state_socket_timeouts), before any reader/sender thread
  // starts.
  struct timeval no_send_timeout{0,0};
  if(::setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&no_send_timeout,sizeof(no_send_timeout)) != 0)
    throw_errno("setsockopt SO_SNDTIMEO restore");

  // Read the server's handshake acknowledgement so auth/version rejections are
  // reported as a clean, immediate error rather than surfacing later as an
  // opaque transport break (and so warmup doesn't reconnect-churn on them).
  // Bound the wait: a silent or half-open server must not hang setup. On the
  // reject-without-ack paths (bad magic, old server) the peer closes the
  // socket, which we observe here as EOF.
  // Bound the TOTAL ack wait against an absolute deadline, not a fixed per-recv
  // timeout: a peer that dribbles the 8-byte ack one byte at a time just under
  // a per-recv SO_RCVTIMEO could otherwise stretch setup to ~8x the intended
  // bound and stall the (foreground) mount during warmup. Recompute the
  // remaining budget into SO_RCVTIMEO before each recv, mirroring the server's
  // absolute-deadline handshake read (server.cpp _read_fully_fd).
  // The deadline above covers the handshake writes and this ack wait alike:
  // the ack wait consumes whatever budget remains of the same absolute bound.
  std::array<uint8_t,kHandshakeAckSize> ack;
  size_t got = 0;
  while(got < ack.size())
    {
      const uint64_t now_ns = metric_now_ns();
      if(now_ns >= deadline_ns)
        throw std::runtime_error("timed out waiting for server handshake ack");
      const uint64_t remaining_ns = deadline_ns - now_ns;
      // SO_RCVTIMEO of {0,0} disables the timeout (blocks forever), so floor a
      // sub-microsecond remainder at 1us rather than letting it disarm the wait.
      struct timeval recv_timeout{
        static_cast<time_t>(remaining_ns / 1000000000ULL),
        static_cast<suseconds_t>((remaining_ns % 1000000000ULL) / 1000ULL)};
      if((recv_timeout.tv_sec == 0) && (recv_timeout.tv_usec == 0))
        recv_timeout.tv_usec = 1;
      if(::setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&recv_timeout,sizeof(recv_timeout)) != 0)
        throw_errno("setsockopt SO_RCVTIMEO handshake");

      const ssize_t n = ::recv(fd,ack.data() + got,ack.size() - got,0);
      if(n > 0)
        {
          got += static_cast<size_t>(n);
          continue;
        }
      if(n == 0)
        throw std::runtime_error("server closed connection during handshake "
                                 "(version mismatch or connection rejected)");
      if(errno == EINTR)
        continue;
      if((errno == EAGAIN) || (errno == EWOULDBLOCK))
        throw std::runtime_error("timed out waiting for server handshake ack");
      throw_errno("recv handshake ack");
    }

  // Restore blocking-with-no-timeout after the ack wait; steady-state
  // timeout policy is applied once by arm_steady_state_socket_timeouts
  // (see above).
  struct timeval no_timeout{0,0};
  if(::setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&no_timeout,sizeof(no_timeout)) != 0)
    throw_errno("setsockopt SO_RCVTIMEO restore");

  if(read_be32(ack.data() + 0) != kHandshakeMagic)
    throw std::runtime_error("invalid server handshake ack (not a vbaurfs server?)");
  const uint16_t server_version = read_be16(ack.data() + 4);
  const uint16_t status = read_be16(ack.data() + 6);
  if(status == kHandshakeAckAuthFailed)
    throw std::runtime_error("authentication failed: server rejected the auth token");
  if((status == kHandshakeAckVersionMismatch) || (server_version != kProtocolVersion))
    throw std::runtime_error("protocol version mismatch: server speaks version "
                             + std::to_string(server_version)
                             + ", client speaks " + std::to_string(kProtocolVersion));
  if(status != kHandshakeAckOk)
    throw std::runtime_error("server rejected handshake (status "
                             + std::to_string(status) + ")");
}

void
_wait_for_request_completion(const std::shared_ptr<ClientRequestState> &state)
{
  uint64_t resumed_ns = 0;
  uint64_t published_ns = 0;
  // Responses that arrive before the caller waits should avoid the full
  // mutex+condvar path.
  bool ready = false;
  for(int spin = 0; spin < kRequestCompletionSpinCount; ++spin)
    {
      if(state->done.load(std::memory_order_acquire))
        {
          ready = true;
          if(state->metrics_start_ns != 0)
            resumed_ns = metric_now_ns();
          break;
        }
      cpu_relax();
    }

  if(!ready)
    {
      std::unique_lock<std::mutex> lock(state->mutex);
      // Optional per-request deadline: a live-but-silent server must not
      // wedge every in-flight FUSE operation indefinitely. 0 disables the
      // bound (trusted-server default). A spurious wake re-computes the
      // remaining budget, mirroring the handshake ack-wait loop.
      const uint64_t deadline_ms = request_deadline_ms();
      if(deadline_ms == 0)
        {
          state->cv.wait(lock,[&state] { return state->done.load(std::memory_order_relaxed); });
        }
      else
        {
          const auto deadline = std::chrono::steady_clock::now() +
                                std::chrono::milliseconds(deadline_ms);
          if(!state->cv.wait_until(lock,deadline,[&state] { return state->done.load(std::memory_order_relaxed); }))
            {
              // Abandon the request while still holding state->mutex —
                  // the same lock the reader thread holds when it claims the
                  // sink for a late response. The caller's sink memory may
                  // already be freed (or freed as soon as this RpcError
                  // propagates: fuse_read_cb's buffer dies with the callback),
                  // so detach the sink here and let a late response take the
                  // discard path. Requests with an owning sink
                  // (payload_sink_owner != nullptr) keep the buffer alive via
                  // the shared_ptr for the pending entry's lifetime, but
                  // detaching unconditionally is still correct: the waiter
                  // has left, so nobody will consume a late fill. The pending
                  // entry stays registered until the late response arrives or
                  // the connection fails; the reader consumes or discards every
                  // payload byte, keeping the wire stream in sync.
              state->payload_sink = nullptr;
              state->payload_sink_capacity = 0;
              throw RpcError(EIO,"request deadline exceeded");
            }
        }
      if(state->metrics_start_ns != 0)
        {
          // The CV has returned with done true and mutex held. Read the
          // publication timestamp before releasing that same mutex.
          resumed_ns = metric_now_ns();
          published_ns = state->metrics_published_ns;
        }
    }

  // The early-ready path did not otherwise need state->mutex; take it only
  // when metrics are enabled to read the post-done publication timestamp.
  // A timed-out waiter throws above, so a later response cannot produce a
  // negative or otherwise bogus wake duration.
  if((resumed_ns != 0) && (published_ns == 0))
    {
      std::lock_guard<std::mutex> lock(state->mutex);
      published_ns = state->metrics_published_ns;
    }
  if((resumed_ns != 0) && (published_ns != 0) && (resumed_ns >= published_ns))
    metric_observe("transport.request.publish_to_resume_ns",
                   resumed_ns - published_ns);

  if(state->status != 0)
    throw RpcError(state->status,state->error_message);
}
}

// Mark a pending request failed: publish errnum/message, release-store done,
// and clear payload state. Callers own the surrounding notify/metrics tails.
void mark_request_failed(const std::shared_ptr<ClientRequestState> &state,
                         const int errnum,
                         const std::string_view message)
{
  std::lock_guard<std::mutex> lock(state->mutex);
  state->status = errnum;
  assign_error_message_nothrow(&state->error_message,message);
  state->done.store(true,std::memory_order_release);
  if(state->metrics_start_ns != 0)
    state->metrics_published_ns = metric_now_ns();
  state->payload.clear();
  state->payload_sink = nullptr;
  state->payload_sink_capacity = 0;
  state->payload_sink_size = 0;
}

ClientConnection::ClientConnection(const int fd, const bool track_last_used)
  : _fd(fd),
    _broken(false),
    _in_flight(0),
    _reserved(0),
    _last_used_ns(metric_now_ns()),
    _track_last_used(track_last_used),
    _pending(),
    _outbox()
{
  _pending.reserve(64);
  _outbox.reserve(64);

  // Both thread creations are guarded: if either std::thread ctor throws
  // (std::system_error from pthread_create EAGAIN/ENOMEM, or bad_alloc) the
  // object never finishes constructing, so ~ClientConnection will not run and
  // _fd would leak. Shut the socket down, join whichever threads did start,
  // close the fd, then rethrow. Joining before rethrow is also required so
  // the std::thread member destructors (which run as the exception unwinds
  // out of the ctor body) don't see a joinable thread and std::terminate.
  try
    {
      _reader = std::thread(&ClientConnection::reader_loop,this);
      _sender = std::thread(&ClientConnection::sender_loop,this);
    }
  catch(...)
    {
      ::shutdown(_fd,SHUT_RDWR);
      if(_sender.joinable())
        _sender.join();
      if(_reader.joinable())
        _reader.join();
      ::close(_fd);
      throw;
    }
}

ClientConnection::~ClientConnection()
{
  fail_transport(EIO,"connection closed");
  if(_sender.joinable())
    _sender.join();
  if(_reader.joinable())
    _reader.join();
  ::close(_fd);
}

std::shared_ptr<ClientRequestState>
ClientConnection::start_request_impl(const uint64_t request_id,
                                     const Opcode opcode,
                                     std::vector<uint8_t> payload_prefix,
                                     const uint8_t *payload_suffix_data,
                                     const size_t payload_suffix_size,
                                     std::shared_ptr<void> payload_suffix_owner,
                                     uint8_t *payload_sink,
                                     const size_t payload_sink_capacity,
                                     std::shared_ptr<void> payload_sink_owner,
                                     const RequestCredentials &credentials)
{
  auto pending = std::make_shared<ClientRequestState>(opcode);
  pending->payload_sink = payload_sink;
  pending->payload_sink_capacity = payload_sink_capacity;
  pending->payload_sink_owner = std::move(payload_sink_owner);
  if(metrics_enabled())
    pending->metrics_start_ns = metric_now_ns();

  size_t pending_size_after_insert;
  {
    std::lock_guard<std::mutex> lock(_pending_mutex);
    if(__builtin_expect(broken(),0))
      {
        _saturating_sub(&_reserved,1);
        throw RpcError(EIO,"connection unavailable");
      }
    if(__builtin_expect(_pending.capacity() == _pending.size(),0))
      _pending.reserve(_pending.size() + 16);
    try
      {
        _pending.emplace_back(request_id,pending);
        pending_size_after_insert = _pending.size();
      }
    catch(...)
      {
        _saturating_sub(&_reserved,1);
        throw;
      }
    _in_flight.fetch_add(1,std::memory_order_relaxed);
    _saturating_sub(&_reserved,1);
  }
  // Hoist out of _pending_mutex: the histogram has its own atomic and
  // doesn't need the lock. Holding _pending_mutex through the observation
  // serialised every dispatcher's start_request through this lock for
  // an observation that has nothing to do with the map.
  metric_observe("transport.pending.size",pending_size_after_insert);

  bool send_directly = false;
  try
    {
      size_t outbox_size_after_push = 0;
      bool needs_notify = false;
      {
        std::lock_guard<std::mutex> lock(_outbox_mutex);
        if(__builtin_expect(broken(),0))
          throw RpcError(EIO,"connection unavailable");
        // Nothing queued and nobody writing: every earlier request is
        // already fully on the wire, so this caller can write its own frame
        // and skip the sender-thread wake (a futex round trip on the
        // latency-critical small-RPC path). _sending keeps the sender and
        // other callers off _fd until this write finishes. Large bulk
        // requests stay on the sender so a partial write cannot copy a large
        // unsent suffix on the caller thread. A non-empty suffix also uses
        // the sender when other requests are outstanding, preserving its
        // batching opportunity under concurrency; zero-payload sends retain
        // their direct path. The in-flight count is only a send heuristic,
        // never a wire-ordering condition.
        if(!_sending && _outbox.empty() &&
           (payload_suffix_size <= kMaxDirectPayloadSuffixSize) &&
           ((payload_suffix_size == 0) ||
            (_in_flight.load(std::memory_order_relaxed) == 1)))
          {
            _sending = true;
            send_directly = true;
          }
        else
          {
            if(__builtin_expect(_outbox.capacity() == _outbox.size(),0))
              _outbox.reserve(_outbox.size() + 16);
            needs_notify = _outbox.empty();
            _outbox.emplace_back(OutboundRequest{
              request_id,
              opcode,
              std::move(payload_prefix),
              payload_suffix_data,
              payload_suffix_size,
              std::move(payload_suffix_owner),
              credentials,
            });
            outbox_size_after_push = _outbox.size();
          }
      }
      // Notify the sender after releasing _outbox_mutex. The sender waits on
      // _outbox_cv while holding the same mutex, so notifying with the lock
      // held would wake it only to immediately block on re-acquiring the
      // mutex when this scope's lock_guard destructor finally runs. Only
      // notify on empty→non-empty transitions; a sender that is busy
      // re-checks the outbox before it waits again.
      if(needs_notify)
        _outbox_cv.notify_one();
      if(!send_directly)
        metric_observe("transport.outbox.size",outbox_size_after_push);
    }
  catch(...)
    {
      metric_count("transport.send.failures");
      fail_transport(EIO,"send enqueue failed");
      throw RpcError(EIO,"send enqueue failed");
    }

  if(send_directly)
    {
      // The caller's thread must never block on a full socket buffer: with
      // --io-timeout-ms 0 nothing would ever interrupt that write, and the
      // request would miss its --request-deadline-ms because it never
      // reached the deadline wait. So the direct write is non-blocking.
      // Whatever did not fit (the whole frame, or the tail of a partly
      // written one) goes to the FRONT of the outbox for the sender: a tail
      // must be the next bytes on the wire, and requests queued while this
      // caller held _sending were started after it.
      TrySendResult result = TrySendResult::WouldBlock;
      std::vector<uint8_t> unsent;
      bool failed = false;
      try
        {
          if(payload_suffix_size == 0)
            result = try_send_message(_fd,request_id,opcode,payload_prefix,credentials,&unsent);
          else
            result = try_send_message(_fd,request_id,opcode,0,payload_prefix,
                                      payload_suffix_data,payload_suffix_size,
                                      credentials,&unsent);
        }
      catch(const std::exception &error)
        {
          failed = true;
          metric_count("transport.send.failures");
          fail_transport(EIO,error.what());
        }
      // On failure fail_transport has already marked this request (and
      // every other pending one) failed; the waiter reports it, exactly as
      // when the sender thread's write fails.
      bool wake_sender;
      try
        {
          std::lock_guard<std::mutex> lock(_outbox_mutex);
          _sending = false;
          if(!failed && (result != TrySendResult::Sent) && !broken())
            {
              const bool tail = (result == TrySendResult::Partial);
              _outbox.insert(_outbox.begin(),OutboundRequest{
                request_id,
                opcode,
                tail ? std::move(unsent) : std::move(payload_prefix),
                tail ? nullptr : payload_suffix_data,
                tail ? 0 : payload_suffix_size,
                tail ? nullptr : std::move(payload_suffix_owner),
                credentials,
                tail,
              });
            }
          wake_sender = !failed && !_outbox.empty();
        }
      catch(...)
        {
          metric_count("transport.send.failures");
          fail_transport(EIO,"send enqueue failed");
          throw RpcError(EIO,"send enqueue failed");
        }
      if(!failed)
        metric_count((result == TrySendResult::Sent) ? "transport.send.direct" :
                     "transport.send.direct_deferred");
      if(wake_sender)
        _outbox_cv.notify_one();
    }

  return pending;
}

RawByteBuffer
ClientConnection::wait_request(const std::shared_ptr<ClientRequestState> &state)
{
  _wait_for_request_completion(state);
  // No payload_sink branch: wait_request is reached only through
  // ClientRequest::wait(), which is only called by request_async overloads
  // that do NOT install a sink (the 2-arg payload-only and 4-arg prefix+
  // suffix variants in client.cpp). The sink-aware request_async overloads
  // pair with wait_size() → wait_request_size() instead; that path stays
  // out of this function entirely. So state->payload_sink is always nullptr
  // here, and the previous defensive copy-from-sink branch was unreachable.
  return std::move(state->payload);
}

size_t
ClientConnection::wait_request_size(const std::shared_ptr<ClientRequestState> &state)
{
  _wait_for_request_completion(state);
  return state->payload_sink_size;
}

void
ClientConnection::sender_loop()
{
  try
    {
      std::vector<OutboundMessageView> views;
      views.reserve(64);
      // batch is hoisted out of the for-loop so its capacity is retained across
      // iterations. After the inner processing loop we batch.clear() — which
      // destroys the items but keeps the underlying storage. The next iteration's
      // swap moves that preallocated capacity into _outbox, where the producer's
      // next push_back reuses it instead of allocating fresh. std::vector is
      // used instead of std::deque because contiguous storage gives faster
      // emplace_back / iteration and swap is equally cheap (three pointer swaps).
      std::vector<OutboundRequest> batch;
      batch.reserve(64);
      // Whether this thread currently holds _sending (claimed for the batch
      // it just sent). Only release a claim we own: on the first pass a
      // caller may already hold _sending for a direct write on this fresh
      // connection, and clearing it would let a second writer onto _fd.
      bool claimed = false;
      for(;;)
        {
          {
            std::unique_lock<std::mutex> lock(_outbox_mutex);
            if(claimed)
              _sending = false;
            _outbox_cv.wait(lock,[this] {
              return broken() || (!_outbox.empty() && !_sending);
            });
            _sending = true;
            claimed = true;
            batch.swap(_outbox);
          }

          if(__builtin_expect(broken(),0))
            return;

          // Hoist batch.size() once for the histogram and views preallocation.
          const size_t batch_size = batch.size();
          metric_observe("transport.sender.batch_size",batch_size);

          // Batch multiple messages into a single writev when payload is small,
          // which dominates by count (ack-style WriteFH responses, GetAttr,
          // etc.). Bulk requests with a payload suffix go through send_message
          // separately so we don't fragment the outgoing iov stream. flush_views
          // leaves the vector empty, so only the capacity needs sizing here.
          views.reserve(batch_size);
          // Tracked incrementally as views are appended so the post-send
          // metric branch doesn't have to walk the whole view vector to sum
          // bytes. Same pattern as serve_responses.batch_payload_bytes.
          size_t batch_payload_bytes = 0;

          const auto flush_views = [this,&views,&batch_payload_bytes]() {
            if(views.empty())
              return;
            const uint64_t send_start_ns = metrics_enabled() ? metric_now_ns() : 0;
            try
              {
                send_messages(_fd,views);
              }
            catch(const SocketStallError &)
              {
                // Steady-state SO_SNDTIMEO fired mid-batch: the server
                // consumed an unknown prefix of the wire bytes, so the
                // connection is unusable. fail_transport marks every
                // in-flight request failed and wakes their waiters; the
                // rethrow unwinds into sender_loop's outer catch, which
                // returns after teardown.
                metric_count("transport.send.failures");
                fail_transport(EIO,"server stalled receiving requests (io-timeout-ms)");
                throw;
              }
            catch(const std::exception &error)
              {
                metric_count("transport.send.failures");
                fail_transport(EIO,error.what());
                throw;
              }
            if(send_start_ns != 0)
              {
                metric_observe("transport.sender.send_ns",
                               metric_now_ns() - send_start_ns);
                metric_observe("transport.sender.bytes",batch_payload_bytes);
              }
            views.clear();
            batch_payload_bytes = 0;
          };

          try
            {
              for(auto it = batch.begin(); it != batch.end(); ++it)
                {
                  auto &request = *it;
                  // Prefetch the next element so the sequential walk stays
                  // ahead of cache misses.
                  if(__builtin_expect(it + 1 != batch.end(),1))
                    __builtin_prefetch(&*(it + 1),0,1);

                  if(__builtin_expect(broken(),0))
                    return;

                  // The unsent rest of a frame a caller started directly.
                  // Only ever the first batch entry, so flush_views() has
                  // nothing queued ahead of it.
                  if(__builtin_expect(request.frame_tail,0))
                    {
                      try
                        {
                          send_bytes(_fd,request.payload_prefix);
                        }
                      catch(const SocketStallError &)
                        {
                          metric_count("transport.send.failures");
                          fail_transport(EIO,"server stalled receiving requests (io-timeout-ms)");
                          return;
                        }
                      catch(const std::exception &error)
                        {
                          metric_count("transport.send.failures");
                          fail_transport(EIO,error.what());
                          return;
                        }
                      continue;
                    }

                  // Bulk requests with a separate payload suffix are sent as a
                  // standalone writev so we keep zero-copy semantics (the
                  // suffix is the user-supplied buffer, not in the OutboundMessageView).
                  if(__builtin_expect(request.payload_suffix_size > 0,0))
                    {
                      flush_views();
                      const uint64_t send_start_ns = metrics_enabled() ? metric_now_ns() : 0;
                      try
                        {
                          send_message(_fd,
                                       request.request_id,
                                       request.opcode,
                                       0,
                                       request.payload_prefix,
                                       request.payload_suffix_data,
                                       request.payload_suffix_size,
                                       request.credentials);
                        }
                      catch(const SocketStallError &)
                        {
                          metric_count("transport.send.failures");
                          fail_transport(EIO,"server stalled receiving requests (io-timeout-ms)");
                          return;
                        }
                      catch(const std::exception &error)
                        {
                          metric_count("transport.send.failures");
                          fail_transport(EIO,error.what());
                          return;
                        }
                      if(send_start_ns != 0)
                        {
                          metric_observe("transport.sender.send_ns",
                                         metric_now_ns() - send_start_ns);
                          metric_observe("transport.sender.bytes",
                                         request.payload_prefix.size() + request.payload_suffix_size);
                        }
                      request.payload_suffix_owner.reset();
                      continue;
                    }

                  views.emplace_back(OutboundMessageView{
                    request.request_id,
                    request.opcode,
                    0,
                    request.payload_prefix.data(),
                    request.payload_prefix.size(),
                    request.credentials,
                  });
                  batch_payload_bytes += request.payload_prefix.size();
                }
              flush_views();
            }
          catch(const std::exception &)
            {
              return;
            }

          // No post-flush owner-drop pass needed: the only entries that ever
          // carry a non-null payload_suffix_owner are suffix sends, and those
          // already reset() their owner immediately after the writev before
          // `continue`-ing. Non-suffix entries pass nullptr at start_request
          // and never had an owner to drop. An explicit reset loop here would
          // just walk N entries calling reset() on null shared_ptrs.
          //
          // batch.clear() destroys the OutboundRequest items (running their
          // dtors, which is where any leftover payload_prefix vector frees)
          // but retains the vector allocation. The next iteration's
          // batch.swap(_outbox) moves that preallocated storage into _outbox,
          // where the producer reuses it on its next push instead of
          // allocating fresh.
          batch.clear();
        }
    }
  catch(const std::exception &error)
    {
      fail_transport(EIO,error.what());
    }
  catch(...)
    {
      fail_transport(EIO,"unknown exception in sender_loop");
    }
}

void
ClientConnection::reader_loop()
{
  try
    {
      BufferedSocketReader socket_reader(_fd);
      for(;;)
        {
          // Default-initialised: recv_message_header() writes every field
          // (magic, version, opcode, request_id, status, payload_size,
          // credentials.{uid,gid}) on the success path before any caller
          // reads them; on `read_fully` failure it returns false and we
          // return before touching `header`. So the value-init memset that
          // `= {}` would impose is dead work on every RPC response.
          MessageHeader header;

          // Steady-state socket stall handling. The fixed SO_RCVTIMEO
          // applies to every recv, including this wait for the next
          // response header. Retry the wait ONLY when the connection is
          // provably fully idle: no header bytes buffered/peekable AND no
          // requests in flight. Anything else — a partial header (buffered
          // or thrown mid-read) or any in-flight request — turns the stall
          // fatal: either the framing position is unknown, or the server
          // is past responding to a request whose deadline bookkeeping
          // (F-01 sink handling) already treated it as lost. Note this
          // also bounds response latency: a server silent past the
          // timeout with a request outstanding loses the connection.
          try
            {
              if(!recv_message_header(socket_reader,&header))
                {
                  fail_transport(EIO,"server disconnected");
                  return;
                }
            }
          catch(const SocketStallError &stall)
            {
              // read_exactly's classification is authoritative: it sees the
              // bytes it already memcpy'd into its caller's buffer, which
              // peek() can no longer observe. Idle = provably clean message
              // boundary; combined with no in-flight requests the header
              // wait is retried. Partial (torn header) or any in-flight
              // request is fatal: either the framing position is unknown,
              // or the server is past responding to a request whose
              // deadline bookkeeping (F-01 sink handling) already treated
              // it as lost.
              const bool partial = (stall.context() != SocketTimeoutContext::Idle);
              const bool outstanding = (_in_flight.load(std::memory_order_acquire) > 0);
              if(partial || outstanding)
                {
                  fail_transport(EIO,
                                 "server stalled mid-response (io-timeout-ms)");
                  return;
                }
              continue;
            }

          // Header read completion is the start of this local processing
          // interval; payload consumption and done publication are included.
          const uint64_t response_read_ns =
            metrics_enabled() ? metric_now_ns() : 0;

          std::shared_ptr<ClientRequestState> pending;
          size_t pending_size_after_erase = 0;
          {
            std::lock_guard<std::mutex> lock(_pending_mutex);
            const auto it = std::find_if(_pending.begin(),_pending.end(),
                                         [&header](const auto &entry) {
                                           return entry.first == header.request_id;
                                         });
            if(__builtin_expect(it != _pending.end(),1))
              {
                pending = std::move(it->second);
                *it = std::move(_pending.back());
                _pending.pop_back();
                pending_size_after_erase = _pending.size();
              }
          }
          // pending is non-null only on the find hit (the sole assignment);
          // keep this outside _pending_mutex: fail_transport locks
          // _pending_mutex itself, and std::mutex is not recursive, so
          // calling it under the pending lock would self-deadlock.
          if(pending == nullptr)
            {
              fail_transport(EPROTO,"unexpected response request id");
              return;
            }
          // Hoist out of _pending_mutex: histogram has its own atomic and
          // doesn't need the lock. Releases the mutex sooner so the next
          // start_request_impl on this connection isn't held up by a
          // metric write.
          metric_observe("transport.pending.size",pending_size_after_erase);
          // Refresh last_used BEFORE the in-flight decrement: prune_idle_locked
          // (on another thread, under the pool mutex) tests load()==0 together
          // with last_used. If the decrement landed first, a connection that
          // just handled a response could briefly read load()==0 with a stale
          // last_used and be needlessly pruned (pool churn). mark_used() is a
          // relaxed store; ordering it first keeps the timestamp fresh so a
          // load()==0 observation always pairs with a current last_used.
          mark_used();
          _saturating_sub(&_in_flight,1);

          const auto fail_current = [&pending,&response_read_ns](const int errnum, const std::string_view message) {
            mark_request_failed(pending,errnum,message);
            const uint64_t published_ns = pending->metrics_published_ns;
            // Wake the waiter ahead of the metric writes — the histogram
            // and counter each carry their own atomic, so the caller
            // observing `done==true` doesn't need to block on them.
            pending->cv.notify_one();
            if((response_read_ns != 0) && (published_ns != 0) &&
               (published_ns >= response_read_ns))
              metric_observe("transport.response.read_to_publish_ns",
                             published_ns - response_read_ns);
            emit_transport_error_metrics(pending->opcode,pending->metrics_start_ns);
          };

          bool direct_to_sink = false;
          bool sink_overflow = false;
          try
            {
              const auto read_payload = [this,&socket_reader,&pending,&fail_current](uint8_t *data, const size_t size) {
                if(socket_reader.read_exactly(data,size))
                  return true;
                fail_current(EIO,"server disconnected during response payload");
                fail_transport(EIO,"server disconnected during response payload");
                return false;
              };

              if(header.payload_size > 0)
                {
                  // The direct-to-sink fill runs while holding state->mutex:
                  // the deadline path in _wait_for_request_completion abandons
                  // (nulls) the sink under that same mutex, so holding it
                  // across read_exactly guarantees the waiter cannot detach
                  // the sink — and the FUSE callback cannot free the caller's
                  // buffer — while this thread is writing into it. The same
                  // locked pass classifies the branch (direct fill / heap
                  // fill / discard) so no unlocked payload_sink reads remain.
                  // fail_current locks this same mutex, so a payload-read
                  // failure is recorded in a local and handled after
                  // unlocking. A fully silent server never starts a payload
                  // fill, so the mutex stays free and the deadline still
                  // fires on the waiter's side.
                  bool fill_failed = false;
                  bool sink_null = false;
                  {
                    std::lock_guard<std::mutex> sink_lock(pending->mutex);
                    if((pending->payload_sink != nullptr) &&
                       (header.payload_size <= pending->payload_sink_capacity))
                      {
                        if(socket_reader.read_exactly(pending->payload_sink,header.payload_size))
                          direct_to_sink = true;
                        else
                          fill_failed = true;
                      }
                    else if(pending->payload_sink == nullptr)
                      sink_null = true;
                  }
                  if(fill_failed)
                    {
                      fail_current(EIO,"server disconnected during response payload");
                      fail_transport(EIO,"server disconnected during response payload");
                      return;
                    }
                  if(sink_null)
                    {
                      pending->payload.resize_uninitialized(header.payload_size);
                      if(!read_payload(pending->payload.data(),pending->payload.size()))
                        return;
                    }
                  else if(!direct_to_sink)
                    {
                      // Sink overflow: the caller provided a direct-read
                      // buffer but the response is larger than it. We must
                      // consume the bytes from the wire to keep the stream
                      // in sync, but the payload is discarded (error path).
                      // Use a small stack scratch buffer to avoid a heap
                      // allocation + zero-init that the old vector-based
                      // path imposed (~7% of microbenchmark CPU).
                      constexpr size_t kDiscardChunk = 64 * 1024;
                      std::array<uint8_t,kDiscardChunk> discard;
                      size_t remaining = header.payload_size;
                      while(remaining > 0)
                        {
                          const size_t chunk = std::min(remaining,discard.size());
                          if(!read_payload(discard.data(),chunk))
                            return;
                          remaining -= chunk;
                        }
                      sink_overflow = true;
                    }
                }
            }
          catch(const std::exception &error)
            {
              fail_current(EIO,error.what());
              fail_transport(EIO,error.what());
              return;
            }

          if(header.opcode != pending->opcode)
            {
              mark_request_failed(pending,EPROTO,"unexpected response opcode");
              const uint64_t published_ns = pending->metrics_published_ns;
              pending->cv.notify_one();
              if((response_read_ns != 0) && (published_ns != 0) &&
                 (published_ns >= response_read_ns))
                metric_observe("transport.response.read_to_publish_ns",
                               published_ns - response_read_ns);
              fail_transport(EPROTO,"unexpected response opcode");
              return;
            }

          if(sink_overflow)
            {
              mark_request_failed(pending,EOVERFLOW,"response payload exceeded direct buffer");
            }
          else
            {
              std::lock_guard<std::mutex> lock(pending->mutex);
              pending->status = header.status;
              if(header.status != 0)
                // std::generic_category().message() returns a fresh, thread-
                // safe std::string with the errno text (unlike std::strerror's
                // shared static buffer, which racing per-connection reader
                // threads could corrupt). assign_errno_message_nothrow runs
                // the allocation inside its own try.
                assign_errno_message_nothrow(&pending->error_message,
                                             static_cast<int>(header.status));
              if(direct_to_sink)
                pending->payload_sink_size = header.payload_size;
              pending->done.store(true,std::memory_order_release);
              if(pending->metrics_start_ns != 0)
                pending->metrics_published_ns = metric_now_ns();
            }
          const uint64_t response_published_ns = pending->metrics_published_ns;
          // Wake the wait_request thread before bumping latency/payload
          // metrics. Each metric carries its own atomic; on a hot RPC path
          // the woken caller can start processing the response while this
          // reader thread is still emitting histograms — the two operations
          // are independent.
          pending->cv.notify_one();
          if((response_read_ns != 0) && (response_published_ns != 0) &&
             (response_published_ns >= response_read_ns))
            metric_observe("transport.response.read_to_publish_ns",
                           response_published_ns - response_read_ns);
          if(pending->metrics_start_ns != 0)
            {
              try
                {
                  metric_observe(metric_name_for_opcode("transport.request.",
                                                        pending->opcode,
                                                        ".latency_ns"),
                                 metric_now_ns() - pending->metrics_start_ns);
                  metric_observe(metric_name_for_opcode("transport.request.",
                                                        pending->opcode,
                                                        ".payload_bytes"),
                                 header.payload_size);
                  if(header.status != 0)
                    metric_count(metric_name_for_opcode("transport.request.",
                                                        pending->opcode,
                                                        ".errors"));
                }
              catch(...)
                {
                  // A transient metric allocation failure must not tear down
                  // a healthy TCP connection after the response was already
                  // delivered. Swallow and continue.
                }
            }
        }
    }
  catch(const std::exception &error)
    {
      fail_transport(EIO,error.what());
    }
  catch(...)
    {
      fail_transport(EIO,"unknown exception in reader_loop");
    }
}

void
ClientConnection::fail_transport(const int errnum, const std::string_view message)
{
  if(_broken.exchange(true,std::memory_order_acq_rel))
    return;

  ::shutdown(_fd,SHUT_RDWR);

  // Wake the sender thread so it observes shutdown and exits cleanly. Also
  // drop any pending outbound requests; their state entries below will be
  // marked done with errnum.
  //
  // Notify unconditionally: the sender can be parked with a non-empty outbox
  // while a caller holds _sending for a direct write, so "outbox was empty"
  // no longer implies "sender is the only one who could be asleep". This is
  // a cold (per-disconnect) path. notify_all stays outside the lock so the
  // woken sender doesn't immediately block re-acquiring _outbox_mutex.
  {
    std::lock_guard<std::mutex> lock(_outbox_mutex);
    _outbox.clear();
  }
  _outbox_cv.notify_all();

  std::vector<std::pair<uint64_t,std::shared_ptr<ClientRequestState>>> pending;
  size_t pending_drained_count = 0;
  {
    std::lock_guard<std::mutex> lock(_pending_mutex);
    pending_drained_count = _pending.size();
    pending.swap(_pending);
  }
  // metric_observe carries its own atomic; emit after dropping _pending_mutex.
  metric_observe("transport.pending.drained",pending_drained_count);
  _saturating_sub(&_in_flight,pending_drained_count);
  // Do NOT reset _reserved to 0 here. An acquire() thread that already called
  // reserve_slot() (bumping _reserved) outside this lock may still be on its
  // way to start_request_impl, where it will see broken() and decrement. A
  // store(0) racing that decrement underflows _reserved (0 -> SIZE_MAX). The
  // saturating_sub used at every decrement site now clamps at 0 instead, and
  // the broken-skip in acquire() means a broken connection is never handed
  // out again, so a transiently-positive _reserved on a broken (and soon
  // pruned) connection is harmless.

  for(auto &entry : pending)
    {
      auto &response = entry.second;
      {
        std::lock_guard<std::mutex> lock(response->mutex);
        if(response->done.load(std::memory_order_relaxed))
          continue;
        response->status = errnum;
        assign_error_message_nothrow(&response->error_message,message);
        response->done.store(true,std::memory_order_release);
        if(response->metrics_start_ns != 0)
          response->metrics_published_ns = metric_now_ns();
      }
      // Wake the waiter ahead of the per-request latency/error metric
      // writes. Cold path (per-disconnect), but the same hurry-up-and-wait
      // shape we're fixing everywhere — wake first, emit metrics second.
      // emit_transport_error_metrics swallows a transient metric OOM so the
      // drain loop always finishes marking every pending request done.
      response->cv.notify_one();
      emit_transport_error_metrics(response->opcode,response->metrics_start_ns);
    }
}

ConnectionPool::ConnectionPool(std::string host,
                               const uint16_t port,
                               const size_t min_connections,
                               const size_t max_connections,
                               const uint64_t idle_connection_timeout_seconds,
                               std::string auth_token)
  : _host(std::move(host)),
    _port(port),
    _min_connections(min_connections),
    _max_connections(max_connections),
    _idle_connection_timeout_ns(_timeout_seconds_to_ns(idle_connection_timeout_seconds)),
    _connecting(0),
    _acquire_counter(0),
    _auth_token(std::move(auth_token)),
    _client_instance_id(_generate_client_instance_id()),
    _slots(),
    _mutex(),
    _cv()
{
  if(_max_connections == 0)
    throw std::invalid_argument("max_connections must be > 0");
  if(_min_connections > _max_connections)
    throw std::invalid_argument("min_connections cannot exceed max_connections");
}

ConnectionPool::~ConnectionPool()
{
  std::lock_guard<std::mutex> lock(_mutex);
  _slots.clear();
}

std::shared_ptr<ClientConnection>
ConnectionPool::open_connection()
{
  int fd = connect_tcp(_host,_port);
  try
    {
      _send_client_handshake(fd,_auth_token,_client_instance_id);
      // Arm the steady-state stall bound once, after the handshake cleared
      // its own per-syscall deadlines and before any reader/sender thread
      // starts. Fixed SO_RCVTIMEO/SO_SNDTIMEO: no per-syscall setsockopt on
      // the hot path. No-op when --io-timeout-ms is 0 (unbounded blocking,
      // the historical default).
      vbaurfs::arm_steady_state_socket_timeouts(fd);
      const int owned_fd = fd;
      fd = -1;
      return std::make_shared<ClientConnection>(owned_fd,
                                                _idle_connection_timeout_ns != 0);
    }
  catch(...)
    {
      if(fd >= 0)
        ::close(fd);
      throw;
    }
}

void
ConnectionPool::warmup()
{
  while(true)
    {
      std::vector<std::shared_ptr<ClientConnection>> dead;
      {
        std::lock_guard<std::mutex> lock(_mutex);
        prune_broken_locked(&dead);
        if(_slots.size() >= _min_connections)
          return;
      }
      // dead (if non-empty) drops here, after the lock_guard released _mutex,
      // so broken-connection teardown/joins run unlocked. (On the early
      // return above, dead destructs during stack unwind — also unlocked.)

      auto connection = open_connection();
      std::lock_guard<std::mutex> lock(_mutex);
      _slots.push_back(std::move(connection));
    }
}

std::shared_ptr<ClientConnection>
ConnectionPool::acquire()
{
  const bool metrics = metrics_enabled();

  // Fast path: reuse the thread's last connection without taking the pool
  // mutex. On workloads where a thread issues back-to-back RPCs this avoids
  // the dominant contention source. The weak_ptr becomes expired if the
  // connection is pruned from the pool, and broken()/load() guard against
  // using a dead or saturated connection. g_tl_pool ensures we don't reuse
  // a connection from a different ConnectionPool instance.
  auto cached = g_tl_connection.lock();
  if(__builtin_expect((g_tl_pool == this) && (cached != nullptr) && (!cached->broken()),1))
    {
      const size_t load = cached->load();
      if(__builtin_expect(load < kThreadLocalConnectionMaxLoad,1))
        {
          cached->reserve_slot();
          if(metrics)
            {
              metric_observe("transport.acquire.mutex_wait_ns",0);
              metric_count("transport.acquire.tl_reuse");
              metric_observe("transport.acquire.selected_load",load);
            }
          return cached;
        }
    }

  const uint64_t lock_start_ns = metrics ? metric_now_ns() : 0;
  std::unique_lock<std::mutex> lock(_mutex);
  // Snapshot the mutex_wait_ns value under the lock but defer the
  // metric_observe to fire after lock.unlock() at each return path.
  // Same hoist family as the per-acquire idle/new/multiplexed metrics
  // already deferred below: the histogram has its own atomic, so emitting it
  // under _mutex only pinned the next acquire() waiting on _mutex behind a
  // metric write. Computed once here; the value is fixed as of first lock
  // acquisition. _cv.wait re-acquires for the loop, but the original metric
  // only measured the initial acquisition cost, which we preserve.
  const uint64_t mutex_wait_ns = metrics ? (metric_now_ns() - lock_start_ns) : 0;

  for(;;)
    {
      // Prune broken connections on every acquire, not every 64th. A break
      // storm that fills the pool with broken entries must be drained
      // promptly — otherwise the cv.wait predicate below returns true on
      // `_slots.empty() == false` and wait returns immediately, leaving
      // the for-loop pegging one CPU core spinning until something else
      // advances the counter to the 64th-acquire prune. The prune itself
      // is a no-op on a stable pool (a single broken() check per slot).
      // idle-prune is kept on the 64th-stride because it's a clock read
      // and LRU walk — the common steady-state acquire path should not
      // pay that.
      std::vector<std::shared_ptr<ClientConnection>> dead;
      // Drop any pruned connections outside _mutex: ~ClientConnection joins the
      // reader+sender threads, which must not block every other acquire() on
      // the pool mutex. Re-reads of _slots after relock are safe (done below).
      const auto drain_dead = [&dead,&lock] {
        if(!dead.empty())
          {
            lock.unlock();
            dead.clear();
            lock.lock();
          }
      };
      // Both prune calls push into the same `dead`; compact_slots resizes
      // _slots in place, so prune_idle's size/early-return guards stay correct
      // whether or not broken entries were just removed. One drain at the end
      // drops everything outside the lock.
      prune_broken_locked(&dead);
      if((++_acquire_counter & 63U) == 0U)
        prune_idle_locked(&dead);
      drain_dead();

      // Track best by index instead of carrying a shared_ptr through the
      // search loop. With max_connections=32 and monotonically decreasing
      // loads (least-loaded last), assigning best = connection on every
      // tracking update minted up to N atomic refcount inc/dec pairs per
      // acquire — one to copy each new candidate in, one to drop the
      // previous candidate. Since we already hold _mutex for the duration
      // of this scan, _slots[i] won't be reordered or destroyed; an index
      // is sufficient until the multiplexed-return branch promotes it to
      // a single shared_ptr copy on the way out.
      size_t best_idx = 0;
      size_t best_load = 0;
      bool have_best = false;
      const size_t slot_count = _slots.size();
      for(size_t i = 0; i < slot_count; ++i)
        {
          // CT-041 / PR-175: take an OWNING copy of the shared_ptr while
          // _mutex is still held. A const reference into _slots dangles if
          // a competing acquire runs prune/compact after this thread's
          // lock.unlock() below - the shared_ptr copy survives any slot
          // reallocation or erasure that the reference would not.
          const std::shared_ptr<ClientConnection> connection = _slots[i];
          // Prefetch the next slot's connection control block so the
          // linear scan doesn't stall on each atomic load.
          if(__builtin_expect(i + 1 < slot_count,1))
            __builtin_prefetch(_slots[i + 1].get(),0,1);
          // A broken connection drains to load()==0 but stays in _slots until
          // the next 64th-acquire prune. Handing it out makes every caller's
          // start_request_impl see broken(), decrement, and throw EIO — and
          // since the decrement restores load()==0 the next acquire picks it
          // again, producing a burst of EIO until prune finally removes it.
          // Skip broken connections up front so they are never selected.
          if(__builtin_expect(connection->broken(),0))
            continue;
          const size_t load = connection->load();
          if(load == 0)
            {
              connection->reserve_slot();
              // Drop _mutex before bumping the per-acquire metrics. Both
              // metric_count + metric_observe carry their own atomics; on a
              // hot pool the next acquire() blocked on _mutex doesn't need
              // to wait through the histogram update. reserve_slot() is the
              // last operation that needs the lock — it just bumps an atomic
              // on the connection itself.
              lock.unlock();
              if(metrics)
                {
                  metric_observe("transport.acquire.mutex_wait_ns",mutex_wait_ns);
                  metric_count("transport.acquire.idle");
                  metric_observe("transport.acquire.selected_load",0);
                }
              g_tl_connection = connection;
              g_tl_pool = this;
              return connection;
            }

          if((!have_best) || (load < best_load))
            {
              best_idx = i;
              best_load = load;
              have_best = true;
            }
        }

      if((_slots.size() + _connecting) < _max_connections)
        {
          ++_connecting;
          lock.unlock();

          std::shared_ptr<ClientConnection> connection;
          try
            {
              connection = open_connection();
            }
          catch(...)
            {
              lock.lock();
              --_connecting;
              _cv.notify_all();
              throw;
            }

          lock.lock();
          --_connecting;
          _slots.push_back(connection);
          const size_t pool_size_after_push = _slots.size();
          connection->reserve_slot();
          // Drop the lock before notify_all + metrics. Other ConnectionPool
          // ::acquire callers waiting on _cv would otherwise wake only to
          // re-block on _mutex when the unique_lock destructor finally runs.
          // The pool.size and selected_load histograms have their own atomics.
          lock.unlock();
          _cv.notify_all();
          if(metrics)
            {
              metric_observe("transport.acquire.mutex_wait_ns",mutex_wait_ns);
              metric_count("transport.acquire.new_connection");
              metric_observe("transport.acquire.selected_load",0);
              metric_observe("transport.pool.size",pool_size_after_push);
            }
          g_tl_connection = connection;
          g_tl_pool = this;
          return connection;
        }

      if(have_best)
        {
          // Materialize the shared_ptr copy exactly once, on the way out.
          // The search loop tracked best_idx instead of carrying a
          // shared_ptr through each tracking update, which would have
          // cost a refcount inc/dec pair per replacement (up to N pairs
          // per acquire with max_connections=32). _slots[best_idx] is
          // still valid here because we hold _mutex — no other thread can
          // reorder or destroy slots while we're inside acquire().
          auto connection = _slots[best_idx];
          connection->reserve_slot();
          // Same hoist as the idle branch: drop _mutex before the metric
          // bumps so the next acquire() isn't blocked through them.
          lock.unlock();
          if(metrics)
            {
              metric_observe("transport.acquire.mutex_wait_ns",mutex_wait_ns);
              metric_count("transport.acquire.multiplexed");
              metric_observe("transport.acquire.selected_load",best_load);
            }
          g_tl_connection = connection;
          g_tl_pool = this;
          return connection;
        }

      const uint64_t wait_start_ns = metrics ? metric_now_ns() : 0;
      // Park until there is either a live slot to hand out OR room to open a
      // new connection. prune_broken_locked() above runs every iteration, so
      // any broken slot has already been removed from _slots by the time we
      // get here — reaching this wait means _slots holds no usable slot.
      //
      // The predicate must NOT keep `_connecting > 0` as a wake condition.
      // When the pool is exhausted (all slots broken and pruned to empty,
      // _connecting == _max_connections) that term is unconditionally true, so
      // std::condition_variable::wait(lock, pred) — specified as
      // `while(!pred()) wait(lock);` — returns immediately WITHOUT ever
      // parking or releasing _mutex. The acquirer then tight-spins inside the
      // for-loop while holding _mutex; the in-flight connect threads that
      // finish connect_tcp() block forever at lock.lock() trying to push
      // their slot (or decrement _connecting), which can only happen under
      // _mutex. Result: a hard deadlock of the whole pool (and thus the FUSE
      // mount) once ~_max_connections+1 acquirers race a server outage.
      //
      // `!_slots.empty()` wakes us when a connect succeeds and pushes a slot
      // (connect-success path notifies _cv after unlocking). The room term
      // wakes us when a connect fails and decrements _connecting (connect-fail
      // path notifies _cv under the lock), letting the next iteration take
      // the create-branch and open a fresh connection. Both paths already
      // call _cv.notify_all().
      _cv.wait(lock,[this]{
        return !_slots.empty() ||
               ((_slots.size() + _connecting) < _max_connections);
      });
      if(metrics)
        metric_observe("transport.acquire.wait_ns",metric_now_ns() - wait_start_ns);
    }
}

ClientRequest
ConnectionPool::start_request(const uint64_t request_id,
                              const Opcode opcode,
                              std::vector<uint8_t> payload,
                              const RequestCredentials &credentials)
{
  MetricTimer timer("transport.start_request.latency_ns");
  // Hoist the inner start_request out of the ClientRequest ctor argument list
  // so we can std::move(connection) into the ctor. Without the hoist, both
  // arguments to the ctor reference `connection`: passing it lvalue would
  // mint an atomic shared_ptr increment that the local would drop again at
  // function return. start_request is on every RPC dispatch — the inc/dec
  // pair is pure overhead.
  auto connection = acquire();
  // Direct call into start_request_impl (private; we're a friend). The
  // earlier 3-overload fan-in layer in ClientConnection added a function
  // call per RPC for pure forwarding — every wrapper had exactly one caller
  // here, so we skip the indirection and inline the nullptr/0 padding for
  // the unused payload_suffix/payload_sink slots at the callsite.
  auto state = connection->start_request_impl(request_id,
                                              opcode,
                                              std::move(payload),
                                              nullptr,
                                              0,
                                              nullptr,
                                              nullptr,
                                              0,
                                              nullptr,
                                              credentials);
  return ClientRequest(std::move(connection),std::move(state));
}

ClientRequest
ConnectionPool::start_request(const uint64_t request_id,
                              const Opcode opcode,
                              std::vector<uint8_t> payload,
                              uint8_t *payload_sink,
                              const size_t payload_sink_capacity,
                              std::shared_ptr<void> payload_sink_owner,
                              const RequestCredentials &credentials)
{
  MetricTimer timer("transport.start_request.latency_ns");
  auto connection = acquire();
  auto state = connection->start_request_impl(request_id,
                                              opcode,
                                              std::move(payload),
                                              nullptr,
                                              0,
                                              nullptr,
                                              payload_sink,
                                              payload_sink_capacity,
                                              std::move(payload_sink_owner),
                                              credentials);
  return ClientRequest(std::move(connection),std::move(state));
}

ClientRequest
ConnectionPool::start_request(const uint64_t request_id,
                              const Opcode opcode,
                              std::vector<uint8_t> payload_prefix,
                              const uint8_t *payload_suffix_data,
                              const size_t payload_suffix_size,
                              std::shared_ptr<void> payload_suffix_owner,
                              const RequestCredentials &credentials)
{
  MetricTimer timer("transport.start_request.latency_ns");
  auto connection = acquire();
  auto state = connection->start_request_impl(request_id,
                                              opcode,
                                              std::move(payload_prefix),
                                              payload_suffix_data,
                                              payload_suffix_size,
                                              std::move(payload_suffix_owner),
                                              nullptr,
                                              0,
                                              nullptr,
                                              credentials);
  return ClientRequest(std::move(connection),std::move(state));
}

void
ConnectionPool::prune_broken_locked(std::vector<std::shared_ptr<ClientConnection>> *dead)
{
  compact_slots(_slots,dead,
                [](const std::shared_ptr<ClientConnection> &connection) {
                  return connection->broken();
                });
}

void
ConnectionPool::prune_idle_locked(std::vector<std::shared_ptr<ClientConnection>> *dead)
{
  // Defer the metric_now_ns() call until after the early-return guards.
  // ConnectionPool::acquire calls this on every RPC dispatch, but the
  // typical steady-state warm pool returns from one of these guards
  // (idle timeout disabled, or pool already at the minimum size). A
  // clock_gettime(CLOCK_MONOTONIC) — even via vDSO — is ~20–30 ns; at
  // >100k req/s the saved ~2–3M ns/s is pure throughput we leave on the
  // floor by computing the timestamp before deciding we don't need it.
  if((_idle_connection_timeout_ns == 0) || (_slots.size() <= _min_connections))
    return;

  const uint64_t now_ns = metric_now_ns();
  const size_t slots_before = _slots.size();
  size_t removable = slots_before - _min_connections;
  const uint64_t idle_timeout_ns = _idle_connection_timeout_ns;
  // Same compact-to-front / defer-to-*dead shape as prune_broken_locked (via
  // compact_slots) so the idle-close ~ClientConnection joins run outside the
  // pool mutex. The predicate carries the removable/closed accounting.
  compact_slots(_slots,dead,
                [now_ns,idle_timeout_ns,&removable]
                (const std::shared_ptr<ClientConnection> &connection) {
                  if((removable == 0) ||
                     connection->broken() ||
                     (connection->load() != 0))
                    return false;
                  const uint64_t last_used_ns = connection->last_used_ns();
                  if((now_ns < last_used_ns) ||
                     ((now_ns - last_used_ns) < idle_timeout_ns))
                    return false;
                  --removable;
                  return true;
                });
  const size_t closed = slots_before - _slots.size();
  if(closed > 0)
    {
      metric_count("transport.pool.idle_closed",closed);
      metric_observe("transport.pool.size",_slots.size());
    }
}
}
