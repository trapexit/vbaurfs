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

#include "common.hpp"
#include "metrics.hpp"

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace vbaurfs
{

// Steady-state per-request deadline in milliseconds, shared by every
// connection and set once at client startup. 0 (the default) disables it:
// requests then wait for the response or a transport failure indefinitely,
// preserving the historical trusted-server behavior.
void set_request_deadline_ms(uint64_t deadline_ms) noexcept;

struct ClientRequestState
{
  explicit
ClientRequestState(const Opcode _opcode)
    : opcode(_opcode)
  {}

  Opcode opcode;
  std::atomic<bool> done{false};
  int32_t status = 0;
  std::string error_message;
  RawByteBuffer payload;
  uint8_t *payload_sink = nullptr;
  size_t payload_sink_capacity = 0;
  size_t payload_sink_size = 0;
  uint64_t metrics_start_ns = 0;
  // Written immediately after done is release-stored, while mutex is held.
  // The waiter reads it under the same mutex so early-ready and CV wakes
  // observe a complete publication timestamp.
  uint64_t metrics_published_ns = 0;
  std::shared_ptr<void> payload_sink_owner;
  std::mutex mutex;
  std::condition_variable cv;
};

// One queued send waiting on the sender thread. The payload memory is owned
// here, while request completion state is owned by the caller and _pending;
// fail_transport walks _pending, so carrying another shared_ptr here would
// only add refcount traffic.
struct OutboundRequest
{
  uint64_t request_id;
  Opcode opcode;
  // No `status` field: client-issued requests always go out with status==0.
  // Server-issued responses use a different type (server.cpp ResponseItem)
  // and that one *does* carry a real status. The sender_loop passes a
  // literal 0 to send_message / OutboundMessageView at the two send sites.
  std::vector<uint8_t> payload_prefix;
  // For zero-copy bulk writes, the suffix buffer may live in caller memory.
  // payload_suffix_owner extends its lifetime until the sender thread is done
  // with it. payload_suffix_data points inside the owned buffer (or directly
  // at owner-allocated bytes for std::shared_ptr<RawByteBuffer>).
  const uint8_t *payload_suffix_data;
  size_t payload_suffix_size;
  std::shared_ptr<void> payload_suffix_owner;
  RequestCredentials credentials;
  // The rest of a frame whose head a caller already wrote directly
  // (payload_prefix holds the raw unsent bytes, no header is added). Always
  // the first entry in the outbox, so it goes out before any other frame.
  bool frame_tail = false;
};

class ClientConnection
{
public:
  explicit
ClientConnection(int fd, bool track_last_used);
  ~ClientConnection();

  // Tiny atomic accessors stay inline because ConnectionPool calls them while
  // scanning slots in acquire()/prune().
  size_t load() const noexcept
  {
    return _in_flight.load(std::memory_order_relaxed) +
           _reserved.load(std::memory_order_relaxed);
  }
  bool broken() const noexcept
  {
    return _broken.load(std::memory_order_acquire);
  }

private:
  friend class ClientRequest;
  friend class ConnectionPool;

  void reserve_slot() noexcept
  {
    mark_used();
    _reserved.fetch_add(1,std::memory_order_relaxed);
  }
  uint64_t last_used_ns() const noexcept
  {
    return _last_used_ns.load(std::memory_order_relaxed);
  }
  void mark_used() noexcept
  {
    if(_track_last_used)
      _last_used_ns.store(metric_now_ns(),std::memory_order_relaxed);
  }
  std::shared_ptr<ClientRequestState> start_request_impl(uint64_t request_id,
                                                          Opcode opcode,
                                                          std::vector<uint8_t> payload_prefix,
                                                         const uint8_t *payload_suffix_data,
                                                         size_t payload_suffix_size,
                                                         std::shared_ptr<void> payload_suffix_owner,
                                                         uint8_t *payload_sink,
                                                         size_t payload_sink_capacity,
                                                         std::shared_ptr<void> payload_sink_owner,
                                                         const RequestCredentials &credentials);

  static RawByteBuffer wait_request(const std::shared_ptr<ClientRequestState> &state);
  static size_t wait_request_size(const std::shared_ptr<ClientRequestState> &state);

  void reader_loop();
  void sender_loop();
  void fail_transport(int errnum, const std::string_view message);

  int _fd;
  std::atomic<bool> _broken{false};
  std::atomic<size_t> _in_flight{0};
  std::atomic<size_t> _reserved{0};
  std::atomic<uint64_t> _last_used_ns;
  const bool _track_last_used;
  std::mutex _pending_mutex;
  std::vector<std::pair<uint64_t,std::shared_ptr<ClientRequestState>>> _pending;
  std::mutex _outbox_mutex;
  std::condition_variable _outbox_cv;
  std::vector<OutboundRequest> _outbox;
  // True while some thread (the sender, or a caller on the direct path) is
  // writing to _fd. Guarded by _outbox_mutex. A caller may write its own
  // request only when the outbox is empty and nobody is sending, so every
  // request queued earlier is already fully on the wire.
  bool _sending = false;
  std::thread _reader;
  std::thread _sender;
};

class ClientRequest
{
public:
  ClientRequest() = default;
  ClientRequest(ClientRequest &&) = default;
  ClientRequest &operator=(ClientRequest &&) = default;

  ClientRequest(const ClientRequest &) = delete;
  ClientRequest &operator=(const ClientRequest &) = delete;

  // Keep the trivial wrappers inline; the blocking wait logic remains
  // out-of-line in connection_pool.cpp.
  RawByteBuffer wait()
  {
    if(_state == nullptr)
      return {};

    [[maybe_unused]] auto connection = std::move(_connection);
    auto state = std::move(_state);
    return ClientConnection::wait_request(state);
  }
  size_t wait_size()
  {
    if(_state == nullptr)
      return 0;

    [[maybe_unused]] auto connection = std::move(_connection);
    auto state = std::move(_state);
    return ClientConnection::wait_request_size(state);
  }
  // Non-blocking completion probe: true once the response (or a transport
  // failure) has been published, so wait() will not block. An empty
  // request counts as ready.
  bool ready() const noexcept
  {
    return (_state == nullptr) || _state->done.load(std::memory_order_acquire);
  }

private:
  friend class ConnectionPool;

  // The pool returns ClientRequest by moving two shared_ptrs, so keep this
  // tiny constructor inline with its callers.
  ClientRequest(std::shared_ptr<ClientConnection> connection,
                std::shared_ptr<ClientRequestState> state)
    : _connection(std::move(connection)),
      _state(std::move(state))
  {}

  std::shared_ptr<ClientConnection> _connection;
  std::shared_ptr<ClientRequestState> _state;
};

class ConnectionPool
{
public:
  ConnectionPool(std::string host,
                 uint16_t port,
                 size_t min_connections,
                 size_t max_connections,
                 uint64_t idle_connection_timeout_seconds,
                 std::string auth_token = {});
  ~ConnectionPool();

  void warmup();
  ClientRequest start_request(uint64_t request_id,
                              Opcode opcode,
                              std::vector<uint8_t> payload,
                              const RequestCredentials &credentials);
  ClientRequest start_request(uint64_t request_id,
                              Opcode opcode,
                              std::vector<uint8_t> payload_prefix,
                              const uint8_t *payload_suffix_data,
                              size_t payload_suffix_size,
                              std::shared_ptr<void> payload_suffix_owner,
                              const RequestCredentials &credentials);
  ClientRequest start_request(uint64_t request_id,
                              Opcode opcode,
                              std::vector<uint8_t> payload,
                              uint8_t *payload_sink,
                              size_t payload_sink_capacity,
                              std::shared_ptr<void> payload_sink_owner,
                              const RequestCredentials &credentials);

private:
  std::shared_ptr<ClientConnection> open_connection();
  std::shared_ptr<ClientConnection> acquire();
  void prune_broken_locked(std::vector<std::shared_ptr<ClientConnection>> *dead);
  void prune_idle_locked(std::vector<std::shared_ptr<ClientConnection>> *dead);

  std::string _host;
  uint16_t _port;
  size_t _min_connections;
  size_t _max_connections;
  uint64_t _idle_connection_timeout_ns;
  size_t _connecting;
  uint64_t _acquire_counter;
  std::string _auth_token;
  ClientInstanceID _client_instance_id;
  std::vector<std::shared_ptr<ClientConnection>> _slots;
  std::mutex _mutex;
  std::condition_variable _cv;
};
}
